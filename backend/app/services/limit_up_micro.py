"""涨停微观特征表 limit_up_micro：盘后仅对当日触板股提取首封时间、炸板次数与封板驻留。"""
from __future__ import annotations

import logging
from bisect import bisect_left
from datetime import date, time, timedelta
from pathlib import Path

import polars as pl

from app.parquet import scan_enriched_parquet
from app.polars_guard import guarded_collect
from app.price_limits import (
    NO_PRICE_LIMIT_SENTINEL,
    no_limit_window_days,
    no_limit_window_margin_days,
    parse_listing_date,
    polars_is_risk_warning_name,
    polars_limit_price,
    polars_price_limit_pct,
)
from app.services.evening_report_rules import finite
from app.services.fs_utils import atomic_write_parquet

logger = logging.getLogger(__name__)
VERSION = "limit-up-micro-v1"
MICRO_DIR = "limit_up_micro"
MIN_BARS = 216  # 240 * 0.90


def micro_path(data_dir: Path, day: str) -> Path:
    iso = date.fromisoformat(day).isoformat()
    root = Path(data_dir).resolve() / MICRO_DIR
    path = root / f"date={iso}.parquet"
    if path.resolve() != path:
        raise ValueError("涨停微观文件路径不能经过符号链接")
    return path


def extract_symbol_micro(
    minute_df: pl.DataFrame | None,
    symbol: str,
    day: str,
    limit_up_price: float | None,
    *,
    seal_order_amount: float | None = None,
) -> dict:
    """从单股当日 1m K 线提取首封/终封分钟、炸板打开次数与封板驻留分钟数。"""
    empty = {
        "symbol": symbol,
        "trade_date": day,
        "first_seal_time": None,
        "last_seal_time": None,
        "open_board_count": None,
        "seal_minutes": 0,
        "seal_order_amount": float(seal_order_amount) if finite(seal_order_amount) else None,
        "bars": 0,
        "coverage": 0.0,
    }
    required = {"datetime", "open", "high", "low", "close"}
    if minute_df is None or minute_df.is_empty() or not required <= set(minute_df.columns):
        return empty
    if not finite(limit_up_price, positive=True):
        return empty
    dt = pl.col("datetime")
    if minute_df.schema["datetime"].time_zone:
        dt = dt.dt.convert_time_zone("Asia/Shanghai").dt.replace_time_zone(None)
    frame = minute_df.with_columns(dt.alias("datetime"))
    clock = pl.col("datetime").dt.time()
    session = clock.is_between(time(9, 30), time(11, 30)) | clock.is_between(time(13, 0), time(15, 0))
    frame = frame.filter(
        (pl.col("datetime").dt.date().cast(pl.String) == day)
        & session
        & pl.all_horizontal(pl.col(c).is_finite() & (pl.col(c) > 0) for c in ("open", "high", "low", "close"))
    ).unique("datetime").sort("datetime")
    bars = len(frame)
    empty["bars"] = bars
    empty["coverage"] = min(bars / 240.0, 1.0)
    if bars < MIN_BARS:
        return empty

    tol = float(limit_up_price) - 1e-6
    first_seal: str | None = None
    last_seal_start: str | None = None
    open_count = 0
    seal_minutes = 0
    prev_sealed = False
    for row in frame.select("datetime", "low", "close").iter_rows():
        ts, low, close = row
        hhmm = ts.strftime("%H:%M")
        sealed = close >= tol
        if sealed:
            seal_minutes += 1
            if first_seal is None:
                first_seal = hhmm
            if not prev_sealed:
                last_seal_start = hhmm
            elif low < tol:
                open_count += 1
        elif prev_sealed:
            open_count += 1
        prev_sealed = sealed
    return {
        **empty,
        "first_seal_time": first_seal,
        "last_seal_time": last_seal_start,
        "open_board_count": open_count,
        "seal_minutes": seal_minutes,
    }


def load_limit_up_micro(data_dir: Path | None, days: list[str]) -> dict[tuple[str, str], dict]:
    """只读读取本地已落盘的涨停微观分区，绝不联网触发补采。"""
    if data_dir is None or not days:
        return {}
    result: dict[tuple[str, str], dict] = {}
    for day in sorted(set(days)):
        path = micro_path(Path(data_dir), day)
        if not path.is_file():
            continue
        try:
            df = pl.read_parquet(path)
        except (OSError, pl.exceptions.PolarsError):
            logger.warning("读取涨停微观分区失败: %s", path, exc_info=True)
            continue
        for row in df.to_dicts():
            sym = row.get("symbol")
            if isinstance(sym, str) and row.get("first_seal_time"):
                result[(sym, day)] = row
    return result


