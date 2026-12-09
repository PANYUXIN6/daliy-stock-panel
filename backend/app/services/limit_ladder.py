"""连板梯队与高标情绪编排服务。

证券池统一收敛至沪深主板(60/00)与创业板(30)非 ST 普通 A 股，
与 indicators/abnormal_rules.py 原生规则池 100% 同构。
"""
from __future__ import annotations

import logging
import math
from bisect import bisect_left
from collections import defaultdict
from contextlib import suppress
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl

from app.db_safe import is_valid_ext_ident, quote_ident
from app.indicators.abnormal_rules import (
    BENCHMARKS,
    LOOKBACK,
    advance,
    benchmark_key,
    classify_abnormal_badges,
    is_positive_key_monitoring,
    positive_severe_reasons,
    project_headroom,
    replay_recent,
)
from app.indicators.pipeline import current_benchmark_returns
from app.market_time import cn_today
from app.parquet import scan_daily_parquet, scan_enriched_parquet
from app.price_limits import is_no_limit_day, parse_listing_date
from app.services import abnormal_moves
from app.services.evening_report_inputs import _factor_events, _raw_halt
from app.services.postmarket import read_suspensions
from app.services.regulatory_stance import _resolve_calendar, get_regulatory_stance
from app.services.screener import ScreenerService
from app.services.sector_attribution import attribute_sectors_for_date

logger = logging.getLogger(__name__)


def _one_word_limit_expr(status_main: str, columns: list[str]) -> Any:
    required = {"open", "high", "low", "close", "status"}
    if not required.issubset(columns):
        return pl.lit(False)
    return (
        (pl.col("status") == status_main)
        & (pl.col("close") > 0)
        & (pl.col("open") == pl.col("high"))
        & (pl.col("high") == pl.col("low"))
        & (pl.col("low") == pl.col("close"))
    ).fill_null(False)


def parse_ext_columns(ext_columns: str) -> list[tuple[str, str]]:
    """解析 'config_id1.field1,config_id2.field2' 为 [(config_id, field_name), ...]。"""
    result = []
    for part in ext_columns.split(","):
        part = part.strip()
        if "." not in part:
            continue
        config_id, field_name = part.split(".", 1)
        config_id = config_id.strip()
        field_name = field_name.strip()
        if not config_id or not field_name:
            continue
        if not is_valid_ext_ident(config_id) or "\x00" in field_name:
            continue
        result.append((config_id, field_name))
    return result


def filter_pure_universe(df: pl.DataFrame) -> pl.DataFrame:
    """仅保留沪深主板(60/00)与创业板(30)非 ST 普通 A 股。"""
    if df.is_empty() or "symbol" not in df.columns:
        return df
    has_name = "name" in df.columns
    has_st = "is_st" in df.columns
    cols = ["symbol"] + (["name"] if has_name else []) + (["is_st"] if has_st else [])
    keep = [
        bool(
            row.get("symbol")
            and not (has_st and row.get("is_st") is True)
            and benchmark_key(str(row["symbol"]).upper(), row.get("name") if has_name else None) is not None
        )
        for row in df.select(cols).iter_rows(named=True)
    ]
    return df.filter(pl.Series("_pure", keep))


def _finite(v: Any) -> float | None:
    if isinstance(v, (int, float)) and math.isfinite(v):
        return float(v)
    return None


def _compact_headroom(hr: dict[str, Any] | None, result: dict[str, Any] | None) -> dict[str, Any] | None:
    if not hr or hr.get("status") != "known":
        return None
    windows = (result or {}).get("windows") or {}
    same_dir = windows.get("same_dir_10d") or {}
    return {
        "mode": hr.get("mode"),
        "severe_cap_pct": hr.get("severe_cap_pct"),
        "severe_trigger_price": hr.get("severe_trigger_price"),
        "ordinary_cap_pct": hr.get("ordinary_cap_pct"),
        "ordinary_trigger_price": hr.get("ordinary_trigger_price"),
        "remaining_severe_from_last_pct": hr.get("remaining_severe_from_last_pct"),
        "remaining_ordinary_from_last_pct": hr.get("remaining_ordinary_from_last_pct"),
        "binding_window": hr.get("binding_window"),
        "severe_reasons": list(hr.get("severe_reasons") or []),
        "limit_triggers_severe": hr.get("limit_triggers_severe"),
        "limit_triggers_ordinary": hr.get("limit_triggers_ordinary"),
        "same_dir_up": same_dir.get("up", hr.get("prior_same_dir_up")),
        "same_dir_threshold": same_dir.get("threshold", hr.get("same_dir_threshold")),
        "key_monitoring": (result or {}).get("key_monitoring") if is_positive_key_monitoring(result) else None,
    }


def _compact_windows(result: dict[str, Any] | None) -> dict[str, Any]:
    windows = (result or {}).get("windows") or {}
    out: dict[str, Any] = {}
    for key in ("3d", "10d", "30d", "same_dir_10d", "turnover_3d"):
        w = windows.get(key)
        if not w:
            continue
        item = {
            "value": round(float(w["value"]), 6) if _finite(w.get("value")) is not None else None,
            "threshold": w.get("threshold"),
            "closeness": round(float(w["closeness"]), 4) if _finite(w.get("closeness")) is not None else None,
        }
        if "span" in w:
            item["span"] = w["span"]
        if key == "same_dir_10d":
            item["up"] = w.get("up", 0)
            item["down"] = w.get("down", 0)
        if key == "turnover_3d":
            item["total"] = round(float(w["total"]), 4) if _finite(w.get("total")) is not None else None
        out[key] = item
    return out


