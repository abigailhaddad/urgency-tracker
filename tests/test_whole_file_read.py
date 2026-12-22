"""The fiscal-year file is read from one whole-file download, not DuckDB over the /resolve/ URL.
No network: huggingface_hub.hf_hub_download is replaced by a fake that serves a local file and counts calls.
Run: python -m pytest tests"""
import re
import sys
from pathlib import Path

import duckdb
import huggingface_hub
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
import build_feed  # noqa: E402
import urgency_contracts as uc  # noqa: E402

COLS = sorted(set(re.findall(r"(?:any_value|max|min|sum|bool_or)\(\s*([a-z_]+)", uc.QUERY + build_feed.FEED_QUERY))
              | {"award_id_piid", "other_than_full_and_open_competition", "modification_number",
                 "fair_opportunity_limited_sources", "federal_action_obligation"})


def fixture(path):
    rows = []
    for piid, mod, urg, fair, amt in [
        ("A1", "0", "URGENCY", None, 100.0), ("A1", "1", "URGENCY", None, 50.0),
        ("B2", "0", "URGENCY", "FAIR OPPORTUNITY GIVEN", 10.0),   # urgency only inherited from the vehicle
        ("C3", "0", "FULL AND OPEN", None, 999.0),                # not urgency
    ]:
        r = {c: "x" for c in COLS}
        r.update(award_id_piid=piid, modification_number=mod, other_than_full_and_open_competition=urg,
                 fair_opportunity_limited_sources=fair, federal_action_obligation=amt, action_date="2026-01-02")
        rows.append(r)
    pd.DataFrame(rows).to_parquet(path, index=False)


@pytest.fixture
def hub(tmp_path, monkeypatch):
    f = tmp_path / "2026.parquet"
    fixture(f)
    calls = []

    def fake(repo_id, filename, repo_type=None, **kw):
        calls.append((repo_id, filename, repo_type))
        if not filename.endswith("/2026.parquet"):
            raise huggingface_hub.errors.EntryNotFoundError.__new__(huggingface_hub.errors.EntryNotFoundError)
        return str(f)

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", fake)
    return calls


def test_fy_file_is_one_download_of_that_years_file(hub):
    assert uc.fy_file(2026).endswith("2026.parquet")
    assert hub == [("abigailhaddad/usaspending-bulk-awards", "serve/contracts/2026.parquet", "dataset")]


def test_a_missing_year_raises(hub):
    with pytest.raises(huggingface_hub.errors.EntryNotFoundError):
        uc.fy_file(1999)


def test_contract_rollup_from_the_local_copy(hub, tmp_path, monkeypatch):
    out = tmp_path / "o.csv"
    monkeypatch.setattr(sys, "argv", ["x", "--year", "2026", "--out", str(out)])
    assert uc.main() == 0
    df = pd.read_csv(out).set_index("piid")
    assert sorted(df.index) == ["A1", "B2"] and df.loc["A1", "obligated"] == 150.0
    assert df.loc["A1", "urgency_basis"] == "on the award" and df.loc["B2", "urgency_basis"] == "on the vehicle (inherited)"
    assert len(hub) == 1


def test_feed_query_runs_on_the_local_copy(hub):
    df = duckdb.connect().execute(build_feed.FEED_QUERY.format(src=uc.fy_file(2026))).df().set_index("piid")
    assert sorted(df.index) == ["A1", "B2"] and bool(df.loc["A1", "awarded_this_fy"])
    assert df.loc["B2", "urgency_type"] == "vehicle"


def test_no_httpfs_or_resolve_reads_in_the_scheduled_path():
    for p in (ROOT / "urgency_contracts.py", ROOT / "scripts" / "build_feed.py"):
        assert "httpfs" not in p.read_text(), p.name
        assert "read_parquet('{HF}" not in p.read_text()
