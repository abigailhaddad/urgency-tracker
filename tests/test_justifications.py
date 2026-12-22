"""Linking awards to J&As: real identifiers only, and a vehicle's J&A labelled as the vehicle's. No network.
Run: python -m pytest tests"""
import json

import duckdb
import pandas as pd
import pytest

import test_whole_file_read  # noqa: F401  puts the repo and scripts/ on sys.path
import justifications as J

COLS = ["notice_id", "type", "title", "posted_date", "solicitation_number", "award_number", "sam_award_number",
        "sam_award_order_number", "usaspending_match_method", "usaspending_piid", "usaspending_parent_award_piid"]


def notices(tmp_path, *rows):
    base = dict.fromkeys(COLS) | {"type": "Justification", "title": "t", "posted_date": "2026-03-01T00:00:00Z"}
    f = tmp_path / "n.parquet"
    pd.DataFrame([base | r for r in rows]).astype("string").to_parquet(f)
    return J.load_notices(duckdb.connect(), str(f))


def award(piid="36C24526P0001", sol="", parent="", date="2026-03-05"):
    return {"piid": piid, "solicitation_id": sol, "parent_piid": parent, "date": date}


def one(tmp_path, a, *rows, sols=None, older=None):
    return J.link([a], notices(tmp_path, *rows), sols or {}, older).get(a["piid"])


@pytest.mark.parametrize("junk", ["N/A", "NA", "0", "TBD", "NONE", "N/A - SOLE SOURCE", "00000000", "123456789", "", None])
def test_placeholders_never_link(tmp_path, junk):
    assert not J.usable(junk)
    assert one(tmp_path, award(sol=junk), {"notice_id": "a", "solicitation_number": junk, "award_number": junk}) is None


def test_dashes_and_case_dont_matter(tmp_path):
    got = one(tmp_path, award(piid="W91151-21-C-0003"), {"notice_id": "a", "award_number": "w9115121c0003"})
    assert got == {"doc": "a", "source": "award", "others": []}


def test_solicitation_number_links_to_the_award(tmp_path):
    assert one(tmp_path, award(sol="36C24526Q0099"), {"notice_id": "a", "solicitation_number": "36C24526Q0099"})["source"] == "award"


def test_vehicle_ja_is_labelled_parent(tmp_path):
    a = award(parent="36C10X23D0003")
    assert one(tmp_path, a, {"notice_id": "a", "award_number": "36C10X23D0003"}) == {
        "doc": "a", "source": "parent", "others": [], "parent_piid": "36C10X23D0003"}
    by_sol = one(tmp_path, a, {"notice_id": "a", "solicitation_number": "47PJ0026R0002"}, sols={"36C10X23D0003": {"47PJ0026R0002"}})
    assert by_sol["source"] == "parent"


def test_own_ja_beats_the_vehicles(tmp_path):
    got = one(tmp_path, award(parent="36C10X23D0003"), {"notice_id": "v", "award_number": "36C10X23D0003"},
              {"notice_id": "own", "award_number": "36C24526P0001"})
    assert (got["doc"], got["source"]) == ("own", "award")


def test_another_orders_ja_is_not_the_vehicles(tmp_path):
    a = award(parent="36C10X23D0003")
    assert one(tmp_path, a, {"notice_id": "a", "award_number": "36C10X23D0003", "sam_award_order_number": "36C24526N0777"}) is None
    # the contract number repeated in the order field is not an order
    assert one(tmp_path, a, {"notice_id": "a", "award_number": "36C10X23D0003", "sam_award_order_number": "36C10X23D0003"})


def test_mistyped_order_number(tmp_path):
    """NIH's Deloitte J&A of August 18, 2026 carries the number of an order for respirators under another contract."""
    n = {"notice_id": "a", "sam_award_number": "75N98022D00031", "sam_award_order_number": "75N98026F00001"}
    assert one(tmp_path, award(piid="75N98026F00001", parent="75N98020D00009"), n) is None
    assert one(tmp_path, award(piid="75N98026F00001", parent="75N98022D00031"), n)["source"] == "award"


def test_nearest_notice_wins_and_the_rest_are_listed(tmp_path):
    k = {"award_number": "36C24526P0001"}
    got = one(tmp_path, award(date="2026-03-05"), {"notice_id": "far", "posted_date": "2025-06-01T00:00:00Z", **k}, {"notice_id": "near", **k})
    assert (got["doc"], got["others"]) == ("near", ["far"])


def test_a_notice_with_text_beats_a_closer_one_without():
    k = {"keys": {"36C24526P0001"}, "for_one_order": False}
    ns = [{"notice_id": "near", "posted": "2026-03-05", "has_text": False, **k}, {"notice_id": "far", "posted": "2026-06-05", "has_text": True, **k}]
    assert J.link([award()], ns, {})["36C24526P0001"] == {"doc": "far", "source": "award", "others": ["near"]}


def test_older_file_is_only_for_vehicles_without_a_notice(tmp_path):
    older = json.loads(J.OLDER.read_text())
    assert all(J.usable(k) and i in older["docs"] for k, i in older["parents"].items())
    a = award(parent="36C10X23D0003")
    assert one(tmp_path, a, {"notice_id": "a"}, older=older)["doc"] == older["parents"]["36C10X23D0003"]


def test_text():
    assert J.clean_text("--- page 1 ---\n1. PURPOSE\nThe agency will\naward a con-\ntract.\n\nNEXT PART\nMore.") == \
        "1. PURPOSE\n\nThe agency will award a contract.\n\nNEXT PART\n\nMore."
