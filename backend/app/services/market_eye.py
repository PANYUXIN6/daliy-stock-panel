"""L1 统一盘眼事实快照 MarketEyeSnapshot：只保存客观事实，不输出仓位建议。"""
from __future__ import annotations

import logging
from datetime import date
from pathlib import Path

import polars as pl

from app.indicators.abnormal_rules import BENCHMARKS
from app.market_time import cn_now
from app.parquet import scan_daily_parquet, scan_enriched_parquet
from app.polars_guard import guarded_collect
from app.price_limits import is_risk_warning_name
from app.services.evening_report_rules import finite
from app.services.evening_report_store import atomic_json, read_json
from app.tickflow.sector_review_reader import SectorReviewReader

logger = logging.getLogger(__name__)

VERSION = "market-eye-v2"
SLOTS = ("0925", "1430", "close")
_INDEX_CONTEXT_CODES = ("000001.SH", "399006.SZ")


def snapshot_path(data_dir: Path, day: str, slot: str = "close") -> Path:
    if slot not in SLOTS:
        raise ValueError(f"非法盘眼时点槽: {slot}")
    iso = date.fromisoformat(day).isoformat()
    root = Path(data_dir).resolve() / "market_eye" / f"slot={slot}"
    path = root / f"date={iso}.json"
    if path.resolve() != path:
        raise ValueError("盘眼归档路径不能经过符号链接")
    return path


def load_snapshot(data_dir: Path, day: str, slot: str = "close") -> dict | None:
    return read_json(snapshot_path(data_dir, day, slot))


def save_snapshot(data_dir: Path, snapshot: dict, *, before_commit=None) -> Path:
    path = snapshot_path(data_dir, snapshot["trade_date"], snapshot.get("slot", "close"))
    atomic_json(path, snapshot, before_commit=before_commit)
    return path


def extract_index_waves_for_day(data_dir: Path, day: str) -> dict:
    """只读读取指定交易日双指数当日实时(causal)浪态。"""
    from app.services.index_wave_regime import BENCHMARKS, index_history

    try:
        hist = index_history(Path(data_dir), day, day)
    except Exception:  # noqa: BLE001 - 历史指数缺数时返回空，不阻断晚报
        return {}
    result = {}
    for code in BENCHMARKS:
        rows = hist.get(code) or []
        match = next((r for r in rows if r.get("date") == day), None)
        if match and match.get("causal"):
            result[code] = match["causal"]
    return result


def _empty_index_context() -> dict:
    return {
        "sh_above_ma5": None,
        "cyb_above_ma5": None,
        "sh_above_ma5_days_10d": None,
        "cyb_above_ma5_days_10d": None,
        "rebound_status": None,
        "sh_close_position": None,
        "cyb_close_position": None,
    }


def _index_series_metrics(rows_by_day: dict[str, dict], win_days: list[str]) -> dict:
    n = len(win_days)
    opens: list[float | None] = [None] * n
    highs: list[float | None] = [None] * n
    lows: list[float | None] = [None] * n
    closes: list[float | None] = [None] * n
    ma5: list[float | None] = [None] * n
    ma20: list[float | None] = [None] * n
    change_pct: list[float | None] = [None] * n
    close_pos: list[float | None] = [None] * n
    for i, d in enumerate(win_days):
        r = rows_by_day.get(d)
        if r is None:
            continue
        o, h, lo, c = r.get("open"), r.get("high"), r.get("low"), r.get("close")
        if all(finite(v, positive=True) for v in (o, h, lo, c)) and h >= lo:
            opens[i], highs[i], lows[i], closes[i] = float(o), float(h), float(lo), float(c)
            if h > lo:
                close_pos[i] = (closes[i] - lows[i]) / (highs[i] - lows[i])
        if i >= 4 and all(closes[k] is not None for k in range(i - 4, i + 1)):
            ma5[i] = sum(closes[k] for k in range(i - 4, i + 1)) / 5.0
        if i >= 19 and all(closes[k] is not None for k in range(i - 19, i + 1)):
            ma20[i] = sum(closes[k] for k in range(i - 19, i + 1)) / 20.0
        if i >= 1 and closes[i] is not None and closes[i - 1] is not None:
            change_pct[i] = closes[i] / closes[i - 1] - 1.0
    return {
        "open": opens, "high": highs, "low": lows, "close": closes,
        "ma5": ma5, "ma20": ma20, "change_pct": change_pct, "close_position": close_pos,
    }