def _dated_paths(root: Path, table: str, days: list[str]) -> list[Path]:
    return [p for d in days for p in sorted((root / table / f"date={d}").glob("*.parquet"))]


def _replay_subset_for_as_of(
    root: Path,
    as_of: date,
    rows_by_sym: dict[str, dict[str, Any]],
    *,
    quote_service: Any = None,
) -> dict[str, dict[str, Any]]:
    """对候选子集（~60-150只）计算截至 as_of 的异动状态、双时点安全空间与博弈徽章。"""
    if not rows_by_sym:
        return {}
    as_of_s = as_of.isoformat()
    calendar = _resolve_calendar(root, as_of_s)
    if not calendar or calendar[-1] != as_of_s:
        return {}

    today = cn_today()
    live_syms = {
        sym for sym, r in rows_by_sym.items()
        if r.get("quote_ts") is not None and as_of == today
    }

    meta_path = root / "instruments" / "instruments.parquet"
    meta: dict[str, dict[str, Any]] = {}
    if meta_path.is_file():
        with suppress(OSError, pl.exceptions.PolarsError):
            meta = {
                str(r["symbol"]).upper(): r
                for r in pl.read_parquet(meta_path).iter_rows(named=True)
                if r.get("symbol")
            }

    replay_days = calendar[-(LOOKBACK + 1):]
    cand_list = sorted(rows_by_sym)
    stock_files = _dated_paths(root, "kline_daily_enriched", replay_days)
    index_files = _dated_paths(root, "kline_index_daily", replay_days)
    raw_files = _dated_paths(root, "kline_daily", replay_days)
    if not stock_files and not live_syms:
        return {}

    stocks_df = (
        scan_enriched_parquet(stock_files)
        .filter(pl.col("symbol").is_in(cand_list) & pl.col("quote_ts").is_null())
        .select("symbol", pl.col("date").cast(pl.String), "close", "turnover_rate", "raw_close")
        .collect()
        if stock_files
        else pl.DataFrame()
    )
    factors = _factor_events(root, as_of, cand_list)
    invalid_syms = set(factors.filter(pl.col("ex_factor").is_null())["symbol"]) if factors is not None else set()

    halts: dict[str, set[str]] = defaultdict(set)
    for item in read_suspensions(root, replay_days):
        s = str(item["symbol"]).upper()
        if s in rows_by_sym:
            halts[s].add(str(item["date"])[:10])
    if raw_files:
        formal_raw = (
            scan_daily_parquet(raw_files)
            .filter(pl.col("symbol").is_in(cand_list) & pl.col("quote_ts").is_null())
            .select("symbol", pl.col("date").cast(pl.String), _raw_halt().fill_null(False).alias("halted"))
            .collect()
        )
        if not stocks_df.is_empty():
            stocks_df = stocks_df.join(formal_raw.filter(~pl.col("halted")), on=["symbol", "date"], how="semi")
        for s, d in formal_raw.filter(pl.col("halted")).select("symbol", "date").iter_rows():
            halts[str(s).upper()].add(str(d)[:10])

    groups = stocks_df.partition_by("symbol", as_dict=True, include_key=False) if not stocks_df.is_empty() else {}
    indices: dict[str, dict[str, float]] = defaultdict(dict)
    if index_files:
        idx_df = (
            scan_daily_parquet(index_files)
            .filter(pl.col("symbol").is_in(list(BENCHMARKS.values())) & pl.col("quote_ts").is_null())
            .select("symbol", pl.col("date").cast(pl.String), "close")
            .collect()
        )
        for s, d, c in idx_df.iter_rows():
            indices[str(s)][str(d)[:10]] = float(c)

    bench_returns: dict[str, float] = {}
    if live_syms:
        quotes = quote_service.get_index_quotes() if quote_service else None
        bench_returns = current_benchmark_returns(quotes, today)

    out: dict[str, dict[str, Any]] = {}
    for sym in cand_list:
        row = rows_by_sym[sym]
        bkey = benchmark_key(sym, row.get("name"))
        if not bkey:
            continue
        bench = BENCHMARKS[bkey]
        group = groups.get((sym,))
        bars: dict[str, tuple[float | None, float | None]] = {}
        raw_closes: dict[str, float | None] = {}
        if group is not None:
            for d, c, tr, rc in group.iter_rows():
                bars[d] = (None if sym in invalid_syms else c, tr)
                raw_closes[d] = _finite(rc) or _finite(c)
        sym_halts = set(halts.get(sym, ()))
        sym_halts.difference_update(bars)
        listing = str(meta.get(sym, {}).get("listing_date") or "")
        is_live = sym in live_syms
        sessions = replay_days[:-1] if is_live else replay_days
        if not sessions:
            continue

        state, result, traces = replay_recent(sym, sessions, bars, indices[bench], sym_halts, listing, trace_days=1)
        prev_day = replay_days[-2] if len(replay_days) >= 2 else None
        close_qfq = _finite(row.get("close"))
        raw_close = _finite(row.get("raw_close")) or close_qfq
        chg = _finite(row.get("change_pct"))
        high_qfq = _finite(row.get("high"))
        is_lu = bool(row.get("status") == "limit_up" or row.get("signal_limit_up"))

        if is_live:
            rt = chg
            idx_rt = bench_returns.get(state.benchmark)
            est_stock = state.prev_stock * (1.0 + rt) if state.prev_stock and rt is not None else close_qfq
            est_idx = state.prev_index * (1.0 + idx_rt) if state.prev_index and idx_rt is not None else None
            listed = parse_listing_date(listing)
            free = (
                is_no_limit_day(sym, listed, today, day_rank=len(calendar) - bisect_left(calendar, listing))
                if listed
                else False
            )
            live_result = advance(
                state, as_of_s, est_stock, est_idx, _finite(row.get("turnover_rate")),
                unrestricted=free, estimate=True,
            )
            prev_raw = raw_closes.get(prev_day) if prev_day else None
            if prev_raw is None and raw_close and chg is not None and (1.0 + chg) > 0:
                prev_raw = raw_close / (1.0 + chg)
            today_hr = project_headroom(
                state, as_of_s, state.prev_stock, prev_raw or state.prev_stock,
                symbol=sym, est_index=est_idx, current_qfq=est_stock, mode="today",
            )
            high_pct = (high_qfq / state.prev_stock - 1.0) if high_qfq and state.prev_stock else None
            badges = classify_abnormal_badges(
                live_result, today_headroom=today_hr, next_day_headroom=None,
                is_limit_up=is_lu, close_pct=chg, high_pct=high_pct,
            )
            out[sym] = {
                "result": live_result,
                "headroom": _compact_headroom(today_hr, live_result),
                "windows": _compact_windows(live_result),
                "badges": badges,
                "is_intraday_estimate": True,
            }
        else:
            prev_state = traces[-1][1] if traces else None
            today_hr = None
            if prev_state is not None:
                prev_raw = raw_closes.get(prev_day) if prev_day else None
                idx_today = indices[bench].get(as_of_s)
                today_hr = project_headroom(
                    prev_state, as_of_s, prev_state.prev_stock, prev_raw or prev_state.prev_stock,
                    symbol=sym, est_index=idx_today, mode="today",
                )
            next_hr = project_headroom(
                state, None, close_qfq or state.prev_stock, raw_close or state.prev_stock,
                symbol=sym, mode="next_day",
            )
            prev_qfq = prev_state.prev_stock if prev_state else None
            high_pct = (high_qfq / prev_qfq - 1.0) if high_qfq and prev_qfq else None
            badges = classify_abnormal_badges(
                result, today_headroom=today_hr, next_day_headroom=next_hr,
                is_limit_up=is_lu, close_pct=chg, high_pct=high_pct,
            )
            out[sym] = {
                "result": result,
                "headroom": _compact_headroom(next_hr, result),
                "windows": _compact_windows(result),
                "badges": badges,
                "is_intraday_estimate": False,
            }
    return out