def _load_instruments_frame(repo_or_dir) -> pl.DataFrame | None:
    if hasattr(repo_or_dir, "get_instruments") and callable(repo_or_dir.get_instruments):
        try:
            inst = repo_or_dir.get_instruments()
            if inst is not None and not inst.is_empty():
                return inst
        except Exception:  # noqa: BLE001
            pass
    data_dir = Path(repo_or_dir.store.data_dir) if hasattr(repo_or_dir, "store") else Path(repo_or_dir)
    inst_dir = data_dir / "instruments"
    files = sorted(inst_dir.glob("*.parquet")) if inst_dir.is_dir() else []
    if not files:
        return None
    try:
        return pl.read_parquet(files)
    except (OSError, pl.exceptions.PolarsError):
        return None


def _to_date_expr(col_name: str, schema: pl.Schema) -> pl.Expr:
    dtype = schema.get(col_name)
    if dtype == pl.Date:
        return pl.col(col_name)
    if dtype == pl.Datetime:
        return pl.col(col_name).dt.date()
    return pl.col(col_name).cast(pl.String).str.slice(0, 10).str.to_date("%Y-%m-%d", strict=False)


def _prepare_instruments(instruments: pl.DataFrame | None, calendar: list[str] | None) -> pl.DataFrame | None:
    if instruments is None or instruments.is_empty() or "symbol" not in instruments.columns:
        return None
    inst = instruments.sort("as_of") if "as_of" in instruments.columns else instruments
    inst = inst.unique(subset=["symbol"], keep="last")
    st_expr = pl.col("is_st").fill_null(False) if "is_st" in inst.columns else pl.lit(False)
    if "name" in inst.columns:
        st_expr = st_expr | polars_is_risk_warning_name(pl.col("name"))
    cols = [pl.col("symbol"), st_expr.cast(pl.Boolean).alias("_is_st")]
    if "limit_up" in inst.columns:
        cols.append(pl.col("limit_up").cast(pl.Float64, strict=False))
    if "as_of" in inst.columns:
        cols.append(_to_date_expr("as_of", inst.schema).alias("_instrument_as_of"))
    out = inst.select(cols)
    if "listing_date" in inst.columns:
        cal = sorted({str(d)[:10] for d in calendar}) if calendar else None
        windows = []
        for sym, raw in zip(inst["symbol"].to_list(), inst["listing_date"].to_list(), strict=True):
            listing = parse_listing_date(raw)
            days = no_limit_window_days(sym, listing)
            if days > 0 and listing is not None:
                listing_iso = listing.isoformat()
                if cal and listing_iso >= cal[0]:
                    idx = bisect_left(cal, listing_iso)
                    until = (
                        date.fromisoformat(cal[idx + days - 1])
                        if idx + days - 1 < len(cal)
                        else listing + timedelta(days=no_limit_window_margin_days(sym))
                    )
                else:
                    until = listing + timedelta(days=no_limit_window_margin_days(sym))
                windows.append({"symbol": sym, "_no_limit_from": listing, "_no_limit_until": until})
        if windows:
            win_df = pl.DataFrame(windows, schema={"symbol": pl.String, "_no_limit_from": pl.Date, "_no_limit_until": pl.Date})
            out = out.join(win_df, on="symbol", how="left")
    return out