def _is_deep_v(series: dict, idx: int) -> bool:
    if idx < 1:
        return False
    c_t, c_prev = series["close"][idx], series["close"][idx - 1]
    lo_t = series["low"][idx]
    ma20_t, ma20_prev = series["ma20"][idx], series["ma20"][idx - 1]
    cp_t, chg_t = series["close_position"][idx], series["change_pct"][idx]
    if None in (c_t, c_prev, lo_t, cp_t, chg_t):
        return False
    in_downtrend = (
        (ma20_t is not None and c_t < ma20_t - 1e-12)
        or (ma20_prev is not None and c_prev < ma20_prev - 1e-12)
    )
    if not in_downtrend:
        return False
    intraday_dip = lo_t / c_prev - 1.0
    return (
        intraday_dip <= -0.025 + 1e-12
        and cp_t >= 0.70 - 1e-12
        and chg_t >= 0.005 - 1e-12
    )


def compute_index_context(
    data_dir: Path,
    calendar: list[str],
    day: str,
    total_amounts: dict[str, float],
) -> dict:
    """只读读取 kline_index_daily(>=29日正式OHLC)，因果现算双指数MA5/MA20与深V次日确认状态。"""
    result = _empty_index_context()
    sessions = [str(d)[:10] for d in (calendar or []) if str(d)[:10] <= day]
    if not sessions or sessions[-1] != day:
        return result
    win_days = sessions[-35:]
    start_d, end_d = date.fromisoformat(win_days[0]), date.fromisoformat(day)
    files = SectorReviewReader(Path(data_dir)).files("kline_index_daily", start_d, end_d)
    if not files:
        return result
    df = (
        guarded_collect(
            scan_daily_parquet(files, hive_partitioning=True)
            .filter(
                pl.col("date").is_between(start_d, end_d)
                & pl.col("symbol").is_in(list(_INDEX_CONTEXT_CODES))
                & pl.col("quote_ts").is_null()
            )
            .select("symbol", "date", "open", "high", "low", "close")
        )
        .unique(["symbol", "date"], keep="last")
        .sort(["symbol", "date"])
    )
    if df.is_empty():
        return result

    by_code: dict[str, dict[str, dict]] = {code: {} for code in _INDEX_CONTEXT_CODES}
    for r in df.to_dicts():
        by_code[r["symbol"]][str(r["date"])[:10]] = r
    series = {code: _index_series_metrics(by_code[code], win_days) for code in _INDEX_CONTEXT_CODES}

    last = len(win_days) - 1
    sh = series["000001.SH"]
    cyb = series["399006.SZ"]
    if sh["close"][last] is not None and sh["ma5"][last] is not None:
        result["sh_above_ma5"] = bool(sh["close"][last] >= sh["ma5"][last] - 1e-12)
    if cyb["close"][last] is not None and cyb["ma5"][last] is not None:
        result["cyb_above_ma5"] = bool(cyb["close"][last] >= cyb["ma5"][last] - 1e-12)
    result["sh_close_position"] = sh["close_position"][last]
    result["cyb_close_position"] = cyb["close_position"][last]

    if len(win_days) >= 10:
        tail_idx = range(len(win_days) - 10, len(win_days))
        if all(sh["close"][k] is not None and sh["ma5"][k] is not None for k in tail_idx):
            result["sh_above_ma5_days_10d"] = sum(
                1 for k in tail_idx if sh["close"][k] >= sh["ma5"][k] - 1e-12
            )
        if all(cyb["close"][k] is not None and cyb["ma5"][k] is not None for k in tail_idx):
            result["cyb_above_ma5_days_10d"] = sum(
                1 for k in tail_idx if cyb["close"][k] >= cyb["ma5"][k] - 1e-12
            )

    d_triggers = [code for code in _INDEX_CONTEXT_CODES if _is_deep_v(series[code], last)]
    if d_triggers:
        result["rebound_status"] = "rebound_pending"
        return result

    prev = last - 1
    prev_triggers = [code for code in _INDEX_CONTEXT_CODES if prev >= 1 and _is_deep_v(series[code], prev)]
    if not prev_triggers:
        return result

    prev_day = win_days[prev]
    amt_d = (total_amounts or {}).get(day)
    amt_prev = (total_amounts or {}).get(prev_day)
    if not (finite(amt_d, positive=True) and finite(amt_prev, positive=True)):
        return result

    for code in prev_triggers:
        s = series[code]
        if s["close"][last] is None or s["open"][prev] is None or s["close"][prev] is None:
            return result
    vol_ok = float(amt_d) >= 0.90 * float(amt_prev) - 1e-12
    mid_ok = all(
        series[code]["close"][last] >= (series[code]["open"][prev] + series[code]["close"][prev]) / 2.0 - 1e-12
        for code in prev_triggers
    )
    result["rebound_status"] = "confirmed" if (vol_ok and mid_ok) else "falsified"
    return result


