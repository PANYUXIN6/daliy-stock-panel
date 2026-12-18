"""已确认财务验收缺陷：稀疏 schema、部分失败和 BPS 等待取消。"""
from __future__ import annotations

import asyncio
from threading import Event

import httpx
import polars as pl
import pytest

from app.plugins.fuyao import client as fc
from app.plugins.fuyao import provider as fp
from app.plugins.fuyao.provider import FuyaoProvider

_INCOME = {"period_end_ms": 1782748800000, "report_date_ms": 1786723200000,
           "fiscal_year": 2026, "fiscal_period": "Q2", "basic_eps": 2.5}
_SYMBOLS = [f"{600000 + i}.SH" for i in range(101)]


@pytest.mark.parametrize("field", ["roe", "bps"])
def test_metrics_preserves_value_first_present_after_100_rows(field):
    class Client:
        def financial_statements(self, stmt, symbol, **kwargs):
            return [dict(_INCOME)]

        def financial_indicators(self, symbol, report, **kwargs):
            if field == "roe" and symbol == _SYMBOLS[-1]:
                return [{"indicators": [{"index_id": "index_weighted_avg_roe", "value": "12.5"}]}]
            return []

        def valuations_snapshot(self, symbols, **kwargs):
            return [{"thscode": symbol, "pb_mrq": 2.}
                    for symbol in symbols if field == "bps" and symbol == _SYMBOLS[-1]]

        def price_snapshot_batch(self, symbols, **kwargs):
            return [{"thscode": symbol, "last_price": 10.}
                    for symbol in symbols if field == "bps" and symbol == _SYMBOLS[-1]]

    provider = FuyaoProvider()
    provider._client = Client()
    result = provider.get_financials("metrics", _SYMBOLS)

    assert result.height == 101
    assert field in result.columns
    assert result.schema[field] == pl.Float64
    assert result[field].null_count() == 100
    assert result.filter(pl.col("symbol") == _SYMBOLS[-1])[field].item() == (12.5 if field == "roe" else 5.)


def test_provider_worker_error_does_not_forge_job_cancellation():
    second_started = Event()
    cancel_event = Event()

    class Client:
        def financial_statements(self, table, symbol, *, cancel_event=None, **kwargs):
            if symbol == "600000.SH":
                assert second_started.wait(2)
                raise RuntimeError("报表解析失败")
            second_started.set()
            assert cancel_event.wait(2)
            return []

    provider = FuyaoProvider()
    provider._client = Client()
    with pytest.raises(RuntimeError, match="报表解析失败"):
        provider.get_financials("income", ["600000.SH", "600001.SH"], cancel_event=cancel_event)

    assert not cancel_event.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/api/a-share/valuations/snapshot", "/api/a-share/prices/snapshot"])
async def test_provider_cancelling_metrics_at_bps_gate_does_not_send_waiting_request(monkeypatch, endpoint):
    waiting, release = Event(), Event()
    wire = []
    gate_calls = 0

    def wait_slot(cancel_event=None):
        nonlocal gate_calls
        gate_calls += 1
        target = 2 if endpoint.endswith("valuations/snapshot") else 3
        if gate_calls == target:
            waiting.set()
            assert release.wait(3)

    def respond(request):
        wire.append(request.url.path)
        rows = [dict(_INCOME)] if request.url.path.endswith("income-statements") else []
        return httpx.Response(200, json={"code": 0, "data": {"item": rows}})

    client = fc.FuyaoClient("test-key")
    client._http.close()
    client._http = httpx.Client(base_url=fc.BASE_URL, transport=httpx.MockTransport(respond))
    monkeypatch.setattr(fc, "_wait_request_slot", wait_slot)
    monkeypatch.setattr(fc, "_wait_financial_request_slot", lambda cancel_event=None: None)
    provider = FuyaoProvider()
    provider._client = client
    cancel = Event()
    task = asyncio.create_task(asyncio.to_thread(
        provider.get_financials, "metrics", ["600519.SH"], cancel_event=cancel,
    ))
    try:
        assert await asyncio.to_thread(waiting.wait, 2)
        cancel.set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        cancel.set()
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        client.close()

    assert endpoint not in wire


_PARTIAL_SYMBOLS = ["600000.SH", "600519.SH"]
_PARTIAL_STAGES = [
    ("income", "statement"),
    ("metrics", "statement"),
    ("metrics", "indicator"),
    ("metrics", "valuation"),
    ("metrics", "price"),
]


class _PartialFailureClient:
    """两股中的一股在指定取数阶段网络失败，其余请求正常返回。"""

    def __init__(self, stage):
        self.stage = stage
        self.calls = []

    def _fail(self, stage, symbol):
        self.calls.append((stage, symbol))
        if stage == self.stage and symbol == _PARTIAL_SYMBOLS[1]:
            raise fc.FuyaoError(f"网络请求失败: {stage}")

    def financial_statements(self, table, symbol, **kwargs):
        self._fail("statement", symbol)
        return [dict(_INCOME)]

    def financial_indicators(self, symbol, report, **kwargs):
        self._fail("indicator", symbol)
        return [{"indicators": [{"index_id": "index_weighted_avg_roe", "value": "12.5"}]}]

    def valuations_snapshot(self, symbols, **kwargs):
        for symbol in symbols:
            self._fail("valuation", symbol)
        return [{"thscode": symbol, "pb_mrq": 2.} for symbol in symbols]

    def price_snapshot_batch(self, symbols, **kwargs):
        for symbol in symbols:
            self._fail("price", symbol)
        return [{"thscode": symbol, "last_price": 10.} for symbol in symbols]


@pytest.mark.parametrize("table,stage", _PARTIAL_STAGES)
def test_partial_financial_network_failure_does_not_return_complete_table(monkeypatch, table, stage):
    # 快照按一股一批隔离，证明前一批已有数据也不能掩盖后一批失败。
    monkeypatch.setattr(fp, "_VALUATION_BATCH", 1)
    client = _PartialFailureClient(stage)
    provider = FuyaoProvider()
    provider._client = client

    with pytest.raises(fc.FuyaoError, match="网络请求失败") as caught:
        provider.get_financials(table, _PARTIAL_SYMBOLS)

    assert _PARTIAL_SYMBOLS[1] in str(caught.value)
    if stage in {"statement", "indicator"}:
        assert "1/2 只取数失败" in str(caught.value)
    assert (stage, _PARTIAL_SYMBOLS[0]) in client.calls
    assert (stage, _PARTIAL_SYMBOLS[1]) in client.calls
