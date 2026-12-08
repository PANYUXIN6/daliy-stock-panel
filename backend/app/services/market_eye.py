"""L1 统一盘眼事实快照 MarketEyeSnapshot：只保存客观事实，不输出仓位建议。"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import polars as pl

from app.indicators.abnormal_rules import BENCHMARKS
from app.market_time import cn_now
from app.parquet import scan_daily_parquet, scan_enriched_parquet
from app.polars_guard import guarded_collect
from app.price_limits import is_risk_warning_name
from app.services.evening_report_store import atomic_json, read_json
from app.tickflow.sector_review_reader import SectorReviewReader

VERSION = "market-eye-v1"
SLOTS = ("0925", "1430", "close")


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


def build_close_snapshot(
    trade_date: str,
    *,
    market: dict | None = None,
    branches: list[dict] | None = None,
    style_spread: dict | None = None,
    index_waves: dict | None = None,
    space_metrics: dict | None = None,
) -> dict:
    """构造收盘槽纯事实 MarketEyeSnapshot（严禁包含 pre_ok / position_cap / open_tracks）。"""
    market = market or {}
    sentiment_obj = market.get("sentiment") or {}
    classification = sentiment_obj.get("classification") or market.get("classification") or {}
    evidence = classification.get("evidence") or {}
    prem = evidence.get("previous_limit_up_premium") or {}
    return {
        "version": VERSION,
        "trade_date": trade_date,
        "slot": "close",
        "generated_at": cn_now().isoformat(),
        "index_waves": index_waves or market.get("index_waves") or {},
        "breadth": {
            "state": market.get("state") or "unavailable",
            "up_pct": market.get("up_pct"),
            "above_ma20_pct": market.get("above_ma20_pct"),
            "total_amount": market.get("total_amount"),
        },
        "sentiment": {
            "phase": market.get("phase") or classification.get("phase") or "unknown",
            "sentiment_state": classification.get("sentiment_state"),
            "limit_up": evidence.get("limit_up", market.get("limit_up")) if evidence.get("limit_up", market.get("limit_up")) is not None else (space_metrics or {}).get("limit_up_count"),
            "limit_down": evidence.get("limit_down", market.get("limit_down")),
            "broken_rate": evidence.get("broken_rate", market.get("broken_rate")),
            "ge2_count": evidence.get("ge2_count", market.get("ge2_count")) if evidence.get("ge2_count", market.get("ge2_count")) is not None else (space_metrics or {}).get("ge2_count"),
            "max_consecutive": market.get("max_consecutive") if market.get("max_consecutive") is not None else (space_metrics or {}).get("max_consecutive"),
            "prev_lu_premium": prem.get("value"),
            "prev_lu_valid": prem.get("valid", market.get("previous_limit_up_valid")),
            "prev_lu_red_rate": evidence.get("prev_lu_red_rate", market.get("prev_lu_red_rate")),
            "prev_lu_big_loss_rate": evidence.get("prev_lu_big_loss_rate", market.get("prev_lu_big_loss_rate")),
            "nuclear_button_count": evidence.get("nuclear_button_count", market.get("nuclear_button_count")),
            "loss_effect_trend": evidence.get("loss_effect_trend", market.get("loss_effect_trend") or "unknown"),
        },
        "style_spread": style_spread or {"as_of": trade_date, "pools": {}, "leading_style": None},
        "mainline_branches": [
            {k: b.get(k) for k in ("id", "name", "rank", "score", "is_persistent", "dims", "pct")}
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
        lf.select("symbol", "date", "close", "amount", "consecutive_limit_ups")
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
        "symbol", "date", "halted", "amount", "signal_limit_up", "consecutive_limit_ups", "change_pct", "return_10d"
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
    for r in top:
        r["is_persistent"] = r["c_top10"] >= 2 or r["id"] in prev_ids
    return top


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
    """盘后步骤 8 落盘收盘槽 MarketEyeSnapshot，补齐风格、主线与空间调节字段。"""
    from app.services.market_sentiment import compute_style_spread

    day_str = day.isoformat()
    cal = sorted({str(d)[:10] for d in sessions if str(d)[:10] <= day_str})
    if not cal or cal[-1] != day_str:
        cal = sorted({*cal, day_str})
    non_st, names, meta_df = _non_st_universe(metadata)
    df, halts = _load_close_enriched_panel(data_dir, cal[-38:], )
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

    space_metrics = _compute_close_space_metrics(day_str, non_st_df, names, market)
    concept_obs = next((o for o in classifications if o.get("kind") == "concept"), None)
    memberships = (concept_obs or {}).get("memberships") or []
    branches = _compute_close_mainline_branches(data_dir, day_str, cal, df, halts, memberships, meta_df)
    waves = index_waves if index_waves is not None else extract_index_waves_for_day(data_dir, day_str)
    return build_close_snapshot(
        day_str,
        market=market,
        branches=branches,
        style_spread=style_spread,
        index_waves=waves,
        space_metrics=space_metrics,
    )