def build_close_snapshot(
    trade_date: str,
    *,
    market: dict | None = None,
    branches: list[dict] | None = None,
    style_spread: dict | None = None,
    index_waves: dict | None = None,
    space_metrics: dict | None = None,
    index_context: dict | None = None,
    abnormal_ecology: dict | None = None,
    active_non_st: int | None = None,
) -> dict:
    """构造收盘槽纯事实 MarketEyeSnapshot（严禁包含 pre_ok / position_cap / open_tracks）。"""
    market = market or {}
    sentiment_obj = market.get("sentiment") or {}
    classification = sentiment_obj.get("classification") or market.get("classification") or {}
    evidence = classification.get("evidence") or {}
    coverage = sentiment_obj.get("coverage") or {}
    prem = evidence.get("previous_limit_up_premium") or {}
    resolved_active = active_non_st
    if resolved_active is None:
        raw_active = market.get("active_non_st")
        if raw_active is None:
            raw_active = market.get("change_valid_count")
        if raw_active is None:
            raw_active = coverage.get("valid_change_count")
        if finite(raw_active, positive=True):
            resolved_active = int(raw_active)
    return {
        "version": VERSION,
        "trade_date": trade_date,
        "slot": "close",
        "generated_at": cn_now().isoformat(),
        "index_waves": index_waves or market.get("index_waves") or {},
        "index_context": index_context if index_context is not None else _empty_index_context(),
        "breadth": {
            "state": market.get("state") or "unavailable",
            "up_pct": market.get("up_pct"),
            "above_ma20_pct": market.get("above_ma20_pct"),
            "total_amount": market.get("total_amount"),
            "active_non_st": resolved_active,
        },
        "sentiment": {
            "phase": market.get("phase") or classification.get("phase") or "unknown",
            "sentiment_state": classification.get("sentiment_state"),
            "limit_up": evidence.get("limit_up", market.get("limit_up")) if evidence.get("limit_up", market.get("limit_up")) is not None else (space_metrics or {}).get("limit_up_count"),
            "limit_up_median_20d": evidence.get("limit_up_median_20d", market.get("limit_up_median_20d")),
            "limit_down": evidence.get("limit_down", market.get("limit_down")),
            "broken_rate": evidence.get("broken_rate", market.get("broken_rate")),
            "ge2_count": evidence.get("ge2_count", market.get("ge2_count")) if evidence.get("ge2_count", market.get("ge2_count")) is not None else (space_metrics or {}).get("ge2_count"),
            "max_consecutive": market.get("max_consecutive") if market.get("max_consecutive") is not None else (space_metrics or {}).get("max_consecutive"),
            "prev_lu_premium": prem.get("value"),
            "prev_lu_valid": prem.get("valid", market.get("previous_limit_up_valid")),
            "prev_lu_red_rate": evidence.get("prev_lu_red_rate", market.get("prev_lu_red_rate")),
            "prev_lu_big_loss_rate": evidence.get("prev_lu_big_loss_rate", market.get("prev_lu_big_loss_rate")),
            "nuclear_button_count": evidence.get("nuclear_button_count", market.get("nuclear_button_count")),
            "nuclear_ge3_ratio": evidence.get("nuclear_ge3_ratio", market.get("nuclear_ge3_ratio")),
            "low_board_seal_rate": evidence.get("low_board_seal_rate", market.get("low_board_seal_rate")),
            "low_board_touched_count": evidence.get("low_board_touched_count", market.get("low_board_touched_count")),
            "loss_effect_trend": evidence.get("loss_effect_trend", market.get("loss_effect_trend") or "unknown"),
        },
        "style_spread": style_spread or {"as_of": trade_date, "pools": {}, "leading_style": None},
        "abnormal_ecology": abnormal_ecology,
        "mainline_branches": [
            {k: b.get(k) for k in ("id", "name", "rank", "score", "is_persistent", "dims", "pct", "mid_health", "rotation_degraded")}
            for b in (branches or [])
        ],
        "space_regulation": space_metrics or {},
    }


