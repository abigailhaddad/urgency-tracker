"""validate_feed.py — guard rails on the site's JSON before it ships.

Runs in CI after build_feed.py and BEFORE commit/deploy. If the data is malformed
or missing a field the front end (index.html) or the CSV export depends on, this
fails loudly so bad data never reaches the live site. Exits non-zero on any problem.

    python scripts/validate_feed.py
"""
from __future__ import annotations

import collections
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SITE = ROOT / "site"
JA_JSON = ROOT / "site" / "justifications.json"

# Every field the table rows, the detail modal, and the CSV export read. If one
# goes missing, the front end silently breaks — so require it on every award.
REQUIRED = [
    "piid", "recipient", "agency", "sub_agency", "funding_agency", "obligated",
    "date", "description", "category", "award_type", "urgency_type", "fair_opportunity",
    "naics", "offers", "solicitation",
    "place", "pop_start", "pop_end", "protest", "url", "is_new", "ja",
]
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
URL_RE = re.compile(r"^https://www\.usaspending\.gov/award/CONT_(AWD|IDV)_")

# A J&A linked by an award's own number belongs to one contract, or to a few made under one solicitation. When "N/A"
# was used as a solicitation number, one notice ended up on two dozen contractors' awards.
MAX_RECIPIENTS = 7

errors: list[str] = []


def check(cond, msg):
    if not cond:
        errors.append(msg)