def _join_ext_columns(df: pl.DataFrame, repo: Any, ext_columns: str | None) -> tuple[pl.DataFrame, list[str]]:
    ext_specs = parse_ext_columns(ext_columns) if ext_columns else []
    ext_col_names: list[str] = []
    if not ext_specs:
        return df, ext_col_names

    db = repo.store.db
    data_dir = repo.store.data_dir
    from app.api.ext_data import _read_ext_dataframe
    from app.services.ext_data import ExtConfigStore

    ext_store = ExtConfigStore(data_dir)
    configs = {c.id: c for c in ext_store.load_all()}

    def _dedup_ext(frame: pl.DataFrame, field: str, out_col: str) -> pl.DataFrame | None:
        if frame.is_empty() or "symbol" not in frame.columns or field not in frame.columns:
            return None
        return (
            frame.select(["symbol", field])
            .unique(subset=["symbol"], keep="last")
            .rename({field: out_col})
        )

    for config_id, field_name in ext_specs:
        view_name = f"ext_{config_id}"
        ext_col_name = f"{config_id}__{field_name}"
        try:
            cfg = configs.get(config_id)
            if cfg:
                ext_df, _ = _read_ext_dataframe(cfg, data_dir)
            else:
                ext_df = pl.from_arrow(db.query(
                    f"SELECT symbol, {quote_ident(field_name)} FROM {view_name}"
                ).arrow())
            joined = _dedup_ext(ext_df, field_name, ext_col_name)
            if joined is not None:
                df = df.join(joined, on="symbol", how="left")
                ext_col_names.append(ext_col_name)
        except Exception:  # noqa: BLE001 -- 可选扩展列失败不能阻断基础梯队读取
            logger.warning("梯队扩展列 %s.%s 加载失败", config_id, field_name, exc_info=True)
    return df, ext_col_names


