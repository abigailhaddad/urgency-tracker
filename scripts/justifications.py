"""justifications.py — link urgency awards to the written J&A the agency posted on SAM.gov.

USAspending records only the urgency reason code (FAR 6.302-2). The written Justification & Approval is a
"Justification" notice on SAM.gov. Those notices, with the text of their attachments (scans included), are already
collected in the Hugging Face dataset abigailhaddad/federal-ja-documents, so this module only does the linking.

An award is linked to a notice in one of two ways:
  award   the notice carries this award's own number, or its solicitation number
  parent  the notice carries the number, or the solicitation number, of the contract vehicle the order was placed
          against. That J&A justifies the vehicle, not the order, and the page labels it so.

Only real identifiers count. Agencies type "N/A", "0", "TBD" and the like into the solicitation field, and a
search on those once put one unrelated notice on dozens of awards. See usable().

The dataset starts on January 20, 2025. Notices older than that which this site had already found, each read and
checked against its contract, are kept in scripts/older_justifications.json.
"""
from __future__ import annotations

import collections
import json
import pathlib
import re

JA_DATASET = "abigailhaddad/federal-ja-documents"
OLDER = pathlib.Path(__file__).resolve().parent / "older_justifications.json"
MAX_TEXT_CHARS = 400_000
MIN_JA_CHARS = 80   # less text than this is a stray stamp, not a J&A: show the link only
_JA_NAME_RE = re.compile(r"justif|\bj\W?&?\W?a\b|6[._-]?302|other.?than.?full", re.I)
_PAGE_RE = re.compile(r"^\s*-{3} page \d+ -{3}\s*$")
_SEP = "\n\n" + "—" * 8 + "\n\n"


def norm(s) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())


def usable(s) -> bool:
    """Whether an identifier can identify one contract: 8 or more characters with a letter and 3 digits in a row."""
    k = norm(s)
    return len(k) >= 8 and bool(re.search(r"\d{3}", k)) and bool(re.search(r"[A-Z]", k))


def _keys(*values) -> set[str]:
    """Each usable identifier in these fields. A field can hold several ("FA1234-25-C-0001, FA1234-25-C-0002")."""
    out = set()
    for v in values:
        for part in [str(v or ""), *re.split(r"[\s,;/]+", str(v or ""))]:
            if usable(part):
                out.add(norm(part))
    return out


def load_notices(con, notices_path: str) -> list[dict]:
    """Every Justification notice, with the identifiers that link it to a contract."""
    rows = con.execute(f"""
        select notice_id, title, left(posted_date, 10) as posted, solicitation_number, award_number,
               sam_award_number, sam_award_order_number,
               case when usaspending_match_method = 'exact' then usaspending_piid end as usa_piid,
               case when usaspending_match_method = 'exact' then usaspending_parent_award_piid end as usa_parent
        from read_parquet('{notices_path}') where type = 'Justification'""").fetchall()
    names = ("notice_id", "title", "posted", "solicitation_number", "award_number", "sam_award_number",
             "sam_award_order_number", "usa_piid", "usa_parent")
    out = []
    for r in rows:
        n = dict(zip(names, r))
        n["keys"] = _keys(n["solicitation_number"], n["award_number"], n["sam_award_number"],
                          n["sam_award_order_number"], n["usa_piid"])
        # A J&A for one order on a vehicle also carries the vehicle's number. It says nothing about the vehicle.
        # (Some agencies repeat the contract number in the order field; that isn't an order.)
        contracts = {norm(n["award_number"]), norm(n["sam_award_number"])} - {""}
        order = norm(n["sam_award_order_number"])
        n["for_one_order"] = bool((order and order not in contracts) or norm(n["usa_parent"]))
        n["order_of"] = (order, contracts) if order and contracts and order not in contracts else None
        out.append(n)
    return out


def _wrong_order(n: dict, a: dict) -> bool:
    """The notice reaches this award only through its order number, and names a contract that isn't the award's.
    Order numbers get mistyped: one Deloitte J&A carries the number of an order for respirators."""
    if not n.get("order_of"):
        return False
    order, contracts = n["order_of"]
    return (order == norm(a["piid"]) and bool(norm(a["parent_piid"])) and norm(a["parent_piid"]) not in contracts
            and norm(a["solicitation_id"]) not in n["keys"])


def _nearest(notices: list[dict], date: str) -> dict:
    """The notice posted closest to the award date, from the ones whose text we have if there are any. Ties go by the
    notice id, so the output doesn't change by itself."""
    import datetime
    day = datetime.date.fromisoformat
    return min(notices, key=lambda n: (not n.get("has_text", True), abs((day(n["posted"]) - day(date)).days), n["notice_id"]))