def _non_st_universe(metadata: list[dict]) -> tuple[set[str], dict[str, str], pl.DataFrame]:
    non_st: set[str] = set()
    names: dict[str, str] = {}
    board_rows: list[dict] = []
    for row in metadata:
        sym = row.get("symbol")
        if not isinstance(sym, str) or not sym:
            continue
        names[sym] = str(row.get("name") or sym)
        is_st = row.get("is_st") is True or is_risk_warning_name(row.get("name"))
        in_a = (
            row.get("type") in (None, "stock")
            and row.get("exchange") in (None, "SH", "SZ")
            and row.get("board") in (None, "main", "chinext")
            and row.get("security_type") in (None, "a_share")
            and row.get("is_current") is not False
        )
        if in_a and not is_st:
            non_st.add(sym)
            board_rows.append({
                "symbol": sym,
                "board": row.get("board") or ("chinext" if sym.startswith(("300", "301", "302")) else "main"),
            })
    meta_df = pl.DataFrame(board_rows, schema={"symbol": pl.String, "board": pl.String}) if board_rows else pl.DataFrame(
        schema={"symbol": pl.String, "board": pl.String}
    )
    return non_st, names, meta_df


def _load_close_enriched_panel(data_dir: Path, window_days: list[str]) -> tuple[pl.DataFrame, pl.DataFrame]:
    if not window_days:
        return pl.DataFrame(), pl.DataFrame(schema={"symbol": pl.String, "date": pl.String})
    start_d, end_d = date.fromisoformat(window_days[0]), date.fromisoformat(window_days[-1])
    reader = SectorReviewReader(data_dir)
    files = reader.files("kline_daily_enriched", start_d, end_d)
    if not files:
        return pl.DataFrame(), pl.DataFrame(schema={"symbol": pl.String, "date": pl.String})
    lf = scan_enriched_parquet(files, hive_partitioning=True).filter(
        pl.col("date").is_between(start_d, end_d) & pl.col("quote_ts").is_null()
    )
    df = guarded_collect(
        lf.select("symbol", "date", "close", "high", "amount", "consecutive_limit_ups")
    ).unique(["symbol", "date"], keep="last").filter(
        pl.col("close").is_finite() & (pl.col("close") > 0)
    ).sort(["symbol", "date"])
    halts = pl.DataFrame(schema={"symbol": pl.String, "date": pl.String})
    raw_files = reader.files("kline_daily", start_d, end_d)
    if raw_files:
        raw_halt_expr = ((pl.col("open") == 0) & (pl.col("high") == 0)) | ((pl.col("volume") == 0) & (pl.col("amount") == 0))
        halts = guarded_collect(
            scan_daily_parquet(raw_files, hive_partitioning=True)
            .filter(pl.col("date").is_between(start_d, end_d) & pl.col("quote_ts").is_null() & raw_halt_expr)
            .select("symbol", pl.col("date").cast(pl.String))
        ).unique(["symbol", "date"])
    return df, halts