def check_year(d: dict, docs: dict) -> str:
    for k in ("fiscal_year", "years", "data_through", "summary", "awards"):
        check(k in d, f"top-level key missing: {k}")
    s = d.get("summary", {})
    for k in ("total_awards", "total_obligated", "obligation_flow",
              "on_award_awards", "on_award_obligated", "on_vehicle_awards", "on_vehicle_obligated",
              "excluded_older_contracts", "new_since_last", "disputed", "with_own_justification", "with_parent_justification"):
        check(k in s, f"summary key missing: {k}")

    awards = d.get("awards", [])
    check(len(awards) > 0, "feed has zero awards")
    check(s.get("total_awards") == len(awards),
          f"summary.total_awards ({s.get('total_awards')}) != len(awards) ({len(awards)})")
    check(s.get("total_obligated", 0) > 0, "summary.total_obligated is not positive")
    check(bool(DATE_RE.match(str(d.get("data_through")))), f"bad data_through: {d.get('data_through')}")

    disputed = new = 0
    linked = collections.Counter()
    recipients = collections.defaultdict(set)
    on_award_n = on_award_d = on_vehicle_n = on_vehicle_d = 0
    for i, a in enumerate(awards):
        miss = [k for k in REQUIRED if k not in a]
        if miss:
            check(False, f"award {i} ({a.get('piid')}) missing fields: {miss}")
            continue
        check(a["urgency_type"] in ("award", "vehicle"),
              f"award {a['piid']}: bad urgency_type {a['urgency_type']!r}")
        if a["urgency_type"] == "vehicle":
            on_vehicle_n += 1; on_vehicle_d += a["obligated"]
        else:
            on_award_n += 1; on_award_d += a["obligated"]
        if a["ja"]:
            j = a["ja"]
            check(j.get("source") in ("award", "parent"), f"award {a['piid']}: bad J&A source {j.get('source')!r}")
            check(j.get("doc") in docs, f"award {a['piid']}: its J&A {j.get('doc')} is not in {JA_JSON.name}")
            check(j.get("source") != "parent" or j.get("parent_piid"), f"award {a['piid']}: parent J&A without a parent")
            linked[j.get("source")] += 1
            if j.get("source") == "award":
                recipients[j.get("doc")].add(a["recipient"])
        # awards are filtered to "awarded in this fiscal year", which can include $0 net obligated
        check(isinstance(a["obligated"], (int, float)) and a["obligated"] >= 0,
              f"award {a['piid']}: obligated is negative ({a['obligated']})")
        check(bool(DATE_RE.match(str(a["date"]))), f"award {a['piid']}: bad date {a['date']}")
        check(bool(URL_RE.match(str(a["url"]))), f"award {a['piid']}: bad usaspending url {a['url']}")
        check(bool(str(a["recipient"]).strip()), f"award {a['piid']}: empty recipient")
        if a["protest"]:
            disputed += 1
            check(a["protest"].get("case") and a["protest"].get("outcome"),
                  f"award {a['piid']}: protest missing case/outcome")
        if a["is_new"]:
            new += 1

    check(s.get("on_award_awards") == on_award_n,
          f"summary.on_award_awards ({s.get('on_award_awards')}) != counted ({on_award_n})")
    check(s.get("on_vehicle_awards") == on_vehicle_n,
          f"summary.on_vehicle_awards ({s.get('on_vehicle_awards')}) != counted ({on_vehicle_n})")
    check(on_award_n + on_vehicle_n == len(awards), "urgency_type split doesn't cover all awards")
    # The summary rounds the sum of 2-decimal obligations; the per-award JSON stores
    # each already rounded to whole dollars — so allow sub-dollar-per-award drift.
    check(abs(s.get("on_award_obligated", -1) - on_award_d) <= on_award_n + 1,
          f"summary.on_award_obligated ({s.get('on_award_obligated')}) != counted ({round(on_award_d)})")
    check(abs(s.get("on_vehicle_obligated", -1) - on_vehicle_d) <= on_vehicle_n + 1,
          f"summary.on_vehicle_obligated ({s.get('on_vehicle_obligated')}) != counted ({round(on_vehicle_d)})")
    check(s.get("disputed") == disputed, f"summary.disputed ({s.get('disputed')}) != counted ({disputed})")
    check(s.get("new_since_last") == new, f"summary.new_since_last ({s.get('new_since_last')}) != counted ({new})")
    for source, key in (("award", "with_own_justification"), ("parent", "with_parent_justification")):
        check(s.get(key) == linked[source], f"summary.{key} ({s.get(key)}) != counted ({linked[source]})")
    for doc, names in recipients.items():
        check(len(names) <= MAX_RECIPIENTS, f"J&A {doc} is on the awards of {len(names)} contractors: check how it was matched")
    return (f"FY{d.get('fiscal_year')}: on the award {on_award_n:,}/${on_award_d/1e9:.2f}B, "
            f"on the vehicle {on_vehicle_n}/${on_vehicle_d/1e9:.2f}B, {disputed} disputed, {new} new, "
            f"J&A for {linked['award']} awards and {linked['parent']} more through the vehicle, "
            f"data through {d.get('data_through')}.")


def main() -> int:
    try:
        docs = json.loads(JA_JSON.read_text())
        feeds = [json.loads((SITE / "urgent.json").read_text())]
        feeds += [json.loads((SITE / f"urgent_{y}.json").read_text()) for y in feeds[0]["years"][1:]]
    except Exception as e:
        print(f"FEED VALIDATION FAILED: a file is missing or not valid JSON ({type(e).__name__}: {e})")
        return 1
    years = feeds[0]["years"]
    check([f["fiscal_year"] for f in feeds] == years, "the files' fiscal years don't match the list of years")
    report = [check_year(f, docs) for f in feeds]
    used = {a["ja"]["doc"] for f in feeds for a in f["awards"] if a.get("ja")}
    check(set(docs) == used, f"{JA_JSON.name} has {len(docs)} documents, the awards use {len(used)}")
    for nid, doc in docs.items():
        check(doc.get("sam_url") == f"https://sam.gov/opp/{nid}/view" and DATE_RE.match(str(doc.get("posted"))),
              f"J&A {nid}: bad link or date")

    if errors:
        print(f"FEED VALIDATION FAILED — {len(errors)} problem(s):")
        for e in errors[:40]:
            print("  -", e)
        return 1
    print("feed OK\n  " + "\n  ".join(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
