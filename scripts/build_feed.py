"""build_feed.py — generate the JSON the urgency feed site reads.

For the current fiscal year and the one before it: queries the HF USAspending mirror for the year's urgency
contracts, links them to the written J&As and to GAO protests, and flags awards that are new since the last update.

  site/urgent.json           the current fiscal year
  site/urgent_<year>.json    the earlier year
  site/justifications.json   the J&A documents, once each, by SAM.gov notice id

The current year is the newest one with urgency awards in the mirror, so the site moves to a new fiscal year by
itself in the fall. It rebuilds every run (protests change all the time). The output is deterministic: if nothing
changed, the files are byte-identical and the workflow commits nothing.

    python scripts/build_feed.py
"""
from __future__ import annotations

import datetime
import json
import os
import pathlib
import re
import sys

import duckdb

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
import justifications  # noqa: E402
from urgency_contracts import fy_file  # noqa: E402

YEARS_SHOWN = 2          # the current fiscal year and the one before it
SITE = ROOT / "site"
STATE = ROOT / "scripts" / "feed_state.json"
JA_JSON = SITE / "justifications.json"

# Award-level rollup with the extra fields the detail modal needs (offers,
# solicitation, place/period of performance, NAICS) — things not in the table.
FEED_QUERY = """
SELECT
  award_id_piid                                   AS piid,
  max(recipient_name)                       AS recipient,
  max(awarding_agency_name)                 AS agency,
  max(awarding_sub_agency_name)             AS sub_agency,
  max(funding_agency_name)                  AS funding_agency,
  round(sum(federal_action_obligation), 2)        AS obligated,
  min(action_date)                                AS first_action,
  max(action_date)                                AS last_action,
  max(prime_award_base_transaction_description) AS description,
  max(product_or_service_code_description)  AS category,
  max(award_type)                           AS award_type,
  max(naics_description)                    AS naics,
  max(number_of_offers_received)            AS offers,
  max(solicitation_procedures)              AS solicitation,
  max(primary_place_of_performance_city_name)  AS pop_city,
  max(primary_place_of_performance_state_name) AS pop_state,
  min(period_of_performance_start_date)     AS pop_start,
  max(period_of_performance_current_end_date) AS pop_end,
  max(solicitation_identifier)              AS solicitation_id,
  -- True if the award has a base/new-award action (modification 0) in this fiscal year, i.e.
  -- it was actually *awarded* this year — not just modified or de-obligated.
  bool_or(modification_number IN ('0', 'P00000')) AS awarded_this_fy,
  max(parent_award_id_piid)                 AS parent_piid,
  max(fair_opportunity_limited_sources)     AS fair_opportunity,
  -- Two kinds of urgency award, distinguished by WHERE the urgency was invoked:
  --   'award'   — urgency is the basis on this award itself: a standalone sole-source
  --               contract, or an order whose own fair-opportunity basis is urgency
  --               (fair_opportunity NULL or ILIKE urgency). Competition skipped here.
  --   'vehicle' — the award only INHERITED the URGENCY code from a parent vehicle that
  --               was set up citing urgency; at the ORDER level it was competed ("fair
  --               opportunity given") or sole-sourced on another basis ("only one
  --               source"). Almost all of this is the big border-wall delivery orders.
  CASE WHEN COALESCE(bool_or(
        fair_opportunity_limited_sources IS NOT NULL
        AND fair_opportunity_limited_sources NOT ILIKE '%URGEN%'), FALSE)
       THEN 'vehicle' ELSE 'award' END       AS urgency_type,
  max(contract_award_unique_key)            AS award_key
FROM read_parquet('{src}')
WHERE other_than_full_and_open_competition ILIKE '%URGENCY%'
GROUP BY award_id_piid
"""

_norm = lambda s: re.sub(r"[^A-Z0-9]", "", str(s or "").upper())


