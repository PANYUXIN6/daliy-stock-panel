"""点时财务硬排雷（严格遵守版本 available_date < D，绝不联网、绝不引入未来函数）。"""
from __future__ import annotations

import logging
from pathlib import Path

import polars as pl

from app.price_limits import is_risk_warning_name
from app.services.evening_report_rules import finite
from app.services.financial_versions import read_versions

logger = logging.getLogger(__name__)
VERSION = "financial-risk-screen-v1"
MAIN_REVENUE_FLOOR = 3e8
CHINEXT_REVENUE_FLOOR = 1e8


def _is_delisting_or_st(name: str | None) -> bool:
    text = str(name or "").strip()
    if not text:
        return False
    return is_risk_warning_name(text) or "退市" in text or text.endswith("退")


def _load_point_in_time_facts(data_dir: Path | None, trade_date: str, symbols: set[str]) -> dict[str, list[dict]]:
    """按 available_date < trade_date 与 (symbol, source) 隔离重建三表各自最新可用期及最新年报事实。"""
    if data_dir is None or not symbols:
        return {}
    needed = {
        "symbol", "source", "period_end", "available_date", "observed_at", "disclosure_type",
        "bps", "bps_basis", "total_assets", "total_liabilities",
        "revenue", "net_income_attributable",
    }
    by_sym_source: dict[tuple[str, str], dict[str, dict[str, dict]]] = {}
    for table in ("metrics", "income", "balance_sheet"):
        try:
            frame = read_versions(Path(data_dir), table, needed)
        except Exception as exc:  # noqa: BLE001 - 本地缺表或读失败时降级为财务待核验
            logger.warning("读取财务版本表 %s 失败: %s", table, exc)
            continue
        if frame.is_empty() or "symbol" not in frame.columns:
            continue
        frame = frame.filter(pl.col("symbol").is_in(list(symbols)))
        if frame.is_empty():
            continue
        if "available_date" in frame.columns:
            avail_expr = pl.col("available_date").cast(pl.String).str.slice(0, 10)
            frame = frame.filter(avail_expr.is_not_null() & (avail_expr != "") & (avail_expr < trade_date))
        if "period_end" in frame.columns:
            period_expr = pl.col("period_end").cast(pl.String).str.slice(0, 10)
            frame = frame.filter(period_expr.is_not_null() & (period_expr != ""))
        if "disclosure_type" in frame.columns:
            frame = frame.filter(
                pl.col("disclosure_type").is_null() | pl.col("disclosure_type").is_in(["formal", "unknown"])
            )
        if frame.is_empty():
            continue
        for row in frame.iter_rows(named=True):
            sym = row.get("symbol")
            avail = str(row.get("available_date") or "")[:10]
            period = str(row.get("period_end") or "")[:10]
            if not avail or not period or avail >= trade_date:
                continue
            if row.get("disclosure_type") not in {"formal", "unknown", None}:
                continue
            source = str(row.get("source") or "")
            slot = by_sym_source.setdefault((sym, source), {"metrics": {}, "income": {}, "balance_sheet": {}})[table]
            prev = slot.get(period)
            if prev is None or (avail, str(row.get("observed_at") or "")) >= (
                str(prev.get("available_date") or "")[:10],
                str(prev.get("observed_at") or ""),
            ):
                slot[period] = row

    summary: dict[str, list[dict]] = {}
    for (sym, source), tables in by_sym_source.items():
        all_rows = [r for tbl in tables.values() for r in tbl.values()]
        if not all_rows:
            continue
        metrics_p = max(tables["metrics"]) if tables["metrics"] else None
        balance_p = max(tables["balance_sheet"]) if tables["balance_sheet"] else None
        annual_p = max((p for p in tables["income"] if p.endswith("-12-31")), default=None)
        income_p = max(tables["income"]) if tables["income"] else None
        latest_p = max(p for p in (metrics_p, balance_p, annual_p, income_p) if p)
        latest_avail = max(str(r.get("available_date") or "")[:10] for r in all_rows)
        summary.setdefault(sym, []).append({
            "source": source,
            "latest_period": latest_p,
            "latest_available_date": latest_avail,
            "metrics_period": metrics_p,
            "metrics": tables["metrics"].get(metrics_p) if metrics_p else {},
            "balance_period": balance_p,
            "balance": tables["balance_sheet"].get(balance_p) if balance_p else {},
            "annual_period": annual_p,
            "annual_income": tables["income"].get(annual_p) if annual_p else {},
        })
    return summary