def build_limit_ladder(
    repo: Any,
    *,
    as_of: date | None = None,
    direction: str = "up",
    ext_columns: str | None = None,
    depth_service: Any = None,
    quote_service: Any = None,
) -> dict[str, Any] | None:
    """构建纯净池(沪深主板+创业板非ST)连板/连跌梯队，附主驱动板块归因与异动空间徽章。"""
    is_down = direction == "down"
    if is_down:
        sig_col, consec_col, broken_col = "signal_limit_down", "consecutive_limit_downs", "signal_limit_down_recovery"
        status_main, status_broken, status_failed = "limit_down", "recovery", "failed"
    else:
        sig_col, consec_col, broken_col = "signal_limit_up", "consecutive_limit_ups", "signal_broken_limit_up"
        status_main, status_broken, status_failed = "limit_up", "broken", "failed"

    svc = ScreenerService(repo)
    target = as_of or svc.latest_date()
    if not target:
        return None

    full_df = filter_pure_universe(svc._load_enriched_for_date(target))
    if full_df.is_empty():
        return {"as_of": str(target), "tiers": [], "counts": {"up": 0, "down": 0}}

    pure_symbols = set(full_df["symbol"].drop_nulls().to_list())
    count_up_raw = int(full_df.filter(pl.col("signal_limit_up").fill_null(False)).height) if "signal_limit_up" in full_df.columns else 0
    count_down_raw = int(full_df.filter(pl.col("signal_limit_down").fill_null(False)).height) if "signal_limit_down" in full_df.columns else 0

    up_map: dict = {}
    down_map: dict = {}
    fake_up = 0
    fake_down = 0
    sealed_up_ready = False
    sealed_down_ready = False
    if depth_service:
        raw_up_map = depth_service.get_sealed_map(target, is_down=False) or {}
        raw_down_map = depth_service.get_sealed_map(target, is_down=True) or {}
        up_map = {s: v for s, v in raw_up_map.items() if s in pure_symbols}
        down_map = {s: v for s, v in raw_down_map.items() if s in pure_symbols}
        sealed_up_ready = bool(raw_up_map) and depth_service.is_sealed_ready(target)
        sealed_down_ready = bool(raw_down_map) and depth_service.is_sealed_ready(target)
        fake_up = sum(1 for v in up_map.values() if v.get("sealed") is False)
        fake_down = sum(1 for v in down_map.values() if v.get("sealed") is False)
    count_up = max(0, count_up_raw - fake_up) if sealed_up_ready else count_up_raw
    count_down = max(0, count_down_raw - fake_down) if sealed_down_ready else count_down_raw

    def _count_sealed(m: dict, ready: bool) -> dict[str, int]:
        if not m or not ready:
            return {"real": 0, "fake": 0, "pending": 0}
        return {
            "real": sum(1 for v in m.values() if v.get("sealed") is True),
            "fake": sum(1 for v in m.values() if v.get("sealed") is False),
            "pending": sum(1 for v in m.values() if v.get("sealed") is None),
        }

    sealed_counts_up = _count_sealed(up_map, sealed_up_ready)
    sealed_counts_down = _count_sealed(down_map, sealed_down_ready)

    prev_consec = svc.load_prior_consecutive(target, consec_col)
    df = full_df.join(prev_consec, on="symbol", how="left") if not prev_consec.is_empty() else full_df.with_columns(pl.lit(0).cast(pl.UInt32).alias("prev_consec"))

    is_limit = pl.col(sig_col).fill_null(False) if sig_col in df.columns else pl.lit(False)
    is_broken = pl.col(broken_col).fill_null(False) if broken_col in df.columns else pl.lit(False)
    consec = pl.col(consec_col).fill_null(0) if consec_col in df.columns else pl.lit(0)
    prev_c = pl.col("prev_consec").fill_null(0)
    is_failed = ~is_limit & ~is_broken & (prev_c > 0)

    df = df.with_columns([
        pl.when(is_limit).then(pl.lit(status_main))
        .when(is_broken).then(pl.lit(status_broken))
        .when(is_failed).then(pl.lit(status_failed))
        .otherwise(None).alias("status"),
        pl.when(is_limit).then(consec)
        .when(is_broken | is_failed).then(prev_c + 1)
        .otherwise(0).cast(pl.UInt32).alias("boards"),
    ]).filter(pl.col("status").is_not_null() & (pl.col("boards") > 0))

    sealed_ready = False
    sealed_age: float | None = None
    if depth_service:
        sealed_map = down_map if is_down else up_map
        sealed_ready = sealed_down_ready if is_down else sealed_up_ready
        sealed_age = depth_service.get_sealed_age(target) if sealed_ready else None
        if sealed_map:
            sealed_rows = pl.DataFrame({
                "symbol": list(sealed_map.keys()),
                "_sealed": [v.get("sealed") for v in sealed_map.values()],
                "_sealed_vol": [v.get("vol") for v in sealed_map.values()],
            })
            df = df.join(sealed_rows, on="symbol", how="left")
            df = df.with_columns(
                pl.when(
                    (pl.col("status") == status_main) & pl.col("_sealed").is_not_null() & (pl.col("_sealed") == False)  # noqa: E712
                ).then(pl.lit(status_broken)).otherwise(pl.col("status")).alias("status"),
                pl.when((pl.col("status") == status_main) & (pl.col("_sealed") == True)).then(pl.lit("real"))  # noqa: E712
                .when(pl.col("_sealed") == False).then(pl.lit("fake"))  # noqa: E712
                .when((pl.col("status") == status_main) & pl.col("_sealed").is_null()).then(pl.lit("pending"))
                .otherwise(None).alias("sealed_status"),
                pl.col("_sealed_vol").alias("sealed_vol"),
            ).drop(["_sealed", "_sealed_vol"])
        else:
            df = df.with_columns(pl.lit(None).alias("sealed_status"), pl.lit(None).alias("sealed_vol"))
    else:
        df = df.with_columns(pl.lit(None).alias("sealed_status"), pl.lit(None).alias("sealed_vol"))

    df = df.with_columns(_one_word_limit_expr(status_main, df.columns).alias("is_one_word"))
    df, ext_col_names = _join_ext_columns(df, repo, ext_columns)

    # 保留异动空间计算所需的轻量辅助列，输出前剥离内部列
    helper_cols = [c for c in ("high", "raw_close", "turnover_rate", "quote_ts") if c in df.columns]
    cols = ["symbol", "name", "close", "change_pct", "boards", "status", consec_col, "sealed_status", "sealed_vol", "is_one_word", *ext_col_names]
    select_cols = list(dict.fromkeys([c for c in (*cols, *helper_cols) if c in df.columns]))
    status_order = (
        pl.when(pl.col("status") == status_main).then(0)
        .when(pl.col("status") == status_broken).then(1)
        .otherwise(2).alias("_status_order")
    )
    df = df.select(select_cols).with_columns(status_order).sort(["boards", "_status_order"], descending=[True, False]).drop("_status_order")

    rows = df.to_dicts()
    rows_by_sym: dict[str, dict[str, Any]] = {}
    symbol_boards: dict[str, int] = {}
    for r in rows:
        for k, v in list(r.items()):
            if isinstance(v, float) and not math.isfinite(v):
                r[k] = None
        sym = str(r["symbol"]).upper()
        rows_by_sym[sym] = r
        symbol_boards[sym] = int(r.get("boards") or 1)

    # 主驱动板块归因 + 异动安全空间与博弈徽章（仅对命中的梯队子集计算）
    data_dir = getattr(getattr(repo, "store", None), "data_dir", None)
    sector_map = attribute_sectors_for_date(
        repo, target, list(rows_by_sym), full_df, symbol_boards=symbol_boards,
    ) if rows_by_sym else {}
    abnormal_map: dict[str, dict[str, Any]] = {}
    if not is_down and data_dir is not None and rows_by_sym:
        with suppress(OSError, ValueError, pl.exceptions.PolarsError):
            abnormal_map = _replay_subset_for_as_of(Path(data_dir), target, rows_by_sym, quote_service=quote_service)

    strip_helpers = set(helper_cols) - set(cols)
    tiers: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        sym = str(r["symbol"]).upper()
        for hc in strip_helpers:
            r.pop(hc, None)
        sec = sector_map.get(sym)
        if sec:
            r["primary_sector"] = sec["primary_sector"]
            r["secondary_sectors"] = sec["secondary_sectors"]
            r["is_independent"] = sec["is_independent"]
            r["industry_l2"] = sec["industry_l2"]
            r["primary_sector_stats"] = sec["primary_stats"]
        else:
            r["primary_sector"] = None
            r["secondary_sectors"] = []
            r["is_independent"] = True
            r["industry_l2"] = None
            r["primary_sector_stats"] = None
        ab = abnormal_map.get(sym)
        if ab:
            r["headroom"] = ab["headroom"]
            r["abnormal_badges"] = ab["badges"]
            r["abnormal_windows"] = ab["windows"]
        else:
            r["headroom"] = None
            r["abnormal_badges"] = []
            r["abnormal_windows"] = None
        tiers.setdefault(int(r.get("boards") or 0), []).append(r)

    tier_list = [
        {"boards": n, "count": len(stocks), "stocks": stocks}
        for n, stocks in sorted(tiers.items(), key=lambda x: -x[0])
    ]
    return {
        "as_of": str(target),
        "tiers": tier_list,
        "counts": {"up": count_up, "down": count_down},
        "counts_raw": {"up": count_up_raw, "down": count_down_raw},
        "sealed_ready": sealed_ready,
        "sealed_age": round(sealed_age, 0) if sealed_age is not None else None,
        "sealed_counts": {
            "real": sum(1 for t in tier_list for s in t.get("stocks", []) if s.get("sealed_status") == "real"),
            "fake": sum(1 for t in tier_list for s in t.get("stocks", []) if s.get("sealed_status") == "fake"),
            "pending": sum(1 for t in tier_list for s in t.get("stocks", []) if s.get("sealed_status") == "pending"),
        },
        "sealed_counts_up": sealed_counts_up,
        "sealed_counts_down": sealed_counts_down,
    }


