"""来源证券元数据的范围归一与风险警示名称更新。"""
import polars as pl
import pytest

from app.services.instrument_sync import _flatten_instruments


def instrument(symbol, **kwargs):
    return {"symbol": symbol, "code": symbol.split('.')[0], "exchange": symbol.split('.')[1],
            "type": "stock", "name": "示例股份", **kwargs}


@pytest.mark.parametrize("item,expected", [
    (instrument("600000.SH"), ("main", "a_share", False)),
    (instrument("302001.SZ"), ("chinext", "a_share", False)),
    (instrument("689001.SH"), ("star", "other", False)),
    (instrument("688001.SH"), ("star", "a_share", False)),
    (instrument("920001.BJ"), ("beijing", "a_share", False)),
    (instrument("900901.SH"), (None, "b_share", False)),
    (instrument("200001.SZ"), (None, "b_share", False)),
    (instrument("510300.SH", type="etf"), (None, "other", None)),
    (instrument("000001.SZ", exchange="SH"), (None, None, False)),
    (instrument("000001.SZ", name="*ST示例"), ("main", "a_share", True)),
    (instrument("000001.SZ", name="000001"), ("main", "a_share", None)),
    (instrument("000001.SZ", name=""), ("main", "a_share", None)),
    (instrument("000001.SZ", ext={"is_st": False}), ("main", "a_share", False)),
    (instrument("000001.SZ", ext={"is_st": None, "board": "star"}), (None, "a_share", None)),
    (instrument("000001.SZ", type=None), (None, None, None)),
])
def test_scope_metadata_requires_coherent_source(item, expected):
    row = _flatten_instruments([item], source="test-provider")[0]
    assert (row["board"], row["security_type"], row["is_st"]) == expected
    assert row["metadata_source"] == "test-provider"
    assert row["metadata_observed_at"]
    assert row["metadata_rule_version"] == "instrument-scope-v1"
    assert row["metadata_basis"]


def test_refresh_preserves_previous_display_name_and_repairs_partial_ladder_cache(tmp_path, monkeypatch):
    from datetime import date

    from app.services import instrument_sync
    from app.services.screener import ScreenerService
    from app.tickflow.repository import DataStore, KlineRepository

    initial = [instrument("600000.SH", name="浦发银行"), instrument("000001.SZ", name="旧名")]
    source = _flatten_instruments(initial)
    monkeypatch.setattr(instrument_sync, "_fetch_instruments_via_provider", lambda: source)
    instrument_sync.sync_instruments(tmp_path)
    source = _flatten_instruments([instrument("600000.SH", name=""), instrument("000001.SZ", name="新名")])
    instrument_sync.sync_instruments(tmp_path)
    repo = KlineRepository(DataStore(tmp_path))
    try:
        inst = repo.get_instruments().sort("symbol")
        assert inst["name"].to_list() == ["新名", "浦发银行"]
        assert inst.filter(pl.col("symbol") == "600000.SH")["is_st"].item() is None
        day = date(2026, 10, 20)
        repo.merge_live_enriched_asset("stock", pl.DataFrame({
            "symbol": ["600000.SH", "000001.SZ"], "name": ["600000.SH", "行情名"], "date": [day, day],
        }))
        frame = ScreenerService(repo)._load_enriched_for_date(day)
        assert dict(frame.select("symbol", "name").iter_rows()) == {"600000.SH": "浦发银行", "000001.SZ": "行情名"}
    finally:
        repo.db.close()