def _evaluate_source_fact(fact: dict, board: str) -> tuple[tuple, dict]:
    reasons: list[str] = []
    metrics = fact["metrics"] or {}
    balance = fact["balance"] or {}
    annual = fact["annual_income"] or {}

    bps = metrics.get("bps")
    has_bps_check = metrics.get("bps_basis") != "valuation_snapshot" and finite(bps)
    if has_bps_check and float(bps) < 0:
        reasons.append("最新可用财报每股净资产为负")

    assets, liab = balance.get("total_assets"), balance.get("total_liabilities")
    has_balance_check = finite(assets) and finite(liab)
    if has_balance_check and float(assets) < float(liab):
        reasons.append("最新可用资产负债表资不抵债")

    ni, rev = annual.get("net_income_attributable"), annual.get("revenue")
    has_annual_check = finite(ni) and finite(rev)
    rev_floor = CHINEXT_REVENUE_FLOOR if board == "chinext" else MAIN_REVENUE_FLOOR
    if has_annual_check and float(ni) < 0 and float(rev) < rev_floor:
        reasons.append("最近可用年报亏损且营收低于退市警示红线")

    insolvency_verified = has_bps_check or has_balance_check
    annual_verified = has_annual_check
    verified_count = int(insolvency_verified) + int(annual_verified)
    if reasons:
        msg = "；".join(reasons)
        result = {
            "status": "excluded", "excluded": True,
            "reason": msg, "risk_note": msg,
            "latest_period": fact["latest_period"],
            "insolvency_verified": insolvency_verified,
            "annual_verified": annual_verified,
        }
    elif insolvency_verified and annual_verified:
        result = {
            "status": "passed", "excluded": False,
            "reason": None, "risk_note": None,
            "latest_period": fact["latest_period"],
            "insolvency_verified": True,
            "annual_verified": True,
        }
    else:
        result = {
            "status": "unverified", "excluded": False,
            "reason": None, "risk_note": "财务待核验",
            "latest_period": fact["latest_period"],
            "insolvency_verified": insolvency_verified,
            "annual_verified": annual_verified,
        }
    rank_key = (fact["latest_period"], verified_count, fact["latest_available_date"], fact["source"])
    return rank_key, result


def screen_financial_risks(
    data_dir: Path | None,
    trade_date: str,
    securities: list[dict],
) -> dict[str, dict]:
    """批量评估证券列表在 trade_date 当日的点时财务硬排雷结果（纯只读）。

    返回 symbol -> {status: passed|excluded|unverified, excluded: bool, reason: str|None, risk_note: str|None}。
    """
    symbols = {str(s["symbol"]) for s in securities if s.get("symbol")}
    facts_by_sym = _load_point_in_time_facts(data_dir, trade_date, symbols)
    results: dict[str, dict] = {}
    for sec in securities:
        sym = str(sec.get("symbol") or "")
        if not sym:
            continue
        name = sec.get("name")
        board = sec.get("board") or ("chinext" if sym.startswith(("300", "301", "302")) else "main")
        if _is_delisting_or_st(name):
            results[sym] = {
                "status": "excluded", "excluded": True,
                "reason": "ST或退市整理期", "risk_note": "ST或退市整理期",
            }
            continue
        source_facts = facts_by_sym.get(sym)
        if not source_facts:
            results[sym] = {
                "status": "unverified", "excluded": False,
                "reason": None, "risk_note": "财务待核验",
            }
            continue
        evaluated = [_evaluate_source_fact(f, board) for f in source_facts]
        results[sym] = max(evaluated, key=lambda item: item[0])[1]
    return results


def prewarm_missing_financials(
    repo,
    capset,
    symbols: list[str],
    *,
    max_batch: int = 50,
    tables: tuple[str, ...] = ("income", "balance_sheet"),
    cancel_check=None,
) -> dict:
    """对当前财务源尚缺核心排雷表（含年报利润表/资产负债表）的候选按 (symbol, table) 粒度补拉；失败软降级不阻断晚报。"""
    from app.services import financial_demand, preferences

    check = cancel_check or (lambda: None)
    if not symbols or capset is None:
        return {"status": "skipped", "requested": 0}
    supported = set(financial_demand.supported_tables(capset))
    avail_tables = [t for t in tables if t in supported]
    if not avail_tables:
        return {"status": "skipped", "requested": 0}
    data_dir = Path(repo.store.data_dir)
    current_source = preferences.get_financial_provider()
    existing_by_table: dict[str, set[str]] = {}
    for table in avail_tables:
        covered: set[str] = set()
        try:
            df = read_versions(data_dir, table, {"symbol", "source", "period_end", "disclosure_type"})
            if not df.is_empty() and "symbol" in df.columns:
                df = df.filter(pl.col("symbol").is_in(list(symbols)))
                for row in df.iter_rows(named=True):
                    if str(row.get("source") or "") != current_source:
                        continue
                    if row.get("disclosure_type") not in {"formal", "unknown", None}:
                        continue
                    if table == "income" and not str(row.get("period_end") or "")[:10].endswith("-12-31"):
                        continue
                    sym = row.get("symbol")
                    if sym:
                        covered.add(str(sym))
        except Exception:  # noqa: BLE001
            covered = set()
        existing_by_table[table] = covered
    missing_tables_by_sym: dict[str, list[str]] = {}
    for sym in sorted(set(symbols)):
        missing_tbls = [t for t in avail_tables if sym not in existing_by_table.get(t, ())]
        if missing_tbls:
            missing_tables_by_sym[sym] = missing_tbls
    missing = list(missing_tables_by_sym)[:max_batch]
    if not missing:
        return {"status": "ok", "requested": 0, "warmed": 0}
    warmed = 0
    for sym in missing:
        ok = False
        for table in missing_tables_by_sym[sym]:
            check()
            try:
                res = financial_demand.fetch_stock(data_dir, capset, sym, table, allow_empty=True)
                if isinstance(res, dict) and int(res.get("rows") or 0) > 0 and not res.get("reused"):
                    ok = True
            except Exception as exc:  # noqa: BLE001 - 单股超时或源缺失不阻断主管道
                logger.debug("盘后候选财报预热跳过 %s(%s): %s", sym, table, exc)
        if ok:
            warmed += 1
    return {"status": "ok", "requested": len(missing), "warmed": warmed}