def _compute_close_space_metrics(day_str: str, df: pl.DataFrame, name_map: dict[str, str], market: dict) -> dict:
    day_d = date.fromisoformat(day_str)
    today_df = df.filter(pl.col("date") == day_d) if not df.is_empty() else pl.DataFrame()
    if today_df.is_empty() or "consecutive_limit_ups" not in today_df.columns:
        return {
            "as_of": day_str,
            "max_consecutive": market.get("max_consecutive"),
            "limit_up_count": market.get("limit_up"),
            "ge2_count": market.get("ge2_count"),
            "high_boards": [],
        }
    consec = pl.col("consecutive_limit_ups").fill_null(0)
    high_df = today_df.filter(consec >= 2).sort(["consecutive_limit_ups", "symbol"], descending=[True, False]).head(10)
    return {
        "as_of": day_str,
        "max_consecutive": int(today_df["consecutive_limit_ups"].max() or 0),
        "limit_up_count": int(today_df.filter(consec >= 1).height),
        "first_board_count": int(today_df.filter(consec == 1).height),
        "ge2_count": int(today_df.filter(consec >= 2).height),
        "ge3_count": int(today_df.filter(consec >= 3).height),
        "high_boards": [
            {
                "symbol": r["symbol"],
                "name": name_map.get(r["symbol"], r["symbol"]),
                "boards": int(r["consecutive_limit_ups"]),
                "amount": r.get("amount"),
            }
            for r in high_df.to_dicts()
        ],
    }