def fetch_protests(first_year: int) -> list[tuple[set, dict]]:
    """(identifiers, record) for each GAO protest filed since the start of fiscal year ``first_year``.
    Optional: needs TANGO_API_KEY (makegov) and the tango SDK; returns [] if either is missing or the call fails."""
    if not os.environ.get("TANGO_API_KEY"):
        return []
    try:
        from tango import TangoClient
        c = TangoClient(api_key=os.environ["TANGO_API_KEY"])
        out, page, pulled = [], 1, 0
        while True:
            # makegov caps the page size at 100 regardless of the requested limit,
            # so paginate until we've pulled `count` rows (or hit an empty page).
            r = c.list_protests(
                shape="case_number,title,outcome,protester,filed_date,decision_date,solicitation_number",
                filed_date_after=f"{first_year - 1}-10-01", limit=100, page=page)
            if not r.results:
                break
            pulled += len(r.results)
            for x in r.results:
                x = dict(x)
                cand = {_norm(x.get("solicitation_number"))}
                cand |= {_norm(t) for t in re.findall(r"\(([^)]+)\)", str(x.get("title") or ""))}
                cand -= {""}
                if cand:
                    # GAO has no stable public per-case URL (and pending cases have no
                    # decision page), so we don't link out — just surface what makegov
                    # returned. Uppercase the case number to match GAO's own style.
                    rec = {"case": (x.get("case_number") or "").upper(),
                           "outcome": x.get("outcome") or "Pending",
                           "protester": x.get("protester"),
                           "filed_date": str(x.get("filed_date") or "")[:10],
                           "decision_date": str(x.get("decision_date") or "")[:10]}
                    out.append((cand, rec))
            if pulled >= r.count:
                break
            page += 1
        return out
    except Exception as e:  # makegov is best-effort enrichment, never fatal
        print(f"  (protest enrichment skipped: {e})")
        return []


def fiscal_years(con, today: datetime.date | None = None) -> list[int]:
    """The years to show, newest first. In October the new year has no file yet, or a file without urgency awards."""
    from huggingface_hub.errors import EntryNotFoundError
    today = today or datetime.date.today()
    newest = today.year + (today.month >= 10)
    for y in (newest, newest - 1):
        try:
            n = con.execute(f"""select count(*) from read_parquet('{fy_file(y)}')
                where other_than_full_and_open_competition ilike '%URGENCY%'
                  and modification_number in ('0', 'P00000')""").fetchone()[0]
        except EntryNotFoundError:
            continue
        if n:
            return list(range(y, y - YEARS_SHOWN, -1))
    raise SystemExit(f"no urgency awards in the mirror for FY{newest} or FY{newest - 1}")


def parent_solicitations(con, sources: list[str], parents: set[str]) -> dict[str, set[str]]:
    """The solicitation numbers on each contract vehicle's own record. A vehicle's J&A is often posted under that."""
    out: dict[str, set[str]] = {}
    for src in sources:
        for piid, sol in con.execute(f"""select distinct award_id_piid, solicitation_identifier
                from read_parquet('{src}') where award_id_piid in (select unnest(?))
                and solicitation_identifier is not null and parent_award_id_piid is null""", [sorted(parents)]).fetchall():
            out.setdefault(justifications.norm(piid), set()).add(sol)
    return out


# A blank text field comes back from DuckDB as None or as a float NaN, and NaN is truthy, so `x or ""` doesn't
# catch it. Every text field goes through clean().
def clean(v):
    return "" if v is None or str(v).strip().lower() in ("none", "nan") else str(v).strip()


