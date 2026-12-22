"""A blank text field in the source must come out as "", not crash the build or put NaN in the JSON.
No network: fy_file is replaced by a local parquet file; no TANGO key, so no enrichment.
Run: python -m pytest tests"""
import json

import pandas as pd
import pytest

import test_whole_file_read as base  # puts the repo and scripts/ on sys.path
import build_feed

TEXT = ["recipient_name", "awarding_agency_name", "awarding_sub_agency_name", "funding_agency_name",
        "prime_award_base_transaction_description", "product_or_service_code_description", "award_type",
        "naics_description", "solicitation_procedures", "solicitation_identifier"]


def build(tmp_path, monkeypatch, blank):
    src = tmp_path / "2026.parquet"
    base.fixture(src)
    df = pd.read_parquet(src)
    df["number_of_offers_received"] = "1"
    df.loc[df.award_id_piid == "A1", blank] = None
    df.to_parquet(src, index=False)
    monkeypatch.delenv("TANGO_API_KEY", raising=False)
    monkeypatch.setattr(build_feed, "fy_file", lambda year: str(src))
    monkeypatch.setattr(build_feed, "fiscal_years", lambda con: [2026])
    monkeypatch.setattr(build_feed.justifications, "attach", lambda con, awards, sols: ({}, {}))
    monkeypatch.setattr(build_feed, "SITE", tmp_path / "site")
    monkeypatch.setattr(build_feed, "JA_JSON", tmp_path / "site" / "justifications.json")
    monkeypatch.setattr(build_feed, "STATE", tmp_path / "state.json")
    assert build_feed.build() == 0

    def no_nan(x):
        raise AssertionError(f"{x} in urgent.json")
    feed = json.loads((tmp_path / "site" / "urgent.json").read_text(), parse_constant=no_nan)
    return {a["piid"]: a for a in feed["awards"]}


@pytest.mark.parametrize("blank", [[c] for c in TEXT] + [TEXT])
def test_blank_text_field(tmp_path, monkeypatch, blank):
    a = build(tmp_path, monkeypatch, blank)
    assert set(a) == {"A1", "B2"}
    if "prime_award_base_transaction_description" in blank:
        assert a["A1"]["description"] == ""
    assert a["B2"]["description"] == "x"


def test_blank_sub_agency_falls_back_to_agency(tmp_path, monkeypatch):
    a = build(tmp_path, monkeypatch, ["awarding_sub_agency_name"])
    assert a["A1"]["sub_agency"] == a["A1"]["agency"] == "x"