def attach_limit_up_signals(
    frame: pl.DataFrame,
    *,
    instruments: pl.DataFrame | None = None,
    calendar: list[str] | None = None,
    include_limit_up_price: bool = False,
) -> pl.DataFrame:
    """用原始价 + 除权对齐前收盘 + 板块/ST/无涨跌幅规则精确补算涨停与炸板信号。"""
    if frame.is_empty():
        exprs = []
        if "signal_limit_up" not in frame.columns:
            exprs.append(pl.lit(None, dtype=pl.Boolean).alias("signal_limit_up"))
        if "signal_broken_limit_up" not in frame.columns:
            exprs.append(pl.lit(None, dtype=pl.Boolean).alias("signal_broken_limit_up"))
        if include_limit_up_price and "limit_up_price" not in frame.columns:
            exprs.append(pl.lit(None, dtype=pl.Float64).alias("limit_up_price"))
        return frame.with_columns(exprs) if exprs else frame

    orig_cols = set(frame.columns)
    df = frame.with_columns(_to_date_expr("date", frame.schema).alias("_trade_date")).sort(["symbol", "_trade_date"])
    inst = _prepare_instruments(instruments, calendar)
    if inst is not None and not inst.is_empty():
        df = df.join(inst, on="symbol", how="left", suffix="_inst")

    if "close" in df.columns:
        adj_today = pl.when((pl.col("close") > 0) & (pl.col("raw_close") > 0)).then(pl.col("close") / pl.col("raw_close")).otherwise(None)
        adj_prev = adj_today.shift(1).over("symbol")
        adj_changed = (adj_today - adj_prev).abs() > 1e-6
        prev_raw = (
            pl.when(adj_today.is_null() | adj_prev.is_null()).then(None)
            .when(adj_changed).then(pl.col("close").shift(1).over("symbol") / adj_today)
            .otherwise(pl.col("raw_close").shift(1).over("symbol"))
        )
    else:
        prev_raw = pl.col("raw_close").shift(1).over("symbol")

    is_st = pl.col("_is_st").fill_null(False) if "_is_st" in df.columns else pl.lit(False)
    df = df.with_columns(
        prev_raw.alias("_prev_raw_close"),
        polars_price_limit_pct(pl.col("symbol"), pl.col("_trade_date"), is_st).alias("_limit_pct"),
    )
    theo_up = polars_limit_price(
        pl.when(pl.col("_prev_raw_close") > 0).then(pl.col("_prev_raw_close")),
        pl.col("_limit_pct"),
        up=True,
    )
    df = df.with_columns(theo_up.alias("_theoretical_limit_up"))

    if "limit_up" in df.columns:
        auth = (pl.col("_instrument_as_of") == pl.col("_trade_date")) if "_instrument_as_of" in df.columns else pl.lit(False)
        up = pl.when(auth).then(pl.col("limit_up")).otherwise(None)
        eff_up = pl.when((up > 0) & (up < NO_PRICE_LIMIT_SENTINEL)).then(up).otherwise(pl.col("_theoretical_limit_up"))
        no_limit = (up >= NO_PRICE_LIMIT_SENTINEL).fill_null(False)
    else:
        eff_up = pl.col("_theoretical_limit_up")
        no_limit = pl.lit(False)
    if "_no_limit_until" in df.columns:
        no_limit = no_limit | (
            (pl.col("_trade_date") >= pl.col("_no_limit_from")) & (pl.col("_trade_date") <= pl.col("_no_limit_until"))
        ).fill_null(False)

    df = df.with_columns(eff_up.alias("_effective_limit_up"), no_limit.fill_null(False).alias("_no_price_limit"))

    if "signal_limit_up" not in orig_cols:
        has_consec = "consecutive_limit_ups" in orig_cols
        consec_up = (pl.col("consecutive_limit_ups") > 0) if has_consec else pl.lit(None, dtype=pl.Boolean)
        raw_lu = (
            pl.when(pl.col("_no_price_limit")).then(False)
            .when((pl.col("_effective_limit_up") > 0) & (pl.col("raw_close") > 0))
            .then(pl.col("raw_close") >= (pl.col("_effective_limit_up") - 0.005))
            .otherwise(None)
        )
        lu_expr = (
            pl.when(pl.col("_no_price_limit")).then(consec_up.fill_null(False) if has_consec else pl.lit(False))
            .when(raw_lu.is_not_null()).then(raw_lu | (consec_up.fill_null(False) if has_consec else pl.lit(False)))
            .otherwise(consec_up)
            .cast(pl.Boolean)
            .alias("signal_limit_up")
        )
        df = df.with_columns(lu_expr)

    broken_expr = (
        pl.when(pl.col("_no_price_limit")).then(False)
        .when((pl.col("_effective_limit_up") > 0) & (pl.col("raw_high") > 0) & pl.col("signal_limit_up").is_not_null())
        .then((~pl.col("signal_limit_up")) & (pl.col("raw_high") >= (pl.col("_effective_limit_up") - 0.005)))
        .otherwise(None)
        .cast(pl.Boolean)
        .alias("signal_broken_limit_up")
    )
    out_exprs = [broken_expr]
    if include_limit_up_price:
        out_exprs.append(
            pl.when(~pl.col("_no_price_limit") & (pl.col("_effective_limit_up") > 0))
            .then(pl.col("_effective_limit_up"))
            .otherwise(None)
            .cast(pl.Float64)
            .alias("limit_up_price")
        )
    df = df.with_columns(out_exprs)
    drop_cols = [
        c for c in df.columns
        if (c.startswith("_") or c.endswith("_inst") or (c in {"limit_up", "is_st", "name", "as_of", "listing_date"} and c not in orig_cols))
    ]
    return df.drop(drop_cols)


