"""Which fiscal years are shown, and one protest pull matched to both. No network. Run: python -m pytest tests"""
import datetime

import duckdb
import huggingface_hub
import pandas as pd
import pytest

import test_whole_file_read as base
import build_feed


def mirror(tmp_path, monkeypatch, *years):
    for y in years:
        f = tmp_path / f"{y}.parquet"
        base.fixture(f)
        pd.read_parquet(f).assign(number_of_offers_received="1").to_parquet(f, index=False)

    def fy_file(y):
        if y not in years:
            raise huggingface_hub.errors.EntryNotFoundError.__new__(huggingface_hub.errors.EntryNotFoundError)
        return str(tmp_path / f"{y}.parquet")
    monkeypatch.setattr(build_feed, "fy_file", fy_file)


@pytest.mark.parametrize("day, have, want", [
    ("2026-12-22", (2026, 2027), [2027, 2026]),
    ("2026-09-30", (2025, 2026), [2026, 2025]),
    ("2026-10-03", (2025, 2026), [2026, 2025]),   # the new year has no file yet
])
def test_years(tmp_path, monkeypatch, day, have, want):
    mirror(tmp_path, monkeypatch, *have)
    assert build_feed.fiscal_years(duckdb.connect(), datetime.date.fromisoformat(day)) == want


def test_no_data_stops_the_build(tmp_path, monkeypatch):
    mirror(tmp_path, monkeypatch, 2020)
    with pytest.raises(SystemExit):
        build_feed.fiscal_years(duckdb.connect(), datetime.date(2026, 12, 22))


def test_new_flag_and_protests_per_year(tmp_path, monkeypatch):
    mirror(tmp_path, monkeypatch, 2026, 2027)
    con, state = duckdb.connect(), {"data_through": "2025-12-01", "piids": ["A1"], "prev_piids": []}
    rec = {"case": "B-1", "outcome": "Denied"}
    now, kept = build_feed.build_year(con, 2027, True, state, [({"A1", "ZZ"}, rec)])
    assert {a["piid"]: a["is_new"] for a in now["awards"]} == {"A1": False, "B2": True}
    assert {a["piid"]: bool(a["protest"]) for a in now["awards"]} == {"A1": True, "B2": False}
    again, _ = build_feed.build_year(con, 2027, True, kept, [])        # same source data: still flagged
    assert again["summary"]["new_since_last"] == 1
    past, _ = build_feed.build_year(con, 2026, False, state, [])
    first, _ = build_feed.build_year(con, 2027, True, {}, [])
    assert past["summary"]["new_since_last"] == first["summary"]["new_since_last"] == 0