def link(awards: list[dict], notices: list[dict], parent_sols: dict[str, set[str]], older: dict | None = None) -> dict[str, dict]:
    """{piid: {"doc": notice_id, "source": "award" | "parent", "parent_piid": ..., "others": [notice_id, ...]}}.
    ``awards``: dicts with piid, solicitation_id, parent_piid, date. ``parent_sols``: normalized vehicle number ->
    the solicitation numbers on that vehicle's own contract record."""
    by_key = collections.defaultdict(dict)
    for n in notices:
        for k in n["keys"]:
            by_key[k][n["notice_id"]] = n
    older = older or {"docs": {}, "parents": {}}
    out = {}
    for a in awards:
        found = {i: n for k in _keys(a["piid"], a["solicitation_id"]) for i, n in by_key.get(k, {}).items()
                 if not _wrong_order(n, a)}
        source = "award"
        if not found and usable(a["parent_piid"]):
            source = "parent"
            keys = {norm(a["parent_piid"])} | _keys(*parent_sols.get(norm(a["parent_piid"]), ()))
            found = {i: n for k in keys for i, n in by_key.get(k, {}).items() if not n["for_one_order"]}
            if not found and norm(a["parent_piid"]) in older["parents"]:
                i = older["parents"][norm(a["parent_piid"])]
                found = {i: {"notice_id": i, "posted": older["docs"][i]["posted"]}}
        if not found:
            continue
        best = _nearest(list(found.values()), a["date"])["notice_id"]
        out[a["piid"]] = {"doc": best, "source": source, "others": sorted(found.keys() - {best}),
                          **({"parent_piid": a["parent_piid"]} if source == "parent" else {})}
    return out


def clean_text(text: str) -> str:
    """The dataset's text as paragraphs separated by blank lines. Lines that wrap are joined; headings, numbered
    sections, table rows and blank lines start a new paragraph."""
    paras, buf = [], []

    def flush():
        if buf:
            paras.append(re.sub(r"\s{2,}", " ", " ".join(buf)).strip())
            buf.clear()
    for raw in text.split("\n"):
        s = raw.strip()
        if _PAGE_RE.match(raw):
            continue                      # a page break can fall mid-sentence: don't break the paragraph on it
        if not s:
            if buf and re.search(r"[.:;!?|][\"')\]”]?$", buf[-1]):
                flush()
            continue
        letters = [c for c in s if c.isalpha()]
        heading = bool(letters) and s == s.upper() and len(s) <= 90
        if heading or s.startswith("|") or re.match(r"^(\d+|[a-z])[.)]\s", s):
            flush()
        if buf and buf[-1].endswith("-") and s[:1].islower():
            buf[-1] = buf[-1][:-1] + s    # a word split across lines
        else:
            buf.append(s)
        if heading or s.startswith("|"):
            flush()
    flush()
    return "\n\n".join(p for p in paras if p)[:MAX_TEXT_CHARS]


def documents(con, attachments_path: str, notices: list[dict], wanted: set[str], older: dict | None = None) -> dict[str, dict]:
    """{notice_id: {title, posted, sam_url, files, text?, transcribed?}} for the notices in ``wanted``."""
    by_id = {n["notice_id"]: n for n in notices}
    files = collections.defaultdict(list)
    ids = sorted(i for i in wanted if i in by_id)
    if ids:
        for nid, name, text, source in con.execute(f"""
                select notice_id, filename, coalesce(text, ''), coalesce(text_source, '')
                from read_parquet('{attachments_path}')
                where notice_id in (select unnest(?)) and download_status = 'ok' and coalesce(file_kind, '') <> 'xlsx'
                order by notice_id, attachment_order, resource_id""", [ids]).fetchall():
            files[nid].append((name or "", text, source))
    out = {}
    for nid in ids:
        named = [f for f in files[nid] if _JA_NAME_RE.search(f[0])] or files[nid]
        with_text = [f for f in named if f[1].strip()] or [f for f in files[nid] if f[1].strip()]
        text = _SEP.join(clean_text(t) for _, t, _ in with_text)[:MAX_TEXT_CHARS]
        d = {"title": by_id[nid]["title"], "posted": by_id[nid]["posted"], "sam_url": f"https://sam.gov/opp/{nid}/view",
             "files": [f[0] for f in (with_text or named)]}
        if len(text.strip()) >= MIN_JA_CHARS:
            d["text"] = text
            d["transcribed"] = any("transcription" in f[2] for f in with_text)
        out[nid] = d
    for nid in wanted - out.keys():
        out[nid] = (older or {"docs": {}})["docs"][nid]
    return out


def attach(con, awards: list[dict], parent_sols: dict[str, set[str]]) -> tuple[dict[str, dict], dict[str, dict]]:
    """(links, docs) for these awards. A failed download raises: a site without its J&As should not ship."""
    from huggingface_hub import hf_hub_download
    get = lambda f: hf_hub_download(JA_DATASET, f, repo_type="dataset")  # noqa: E731
    older = json.loads(OLDER.read_text())
    notices = load_notices(con, get("data/notices.parquet"))
    att = get("data/attachments.parquet")
    with_text = {r[0] for r in con.execute(f"""select distinct notice_id from read_parquet('{att}')
        where download_status = 'ok' and length(trim(coalesce(text, ''))) >= {MIN_JA_CHARS}""").fetchall()}
    for n in notices:
        n["has_text"] = n["notice_id"] in with_text
    links = link(awards, notices, parent_sols, older)
    docs = documents(con, att, notices, {v["doc"] for v in links.values()}, older)
    return links, docs