def _positive_closeness(windows: dict[str, Any], *, keys: tuple[str, ...], change_pct: float | None = None) -> float:
    best = 0.0
    for k in keys:
        w = windows.get(k)
        if not w:
            continue
        if k == "same_dir_10d":
            up_cnt = int(w.get("up") or 0)
            threshold = float(w.get("threshold") or 4)
            if up_cnt > 0 and threshold > 0:
                best = max(best, up_cnt / threshold)
        elif k == "turnover_3d":
            if (change_pct is None or change_pct >= 0) and (w.get("closeness") or 0.0) > 0:
                best = max(best, float(w["closeness"]))
        else:
            if (w.get("value") or 0.0) > 0:
                best = max(best, float(w.get("closeness") or 0.0))
    return best


def build_high_board_emotion(
    repo: Any,
    *,
    as_of: date | None = None,
    quote_service: Any = None,
) -> dict[str, Any]:
    """构建「高标情绪」三档互斥异动全景(严重异动 / 异动 / 即将异动)。"""
    svc = ScreenerService(repo)
    target = as_of or svc.latest_date()
    empty = {
        "as_of": str(target) if target else None,
        "is_intraday_estimate": False,
        "counts": {"severe": 0, "ordinary": 0, "approaching": 0, "total": 0},
        "groups": [
            {"id": "severe", "label": "严重异动", "subtitle": "红线监控与特停区", "count": 0, "stocks": []},
            {"id": "ordinary", "label": "异动", "subtitle": "一般异动活跃博弈区", "count": 0, "stocks": []},
            {"id": "approaching", "label": "即将异动", "subtitle": "首次触线预警区", "count": 0, "stocks": []},
        ],
    }
    if not target:
        return empty

    root = Path(repo.store.data_dir)
    target_s = target.isoformat()
    today = cn_today()
    full_df = filter_pure_universe(svc._load_enriched_for_date(target))
    calendar = _resolve_calendar(root, target_s)
    if full_df.is_empty() or not calendar or calendar[-1] != target_s:
        return empty

    meta_path = root / "instruments" / "instruments.parquet"
    meta: dict[str, dict[str, Any]] = {}
    if meta_path.is_file():
        with suppress(OSError, pl.exceptions.PolarsError):
            meta = {
                str(r["symbol"]).upper(): r
                for r in pl.read_parquet(meta_path).iter_rows(named=True)
                if r.get("symbol")
            }

    row_cols = [
        c for c in (
            "symbol", "name", "close", "raw_close", "high", "change_pct",
            "turnover_rate", "quote_ts", "signal_limit_up", "consecutive_limit_ups",
        )
        if c in full_df.columns
    ]
    bases: dict[str, tuple[dict[str, Any], str]] = {}
    for row in full_df.select(row_cols).iter_rows(named=True):
        sym = str(row["symbol"]).upper()
        info = meta.get(sym, {})
        if info.get("is_current") is False:
            continue
        bases[sym] = (row, str(info.get("listing_date") or ""))

    bench_returns: dict[str, float] = {}
    has_live = any(r.get("quote_ts") is not None and target == today for r, _ in bases.values())
    if has_live:
        quotes = quote_service.get_index_quotes() if quote_service else None
        bench_returns = current_benchmark_returns(quotes, today)

    # 复用 abnormal_moves.daily_states 指纹缓存，全市场热读 <5ms
    evaluated: dict[str, dict[str, Any]] = {}
    projecting = False
    for live in (False, True):
        if live and target != today:
            continue
        subset = [
            (s, listing) for s, (r, listing) in bases.items()
            if (r.get("quote_ts") is not None) == live
        ]
        if not subset:
            continue
        sessions = calendar[:-1] if live else calendar
        if not sessions:
            continue
        states = abnormal_moves.daily_states(root, sessions, subset)
        if not states:
            continue
        for sym, (state, result) in states.items():
            row, listing = bases[sym]
            close_qfq = _finite(row.get("close"))
            raw_close = _finite(row.get("raw_close")) or close_qfq
            chg = _finite(row.get("change_pct"))
            if live:
                projecting = True
                idx_rt = bench_returns.get(state.benchmark)
                est_stock = state.prev_stock * (1.0 + chg) if state.prev_stock and chg is not None else close_qfq
                est_idx = state.prev_index * (1.0 + idx_rt) if state.prev_index and idx_rt is not None else None
                listed = parse_listing_date(listing)
                free = (
                    is_no_limit_day(sym, listed, today, day_rank=len(calendar) - bisect_left(calendar, listing))
                    if listed
                    else False
                )
                result = advance(
                    state, target_s, est_stock, est_idx, _finite(row.get("turnover_rate")),
                    unrestricted=free, estimate=True,
                )
                prev_raw = (raw_close / (1.0 + chg)) if raw_close and chg is not None and (1.0 + chg) > 0 else state.prev_stock
                hr = project_headroom(
                    state, target_s, state.prev_stock, prev_raw, symbol=sym,
                    est_index=est_idx, current_qfq=est_stock, mode="today",
                )
            else:
                hr = project_headroom(
                    state, None, close_qfq or state.prev_stock, raw_close or state.prev_stock,
                    symbol=sym, mode="next_day",
                )
            if result:
                evaluated[sym] = {"row": row, "state": state, "result": result, "headroom_raw": hr, "live": live}

    # 拉取当前仍在停牌核查的高标
    stance_data = get_regulatory_stance(repo, target)
    active_halts = {
        h["symbol"]: h
        for h in stance_data.get("halt_checks", [])
        if h.get("is_active_halt") and not h.get("is_matter_halt")
    }

    severe_items: list[dict[str, Any]] = []
    ordinary_items: list[dict[str, Any]] = []
    approaching_items: list[dict[str, Any]] = []
    matched_rows_by_sym: dict[str, dict[str, Any]] = {}
    matched_boards: dict[str, int] = {}

    # 1) 活跃停牌核查高标直接归入严重异动档
    for sym, h in active_halts.items():
        if sym in evaluated:
            continue
        item = {
            "symbol": sym,
            "name": h.get("name") or meta.get(sym, {}).get("name"),
            "board": "创业板" if sym.startswith("30") else "主板",
            "close": None,
            "change_pct": None,
            "boards": int(h.get("pre_halt_boards") or 0),
            "tier": "severe",
            "sub_reason": h.get("announcement_tag") or "停牌核查中",
            "triggered_rules": [],
            "is_halted": True,
            "halt_info": h,
            "key_monitoring": None,
            "high_risk_severe": True,
            "severe_closeness": float(h.get("pre_halt_closeness") or 1.0),
            "max_pos_closeness": float(h.get("pre_halt_closeness") or 1.0),
            "windows": {},
            "headroom": None,
            "abnormal_badges": [{"code": "halt_check", "label": h.get("announcement_tag") or "停牌核查", "tone": "danger"}],
            "primary_sector": None,
            "secondary_sectors": [],
            "is_independent": True,
            "industry_l2": None,
            "_sort_key": (0, 0, -(h.get("pre_halt_boards") or 0), sym),
        }
        severe_items.append(item)
        matched_boards[sym] = max(1, item["boards"])

    # 2) 全市场扫描归入三档互斥分组
    for sym, bundle in evaluated.items():
        row = bundle["row"]
        res = bundle["result"]
        hr = bundle["headroom_raw"]
        windows = res.get("windows") or {}
        chg = _finite(row.get("change_pct"))
        boards = int(row.get("consecutive_limit_ups") or 0)
        if row.get("signal_limit_up") and boards < 1:
            boards = 1
        km = res.get("key_monitoring")
        km_active = is_positive_key_monitoring(res)
        severe_hit_rules = positive_severe_reasons(res)
        triggered_severe = bool(severe_hit_rules)
        w3 = windows.get("3d") or {}
        w10 = windows.get("10d") or {}
        wt = windows.get("turnover_3d") or {}
        sd = windows.get("same_dir_10d") or {}
        same_up = int(sd.get("up") or 0)
        ordinary_hit_rules = [
            key for key, hit in (
                ("3d", w3.get("value", 0.0) > 0 and w3.get("closeness", 0.0) >= 1.0),
                ("turnover_3d", wt.get("closeness", 0.0) >= 1.0 and (chg is None or chg >= 0)),
            )
            if hit
        ]
        triggered_pos_ordinary = bool(ordinary_hit_rules)
        max_pos_c = _positive_closeness(windows, keys=("3d", "10d", "30d", "turnover_3d"), change_pct=chg)
        sev_pos_c = _positive_closeness(windows, keys=("10d", "30d", "same_dir_10d"), change_pct=chg)
        if hr.get("status") == "known" and hr.get("binding_window") == "same_dir_10d":
            sev_pos_c = max(sev_pos_c, _positive_closeness(windows, keys=("3d",), change_pct=chg))
        halt_info = active_halts.get(sym)

        tier: str | None = None
        sub_reason = ""
        high_risk_severe = False
        sort_key: tuple = (9, 0, 0, sym)

        if halt_info is not None or triggered_severe or km_active:
            tier = "severe"
            if halt_info is not None:
                sub_reason = halt_info.get("announcement_tag") or "停牌核查"
                sort_key = (0, 0, -sev_pos_c, sym)
            elif triggered_severe:
                sub_reason = "当日触发严重异动"
                sort_key = (1, 0, -sev_pos_c, sym)
            else:
                day_cnt = int(km.get("day_count") or 1)
                sub_reason = f"重点监控第 {day_cnt}/{km.get('total_days') or 10} 日"
                sort_key = (2, day_cnt, -sev_pos_c, sym)
            high_risk_severe = True
        elif triggered_pos_ordinary or (
            same_up >= 1
            and (w10.get("value") or 0.0) > 0
            and ((w10.get("value") or 0.0) >= 0.35 or same_up >= 2 or max_pos_c >= 0.70)
        ):
            tier = "ordinary"
            high_risk_severe = bool(
                (hr.get("status") == "known" and hr.get("limit_triggers_severe") is True)
                or sev_pos_c >= 0.80
            )
            if triggered_pos_ordinary:
                sub_reason = "当日触发一般异动"
            else:
                sub_reason = f"10日同向 {same_up}/{sd.get('threshold') or (3 if sym.startswith('30') else 4)}"
            sort_key = (0 if high_risk_severe else 1, -sev_pos_c, -max_pos_c, sym)
        elif max_pos_c >= 0.70 or (
            (w3.get("value") or 0.0) > 0
            and hr.get("status") == "known"
            and hr.get("limit_triggers_ordinary") is True
        ):
            tier = "approaching"
            ord_cap = hr.get("ordinary_cap_pct") if hr.get("status") == "known" else None
            sub_reason = "次日涨停触一般异动" if hr.get("limit_triggers_ordinary") else "偏离接近度 ≥ 70%"
            sort_key = (0 if ord_cap is not None else 1, ord_cap if ord_cap is not None else 9.0, -max_pos_c, sym)

        if tier is None:
            continue

        matched_rows_by_sym[sym] = row
        matched_boards[sym] = max(1, boards)
        card = {
            "symbol": sym,
            "name": row.get("name") or meta.get(sym, {}).get("name"),
            "board": "创业板" if sym.startswith("30") else "主板",
            "close": _finite(row.get("close")),
            "change_pct": chg,
            "boards": boards,
            "is_limit_up": bool(row.get("signal_limit_up")),
            "tier": tier,
            "sub_reason": sub_reason,
            "triggered_rules": severe_hit_rules if triggered_severe else ordinary_hit_rules,
            "is_halted": halt_info is not None,
            "halt_info": halt_info,
            "key_monitoring": km if km_active else None,
            "high_risk_severe": high_risk_severe,
            "severe_closeness": round(sev_pos_c, 4),
            "max_pos_closeness": round(max_pos_c, 4),
            "windows": _compact_windows(res),
            "headroom": _compact_headroom(hr, res),
            "abnormal_badges": [],
            "primary_sector": None,
            "secondary_sectors": [],
            "is_independent": True,
            "industry_l2": None,
            "_sort_key": sort_key,
        }
        if tier == "severe":
            severe_items.append(card)
        elif tier == "ordinary":
            ordinary_items.append(card)
        else:
            approaching_items.append(card)

    # 仅为命中三档的 ~65 只股票补齐当日徽章与主驱动板块归因（直接复用首轮 daily_states 状态，避免二次 90 日异动回放）
    all_cards = [*severe_items, *ordinary_items, *approaching_items]
    all_syms = [c["symbol"] for c in all_cards]
    closed_matched = [
        sym for sym in matched_rows_by_sym
        if sym in evaluated and not evaluated[sym]["live"]
    ]
    prev_states: dict[str, tuple[Any, Any]] = {}
    prev_raw_closes: dict[str, float] = {}
    if closed_matched and len(calendar) >= 2:
        prev_day = calendar[-2]
        prev_states = abnormal_moves.daily_states(
            root, calendar[:-1], [(sym, bases[sym][1]) for sym in closed_matched],
        )
        prev_files = _dated_paths(root, "kline_daily_enriched", [prev_day])
        if prev_files:
            with suppress(OSError, pl.exceptions.PolarsError):
                prev_df = (
                    scan_enriched_parquet(prev_files)
                    .filter(pl.col("symbol").is_in(closed_matched) & pl.col("quote_ts").is_null())
                    .select("symbol", "raw_close", "close")
                    .collect()
                )
                for s, rc, c in prev_df.iter_rows():
                    val = _finite(rc) or _finite(c)
                    if val is not None:
                        prev_raw_closes[str(s)] = val
    sector_map = (
        attribute_sectors_for_date(repo, target, all_syms, full_df, symbol_boards=matched_boards)
        if all_syms
        else {}
    )
    for card in all_cards:
        sym = card["symbol"]
        bundle = evaluated.get(sym)
        if bundle is not None:
            row = bundle["row"]
            state = bundle["state"]
            res = bundle["result"]
            hr = bundle["headroom_raw"]
            chg = _finite(row.get("change_pct"))
            high_qfq = _finite(row.get("high"))
            is_lu = bool(row.get("signal_limit_up"))
            if bundle["live"]:
                high_pct = (high_qfq / state.prev_stock - 1.0) if high_qfq and state.prev_stock else None
                card["abnormal_badges"] = classify_abnormal_badges(
                    res, today_headroom=hr, next_day_headroom=None,
                    is_limit_up=is_lu, close_pct=chg, high_pct=high_pct,
                )
            else:
                prev_pair = prev_states.get(sym)
                prev_state = prev_pair[0] if prev_pair else None
                today_hr = None
                if prev_state is not None:
                    prev_raw = prev_raw_closes.get(sym)
                    if prev_raw is None:
                        raw_close = _finite(row.get("raw_close")) or _finite(row.get("close"))
                        if raw_close and chg is not None and (1.0 + chg) > 0:
                            prev_raw = raw_close / (1.0 + chg)
                    today_hr = project_headroom(
                        prev_state, target_s, prev_state.prev_stock, prev_raw or prev_state.prev_stock,
                        symbol=sym, est_index=state.prev_index, mode="today",
                    )
                prev_qfq = prev_state.prev_stock if prev_state else None
                high_pct = (high_qfq / prev_qfq - 1.0) if high_qfq and prev_qfq else None
                card["abnormal_badges"] = classify_abnormal_badges(
                    res, today_headroom=today_hr, next_day_headroom=hr,
                    is_limit_up=is_lu, close_pct=chg, high_pct=high_pct,
                )
        sec = sector_map.get(sym)
        if sec:
            card["primary_sector"] = sec["primary_sector"]
            card["secondary_sectors"] = sec["secondary_sectors"]
            card["is_independent"] = sec["is_independent"]
            card["industry_l2"] = sec["industry_l2"]

    for group_list in (severe_items, ordinary_items, approaching_items):
        group_list.sort(key=lambda item: item["_sort_key"])
        for item in group_list:
            item.pop("_sort_key", None)

    return {
        "as_of": target_s,
        "is_intraday_estimate": projecting,
        "counts": {
            "severe": len(severe_items),
            "ordinary": len(ordinary_items),
            "approaching": len(approaching_items),
            "total": len(all_cards),
        },
        "groups": [
            {"id": "severe", "label": "严重异动", "subtitle": "红线监控与特停区", "count": len(severe_items), "stocks": severe_items},
            {"id": "ordinary", "label": "异动", "subtitle": "一般异动活跃博弈区", "count": len(ordinary_items), "stocks": ordinary_items},
            {"id": "approaching", "label": "即将异动", "subtitle": "首次触线预警区", "count": len(approaching_items), "stocks": approaching_items},
        ],
    }