def identify_touched_limit_up(repo, day: date, *, calendar: list[str] | None = None) -> pl.DataFrame:
    """识别当日触板/涨停股（封板或炸板），优先复用 repo 缓存并回退 15 列存储窄表 + 原始价规则。"""
    from app.services.trading_day import calendar_status

    data_dir = Path(repo.store.data_dir)
    day_str = day.isoformat()
    cal = calendar
    if cal is None:
        try:
            cal = [d for d in calendar_status(data_dir).get("days", []) if d <= day_str]
        except Exception:  # noqa: BLE001
            cal = None

    get_range = getattr(repo, "get_enriched_range", None)
    if callable(get_range):
        try:
            cols = [
                "symbol", "date", "close", "raw_close", "raw_high", "change_pct",
                "consecutive_limit_ups", "signal_limit_up", "signal_broken_limit_up", "quote_ts",
            ]
            cached = get_range(day, day, columns=cols)
            if cached is not None and not cached.is_empty():
                if "quote_ts" in cached.columns:
                    cached = cached.filter(pl.col("quote_ts").is_null())
                if (
                    not cached.is_empty()
                    and {"signal_limit_up", "signal_broken_limit_up"} <= set(cached.columns)
                    and cached["signal_broken_limit_up"].null_count() < cached.height
                ):
                    cond = (
                        (pl.col("consecutive_limit_ups").fill_null(0) > 0)
                        if "consecutive_limit_ups" in cached.columns else pl.lit(False)
                    )
                    cond = cond | pl.col("signal_limit_up").fill_null(False) | pl.col("signal_broken_limit_up").fill_null(False)
                    touched = cached.filter(cond)
                    if touched.is_empty():
                        return touched
                    syms = touched["symbol"].unique().to_list()
                    span_fn = getattr(repo, "get_enriched_history_span", None)
                    span = span_fn() if callable(span_fn) else None
                    hist_start = max(day - timedelta(days=45), span[0]) if span else (day - timedelta(days=45))
                    hist = get_range(
                        hist_start, day, symbols=syms,
                        columns=["symbol", "date", "close", "raw_close", "raw_high", "consecutive_limit_ups", "signal_limit_up", "quote_ts"],
                    )
                    if hist is not None and not hist.is_empty():
                        if "quote_ts" in hist.columns:
                            hist = hist.filter(pl.col("quote_ts").is_null())
                        instruments = _load_instruments_frame(repo)
                        enriched_syms = attach_limit_up_signals(hist, instruments=instruments, calendar=cal, include_limit_up_price=True)
                        enriched_day = enriched_syms.filter(pl.col("date").cast(pl.Date) == day)
                        if not enriched_day.is_empty():
                            return touched.join(enriched_day.select("symbol", "limit_up_price").unique("symbol"), on="symbol", how="left")
                    return touched
        except Exception:  # noqa: BLE001
            pass

    enriched_root = data_dir / "kline_daily_enriched"
    day_files = sorted((enriched_root / f"date={day_str}").glob("*.parquet"))
    if not day_files:
        return pl.DataFrame()
    part_dirs = sorted(
        (p for p in enriched_root.glob("date=*") if p.is_dir() and p.name[5:] <= day_str),
        key=lambda p: p.name,
    )[-30:]
    parts = [f for p in part_dirs for f in sorted(p.glob("*.parquet"))]
    if not parts:
        return pl.DataFrame()
    available_cols = set(scan_enriched_parquet(day_files, hive_partitioning=True).collect_schema().names())
    need_cols = [c for c in ("symbol", "date", "close", "raw_close", "raw_high", "consecutive_limit_ups", "quote_ts") if c in available_cols]
    lf = scan_enriched_parquet(parts, hive_partitioning=True).select(need_cols)
    if "quote_ts" in need_cols:
        lf = lf.filter(pl.col("quote_ts").is_null())
    df = guarded_collect(lf.filter(pl.col("date").cast(pl.Date) <= day))
    if df.is_empty():
        return pl.DataFrame()
    df = df.with_columns(pl.col("date").cast(pl.Date)).unique(["symbol", "date"], keep="last").sort(["symbol", "date"])
    if "quote_ts" in df.columns:
        df = df.drop("quote_ts")
    today_rows = df.filter(pl.col("date") == day)
    if today_rows.is_empty():
        return pl.DataFrame()
    prev_rows = df.filter(pl.col("date") < day).group_by("symbol", maintain_order=True).tail(1)
    recent = pl.concat([prev_rows, today_rows], how="diagonal_relaxed").sort(["symbol", "date"])
    instruments = _load_instruments_frame(repo)
    computed = attach_limit_up_signals(recent, instruments=instruments, calendar=cal, include_limit_up_price=True)
    today_computed = computed.filter(pl.col("date") == day)
    cond = (
        (pl.col("consecutive_limit_ups").fill_null(0) > 0)
        if "consecutive_limit_ups" in today_computed.columns else pl.lit(False)
    )
    cond = cond | pl.col("signal_limit_up").fill_null(False) | pl.col("signal_broken_limit_up").fill_null(False)
    return today_computed.filter(cond)