def _compute_close_mainline_branches(
    data_dir: Path,
    day_str: str,
    cal: list[str],
    df: pl.DataFrame,
    halts: pl.DataFrame,
    memberships: list[dict],
    meta_df: pl.DataFrame,
) -> list[dict]:
    from app.services.evening_report_branch import (
        benchmark_daily_returns,
        branch_scores,
        compute_branch_mid_health,
        concept_members,
        load_dragon_tiger_net_buys,
        member_facts,
    )

    if not memberships or not cal or df.is_empty():
        return []
    mem_df = pl.DataFrame(
        memberships,
        schema=dict.fromkeys(["symbol", "sector_id", "sector_name", "source"], pl.String),
    )
    members = concept_members(mem_df)
    if members.is_empty():
        return []
    branch_days = cal[-27:]
    hist_days = cal[-37:]
    member_syms = members.select("symbol").unique()
    dates = pl.DataFrame({"date": hist_days}).with_row_index("session")
    sub = (
        df.with_columns(pl.col("date").cast(pl.String))
        .filter(pl.col("date").is_in(hist_days))
        .join(member_syms, on="symbol", how="semi")
        .with_columns((pl.col("consecutive_limit_ups") > 0).alias("signal_limit_up"))
    )
    grid = member_syms.join(dates, how="cross").join(sub, on=["symbol", "date"], how="left")
    if not halts.is_empty():
        grid = grid.join(halts.with_columns(pl.lit(True).alias("halted")), on=["symbol", "date"], how="left")
    else:
        grid = grid.with_columns(pl.lit(False).alias("halted"))
    grid = grid.with_columns(pl.col("halted").fill_null(False)).sort("symbol", "session")
    valid = ~pl.col("halted") & pl.col("close").is_finite() & (pl.col("close") > 0)
    grid = grid.with_columns(
        pl.when(valid).then("close").alias("close"),
        pl.when(valid & pl.col("high").is_finite() & (pl.col("high") > 0)).then("high").alias("high"),
        pl.when(valid & pl.col("amount").is_finite() & (pl.col("amount") > 0)).then("amount").alias("amount"),
        pl.when(pl.col("halted")).then(False).when(valid).then("signal_limit_up").alias("signal_limit_up"),
        pl.when(valid).then("consecutive_limit_ups").alias("consecutive_limit_ups"),
        (~pl.col("halted") & ~valid).alias("_missing_close"),
    ).with_columns(
        pl.col("_missing_close").cum_sum().over("symbol").alias("_block")
    ).with_columns(
        pl.col("close").forward_fill().over("symbol", "_block").alias("_last_close")
    ).with_columns(
        ((pl.col("close") / pl.col("_last_close").shift(1).over("symbol")) - 1.0).round(12).alias("change_pct"),
        ((pl.col("close") / pl.col("close").shift(10).over("symbol")) - 1.0).round(12).alias("return_10d"),
    )
    history = grid.filter(pl.col("date").is_in(branch_days)).select(
        "symbol", "date", "halted", "close", "high", "amount", "signal_limit_up", "consecutive_limit_ups", "change_pct", "return_10d"
    )
    facts = member_facts(history, members, meta_df, branch_days)
    bench_days = cal[-11:]
    # 基准指数多读 D-11 收盘价，确保 benchmark_daily_returns 覆盖 D-10，对齐 D-1 的近 10 日逆势窗口
    b_start = date.fromisoformat(cal[-12] if len(cal) >= 12 else cal[0])
    b_end = date.fromisoformat(day_str)
    bench_paths = SectorReviewReader(data_dir).files("kline_index_daily", b_start, b_end)
    benchmarks = (
        guarded_collect(
            scan_daily_parquet(bench_paths)
            .filter(pl.col("date").is_between(b_start, b_end) & pl.col("symbol").is_in(list(BENCHMARKS.values())) & pl.col("quote_ts").is_null())
            .select("symbol", "date", "close", (pl.col("close").is_finite() & (pl.col("close") > 0)).alias("formal"))
        ).unique(["symbol", "date"], keep="last")
        if bench_paths else pl.DataFrame()
    )
    bench_rets = benchmark_daily_returns(benchmarks, cal)
    lhb_map = load_dragon_tiger_net_buys(data_dir, bench_days)
    ranked = branch_scores(facts, day_str, cal, benchmark_returns=bench_rets, members=members, lhb_net_buy_symbols=lhb_map)
    prev_ids: set[str] = set()
    if len(branch_days) >= 2:
        prev_ranked = branch_scores(facts, branch_days[-2], cal, benchmark_returns=bench_rets, members=members, lhb_net_buy_symbols=lhb_map)
        prev_ids = {r["id"] for r in prev_ranked[:5]}
    top = ranked[:5]
    top_ids = [r["id"] for r in top]
    prev_day = branch_days[-2] if len(branch_days) >= 2 else ""
    prev_dragon_by_sector: dict[str, set[str]] = {sid: set() for sid in top_ids}
    if prev_day and top_ids:
        prev_rows = {
            r["symbol"]: r
            for r in history.filter((pl.col("date") == prev_day) & ~pl.col("halted").fill_null(False)).to_dicts()
        }
        sec_syms: dict[str, list[str]] = {}
        for sec, sym in members.filter(pl.col("sector_id").is_in(top_ids)).select("sector_id", "symbol").unique().iter_rows():
            sec_syms.setdefault(sec, []).append(sym)
        for sec in top_ids:
            syms = sec_syms.get(sec, [])
            high_board = [
                (int(r["consecutive_limit_ups"]), float(r["amount"]) if finite(r.get("amount")) else 0.0, s)
                for s in syms
                if (r := prev_rows.get(s)) is not None
                and finite(r.get("consecutive_limit_ups"))
                and r["consecutive_limit_ups"] >= 3
            ]
            if high_board:
                high_board.sort(key=lambda item: (-item[0], -item[1], item[2]))
                prev_dragon_by_sector[sec].add(high_board[0][2])
            else:
                r10_cands = [
                    (float(r["return_10d"]), float(r["amount"]) if finite(r.get("amount")) else 0.0, s)
                    for s in syms
                    if (r := prev_rows.get(s)) is not None and finite(r.get("return_10d"))
                ]
                if r10_cands:
                    r10_cands.sort(key=lambda item: (-item[0], -item[1], item[2]))
                    prev_dragon_by_sector[sec].add(r10_cands[0][2])
    mid_health_map = compute_branch_mid_health(history, members, top_ids, prev_dragon_by_sector, day_str, prev_day)
    for r in top:
        r["is_persistent"] = r["c_top10"] >= 2 or r["id"] in prev_ids
        health = mid_health_map.get(r["id"]) or {
            "mid_sample_count": 0, "mid_big_loss_rate": None, "mid_avg_change": None, "rotation_degraded": False,
        }
        r["mid_health"] = health
        r["rotation_degraded"] = bool(health["rotation_degraded"])
    return top