def build_year(con, year: int, current: bool, state: dict, protest_list) -> tuple[dict, dict]:
    """(feed, the state to keep) for one fiscal year, before the J&As are linked."""
    df_all = con.execute(FEED_QUERY.format(src=fy_file(year))).df()
    # Total urgency *obligation flow* — every urgency action, including money
    # added to (or pulled from) contracts awarded in earlier years.
    obligation_flow = float(df_all.obligated.sum())
    # The list is contracts AWARDED in this fiscal year (a new-award action), at any
    # dollar amount incl. $0. Excludes mods/de-obligations of older contracts.
    df = df_all[df_all.awarded_this_fy].copy()
    n_excluded = len(df_all) - len(df)
    data_through = str(df.last_action.max())[:10]

    # "New" means not in the list as of the previous update of the source data. A finished year gets corrections, not
    # new awards, so nothing in it is flagged.
    cur_piids = set(df.piid)
    if not current or not state:
        baseline = cur_piids
    elif state.get("data_through") != data_through:
        baseline = set(state.get("piids", []))
    else:                                            # same source data: keep the baseline it was compared against
        baseline = set(state.get("prev_piids", []))
    df["url"] = "https://www.usaspending.gov/award/" + df["award_key"].astype(str)
    df["is_new"] = df.piid.isin(cur_piids - baseline)

    # makegov: which of these awards have a GAO bid protest, and how it resolved
    keys = ({_norm(p) for p in df.piid} | {_norm(s) for s in df.solicitation_id}) - {""}
    protests = {k: rec for cand, rec in protest_list for k in cand & keys}

    def place(r):
        c, s = clean(r.pop_city).title(), clean(r.pop_state).title()
        return ", ".join(p for p in (c, s) if p)

    awards = [
        {
            "piid": r.piid,
            "recipient": clean(r.recipient).title(),
            "agency": clean(r.agency),                       # top-tier, for the filter
            "sub_agency": clean(r.sub_agency) or clean(r.agency),          # for display
            "funding_agency": clean(r.funding_agency),
            "obligated": round(float(r.obligated)),
            "date": str(r.last_action)[:10],
            "description": clean(r.description)[:1000],  # full-ish; table clamps, modal shows all
            "category": clean(r.category).title(),
            "award_type": clean(r.award_type).title(),   # Delivery Order / Definitive Contract / Purchase Order
            "urgency_type": r.urgency_type,               # 'award' (on the award) or 'vehicle' (inherited from parent)
            "fair_opportunity": clean(r.fair_opportunity).title(),  # order-level competition basis (FAR 16.505)
            "naics": clean(r.naics).title(),
            "offers": (None if clean(r.offers) == "" else int(float(r.offers))),
            "solicitation": clean(r.solicitation).title(),
            "place": place(r),
            "pop_start": str(r.pop_start)[:10] if clean(r.pop_start) else "",
            "pop_end": str(r.pop_end)[:10] if clean(r.pop_end) else "",
            "protest": protests.get(_norm(r.piid)) or protests.get(_norm(r.solicitation_id)),
            "url": r.url,
            "is_new": bool(r.is_new),
            "ja": None,    # set in build(): which J&A document, and whether it is this award's or its vehicle's
            "solicitation_id": clean(r.solicitation_id), "parent_piid": clean(r.parent_piid),   # for linking; dropped in build()
        }
        for r in df.sort_values(["obligated", "piid"], ascending=[False, True]).itertuples()
    ]

    disputed = sum(1 for a in awards if a["protest"])
    # Two headline buckets, reported SEPARATELY (never summed): urgency invoked on the
    # award itself vs. inherited from a parent vehicle set up citing urgency.
    on_award = df[df.urgency_type == "award"]
    on_vehicle = df[df.urgency_type == "vehicle"]
    feed = {
        "fiscal_year": year,
        "data_through": data_through,
        "summary": {
            "total_awards": int(len(df)),
            "total_obligated": round(float(df.obligated.sum())),
            # Reported as two separate figures on the site, not added together.
            "on_award_awards": int(len(on_award)),
            "on_award_obligated": round(float(on_award.obligated.sum())),
            "on_vehicle_awards": int(len(on_vehicle)),
            "on_vehicle_obligated": round(float(on_vehicle.obligated.sum())),
            "obligation_flow": round(obligation_flow),
            "excluded_older_contracts": int(n_excluded),
            "new_since_last": int(df.is_new.sum()),
            "disputed": disputed,
        },
        "awards": awards,
    }

    return feed, {"data_through": data_through, "piids": sorted(cur_piids), "prev_piids": sorted(baseline)}


def build() -> int:
    con = duckdb.connect()
    years = fiscal_years(con)
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    protest_list = fetch_protests(min(years))
    feeds, new_state = {}, {}
    for y in years:
        feeds[y], new_state[str(y)] = build_year(con, y, y == years[0], state.get(str(y), {}), protest_list)

    awards = [a for f in feeds.values() for a in f["awards"]]
    sols = parent_solicitations(con, [fy_file(y) for y in years], {a["parent_piid"] for a in awards} - {""})
    docs: dict[str, dict] = {}
    for y, f in feeds.items():
        links, found = justifications.attach(con, f["awards"], sols)
        docs |= found
        for a in f["awards"]:
            a["ja"] = links.get(a["piid"])
            del a["solicitation_id"], a["parent_piid"]
        own = sum(1 for v in links.values() if v["source"] == "award")
        f["summary"] |= {"with_own_justification": own, "with_parent_justification": len(links) - own}
        f["years"] = years

    SITE.mkdir(parents=True, exist_ok=True)
    keep = {feed_path(y, years).name for y in years}
    for old in SITE.glob("urgent_*.json"):
        if old.name not in keep:
            old.unlink()
    for y, f in feeds.items():
        feed_path(y, years).write_text(json.dumps(f, indent=1))
        s = f["summary"]
        print(f"FY{y}: urgency on the award {s['on_award_awards']:,} / ${s['on_award_obligated']/1e9:.2f}B; on the vehicle "
              f"{s['on_vehicle_awards']:,} / ${s['on_vehicle_obligated']/1e9:.2f}B; {s['new_since_last']} new, {s['disputed']} with a "
              f"GAO protest, J&A on file for {s['with_own_justification']} awards and for the vehicle of "
              f"{s['with_parent_justification']} more (data through {f['data_through']}).")
    JA_JSON.write_text(json.dumps(dict(sorted(docs.items())), indent=1))
    STATE.write_text(json.dumps(new_state, indent=1))
    return 0


def feed_path(year: int, years: list[int]) -> pathlib.Path:
    return SITE / ("urgent.json" if year == years[0] else f"urgent_{year}.json")


if __name__ == "__main__":
    raise SystemExit(build())