def collect_daily_limit_up_micro(
    repo,
    capset,
    day: date,
    *,
    depth_service=None,
    cancel_check=None,
) -> dict:
    """盘后仅对当日触板股(40~150只)经 minute 能力路由拉取1m并落盘，失败软降级。"""
    from app.price_limits import limit_price, price_limit_pct
    from app.services import kline_sync
    from app.tickflow.capabilities import Cap

    check = cancel_check or (lambda: None)
    check()
    day_str = day.isoformat()
    data_dir = Path(repo.store.data_dir)
    enriched_files = sorted((data_dir / "kline_daily_enriched" / f"date={day_str}").glob("*.parquet"))
    if not enriched_files:
        return {"status": "skipped", "reason": "当日正式指标分区缺失", "count": 0}
    head_check = scan_enriched_parquet(enriched_files, hive_partitioning=True)
    schema_cols = set(head_check.collect_schema().names())
    if "quote_ts" in schema_cols:
        head_check = head_check.filter(pl.col("quote_ts").is_null())
    if guarded_collect(head_check.select("symbol").head(1)).is_empty():
        return {"status": "skipped", "reason": "当日指标为空", "count": 0}

    touched = identify_touched_limit_up(repo, day)
    if touched.is_empty():
        return {"status": "ok", "count": 0}

    symbols = sorted(set(touched["symbol"].to_list()))
    # 为每只触板股确定当日涨停价（前复权基准，与 repo.get_minute_by_dates 一致）
    limit_prices: dict[str, float] = {}
    select_cols = [c for c in ("symbol", "close", "raw_close", "raw_high", "signal_limit_up", "limit_up_price", "change_pct") if c in touched.columns]
    for row in touched.select(select_cols).to_dicts():
        sym = row["symbol"]
        close = row.get("close")
        raw_close = row.get("raw_close")
        if not finite(close, positive=True):
            continue
        raw_lp = row.get("limit_up_price")
        if finite(raw_lp, positive=True) and finite(raw_close, positive=True):
            limit_prices[sym] = float(raw_lp) * (float(close) / float(raw_close))
        elif row.get("signal_limit_up"):
            limit_prices[sym] = float(close)
        elif finite(row.get("raw_high"), positive=True) and finite(raw_close, positive=True):
            limit_prices[sym] = float(row["raw_high"]) * (float(close) / float(raw_close))
        else:
            pct = price_limit_pct(sym, day)
            prev_est = float(close) / (1.0 + float(row.get("change_pct") or 0.0)) if finite(row.get("change_pct")) else None
            lp = limit_price(prev_est, pct, up=True) if prev_est else None
            if lp:
                limit_prices[sym] = lp

    minutes = repo.get_minute_by_dates(symbols, [day])
    have = set(minutes["symbol"].unique().to_list()) if not minutes.is_empty() and "symbol" in minutes.columns else set()
    missing = [s for s in symbols if s not in have]
    if missing and capset is not None and capset.has(Cap.KLINE_MINUTE_BATCH):
        check()
        try:
            kline_sync.sync_and_persist_minute(missing, repo, capset, days=2)
            minutes = repo.get_minute_by_dates(symbols, [day])
        except Exception as exc:  # noqa: BLE001 - 可选微观补采失败不阻断盘后主管道
            logger.warning("涨停微观分钟补采失败(%s): %s", day_str, exc)

    frames = (
        minutes.partition_by("symbol", as_dict=True)
        if not minutes.is_empty() and "symbol" in minutes.columns
        else {}
    )
    rows = []
    for sym in symbols:
        check()
        seal_amt = None
        if depth_service is not None:
            try:
                snap = depth_service.get_snapshot(sym)
                if snap and snap.get("bid_prices") and snap.get("bid_volumes"):
                    seal_amt = float(snap["bid_prices"][0]) * float(snap["bid_volumes"][0]) * 100.0
            except Exception:  # noqa: BLE001
                seal_amt = None
        rows.append(extract_symbol_micro(frames.get((sym,)), sym, day_str, limit_prices.get(sym), seal_order_amount=seal_amt))
    out_df = pl.DataFrame(rows)
    out_path = micro_path(data_dir, day_str)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_parquet(out_df, out_path)
    return {"status": "ok", "count": len(rows), "sealed_micro": sum(1 for r in rows if r["first_seal_time"])}