def load_total_amounts_for_days(
    data_dir: Path,
    target_days: list[str],
    *,
    market: dict | None = None,
    day: str | None = None,
    enriched_df: pl.DataFrame | None = None,
) -> dict[str, float]:
    """按交易日读取两市总成交额（优先 regime_history，缺失回退 market / 正式日线聚合）。"""
    from app.services import regime_builder

    wanted = [str(d)[:10] for d in target_days if d]
    if not wanted:
        return {}
    totals: dict[str, float] = {}
    try:
        hist = regime_builder.load_regime_history(Path(data_dir))
        if not hist.is_empty() and {"date", "total_amount"} <= set(hist.columns):
            sub = hist.with_columns(pl.col("date").cast(pl.String).alias("_d")).filter(pl.col("_d").is_in(wanted))
            for r in sub.select("_d", "total_amount").to_dicts():
                if finite(r.get("total_amount"), positive=True):
                    totals[r["_d"]] = float(r["total_amount"])
    except Exception:  # noqa: BLE001
        pass
    if day and isinstance(market, dict) and day not in totals and finite(market.get("total_amount"), positive=True):
        totals[day] = float(market["total_amount"])
    missing = [d for d in wanted if d not in totals]
    if missing and enriched_df is not None and not enriched_df.is_empty() and {"date", "amount"} <= set(enriched_df.columns):
        agg = (
            enriched_df.with_columns(pl.col("date").cast(pl.String).alias("_d"))
            .filter(pl.col("_d").is_in(missing) & pl.col("amount").is_finite() & (pl.col("amount") > 0))
            .group_by("_d")
            .agg(pl.col("amount").sum().alias("_amt"))
        )
        for r in agg.to_dicts():
            if finite(r.get("_amt"), positive=True):
                totals[r["_d"]] = float(r["_amt"])
    missing = [d for d in wanted if d not in totals]
    if missing:
        start_d, end_d = date.fromisoformat(min(missing)), date.fromisoformat(max(missing))
        raw_files = SectorReviewReader(Path(data_dir)).files("kline_daily", start_d, end_d)
        if raw_files:
            raw_agg = guarded_collect(
                scan_daily_parquet(raw_files, hive_partitioning=True)
                .filter(
                    pl.col("date").is_between(start_d, end_d)
                    & pl.col("quote_ts").is_null()
                    & pl.col("amount").is_finite()
                    & (pl.col("amount") > 0)
                )
                .group_by(pl.col("date").cast(pl.String).alias("_d"))
                .agg(pl.col("amount").sum().alias("_amt"))
            )
            for r in raw_agg.to_dicts():
                if r["_d"] in missing and finite(r.get("_amt"), positive=True):
                    totals[r["_d"]] = float(r["_amt"])
    return totals


def build_close_snapshot_for_ready(
    data_dir: Path,
    day: date,
    *,
    market: dict,
    metadata: list[dict],
    classifications: list[dict],
    sessions: list[str],
    index_waves: dict | None = None,
) -> dict:
    """盘后步骤 8 落盘收盘槽 MarketEyeSnapshot，补齐风格、指数上下文、异动生态、主线与空间调节字段。"""
    from app.services import regime_builder, regulatory_stance
    from app.services.market_sentiment import compute_style_spread

    day_str = day.isoformat()
    cal = sorted({str(d)[:10] for d in sessions if str(d)[:10] <= day_str})
    if not cal or cal[-1] != day_str:
        cal = sorted({*cal, day_str})
    non_st, names, meta_df = _non_st_universe(metadata)
    df, halts = _load_close_enriched_panel(data_dir, cal[-38:])
    non_st_df = df.filter(pl.col("symbol").is_in(sorted(non_st))) if (not df.is_empty() and non_st) else df

    if not non_st_df.is_empty() and len(cal) >= 6:
        style_df = (
            non_st_df.with_columns(pl.col("date").cast(pl.String).alias("_d"))
            .filter(pl.col("_d").is_in(cal[-7:]))
            .drop("_d")
            .sort(["symbol", "date"])
            .with_columns(((pl.col("close") / pl.col("close").shift(1).over("symbol")) - 1.0).alias("change_pct"))
        )
        style_spread = compute_style_spread(style_df, [date.fromisoformat(d) for d in cal[-6:]], target_day=day)
    else:
        style_spread = compute_style_spread(pl.DataFrame(), [date.fromisoformat(d) for d in cal[-6:]], target_day=day)

    enriched_market = dict(market or {})
    if enriched_market.get("limit_up_median_20d") is None:
        try:
            hist = regime_builder.load_regime_history(Path(data_dir))
            if not hist.is_empty() and "limit_up_median_20d" in hist.columns:
                hit = hist.with_columns(pl.col("date").cast(pl.String).alias("_d")).filter(pl.col("_d") == day_str)
                if not hit.is_empty():
                    val = hit["limit_up_median_20d"][0]
                    if finite(val):
                        enriched_market["limit_up_median_20d"] = float(val)
        except Exception:  # noqa: BLE001
            pass

    target_amt_days = cal[-2:] if len(cal) >= 2 else cal[-1:]
    total_amounts = load_total_amounts_for_days(data_dir, target_amt_days, market=enriched_market, day=day_str, enriched_df=df)
    index_context = compute_index_context(data_dir, cal, day_str, total_amounts)

    abnormal_ecology = None
    try:
        stance = regulatory_stance.get_regulatory_stance_for_dir(
            Path(data_dir), day, window=25, live_as_of_frame=None
        )
        if isinstance(stance, dict):
            abnormal_ecology = stance.get("abnormal_ecology")
    except Exception as exc:  # noqa: BLE001
        logger.debug("盘眼异动生态计算跳过(%s): %s", day_str, exc)

    space_metrics = _compute_close_space_metrics(day_str, non_st_df, names, enriched_market)
    active_non_st: int | None = None
    if not non_st_df.is_empty():
        today_non_st = non_st_df.filter(pl.col("date") == day)
        if not halts.is_empty() and not today_non_st.is_empty():
            today_halts = halts.filter(pl.col("date") == day_str).select("symbol")
            if not today_halts.is_empty():
                today_non_st = today_non_st.join(today_halts, on="symbol", how="anti")
        if today_non_st.height > 0:
            active_non_st = int(today_non_st.height)
    concept_obs = next((o for o in classifications if o.get("kind") == "concept"), None)
    memberships = (concept_obs or {}).get("memberships") or []
    branches = _compute_close_mainline_branches(data_dir, day_str, cal, df, halts, memberships, meta_df)
    waves = index_waves if index_waves is not None else extract_index_waves_for_day(data_dir, day_str)
    return build_close_snapshot(
        day_str,
        market=enriched_market,
        branches=branches,
        style_spread=style_spread,
        index_waves=waves,
        space_metrics=space_metrics,
        index_context=index_context,
        abnormal_ecology=abnormal_ecology,
        active_non_st=active_non_st,
    )
