"""市场总览数据装配(与 HTTP Request 解耦)。

本模块由 `app.api.overview._build_overview` 抽离而来,目的是让「大盘复盘」
等无 Request 的调用方(定时任务、复盘服务)也能复用同一套聚合逻辑。

行为与原 `_build_overview` 完全一致,仅把对 `request.app.state.{repo,
quote_service,depth_service}` 的依赖改为显式参数。

公共入口:
    build_market_overview(repo, quote_service, depth_service, as_of)
"""
from __future__ import annotations

import json
import math
import os
import re
import threading
from datetime import date
from types import MappingProxyType
from typing import Any

import polars as pl

from app.services.ext_data import ExtConfig, ExtConfigStore
from app.services.index_const import CORE_INDEX_NAMES, CORE_INDEX_SYMBOLS
from app.services.screener import ScreenerService

# ================================================================
# 常量(核心指数清单单一权威: app.services.index_const)
# ================================================================

_DIMENSION_SEP = re.compile(r"[、,，;；|/\s]+")


# ================================================================
# 通用工具
# ================================================================

def _finite(v: Any) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _board(symbol: str) -> str:
    if symbol.endswith(".BJ"):
        return "北交所"
    if symbol.startswith(("300", "301", "302")):
        return "创业板"
    if symbol.startswith(("688", "689")):
        return "科创板"
    if symbol.endswith(".SH"):
        return "沪主板"
    if symbol.endswith(".SZ"):
        return "深主板"
    return "其他"


def _score(value: float, low: float, high: float) -> int:
    if high <= low:
        return 50
    if not math.isfinite(value):
        # 非有限输入不可映射: 取中性 50, 不得让 round(inf)/round(nan) 抛异常打断看板计算
        # (与 app/services/regime_builder.py 的同名实现保持一致)
        return 50
    return max(0, min(100, round((value - low) / (high - low) * 100)))


# ================================================================
# 指数行情(实时 quote_service 优先,回退 kline_index_daily SQL)
# ================================================================

def _quote_status(quote_service) -> dict:
    qs = quote_service
    if not qs:
        return {"enabled": False, "running": False, "quote_age_ms": None, "is_trading_hours": False}
    return qs.status()


def _index_quotes(repo, quote_service, as_of: date | None = None) -> list[dict]:
    rows: list[dict] = []
    if quote_service and as_of is None:
        df = quote_service.get_index_quotes(list(CORE_INDEX_SYMBOLS))
        if not df.is_empty():
            rows = df.to_dicts()

    if not rows and repo:
        from app.services.index_quotes_fallback import read_fallback_index_quotes

        rows = read_fallback_index_quotes(
            repo, symbols=list(CORE_INDEX_SYMBOLS), as_of=as_of
        )

    by_symbol = {r.get("symbol"): r for r in rows}
    out = []
    for symbol in CORE_INDEX_SYMBOLS:
        r = by_symbol.get(symbol, {"symbol": symbol})
        out.append({
            "symbol": symbol,
            "name": r.get("name") or CORE_INDEX_NAMES[symbol],
            "last_price": _finite(r.get("last_price") if r.get("last_price") is not None else r.get("close")),
            "change_pct": _finite(r.get("change_pct")),
            "change_amount": _finite(r.get("change_amount")),
        })
    return out


def _enriched_date_range(data_dir) -> dict[str, str | None]:
    """O(1) 目录名扫描 kline_daily_enriched/date=* 提取最早/最晚日期（零 parquet 读取）。"""
    enriched_dir = data_dir / "kline_daily_enriched"
    earliest: str | None = None
    latest: str | None = None
    try:
        with os.scandir(enriched_dir) as entries:
            for entry in entries:
                name = entry.name
                if not (entry.is_dir() and name.startswith("date=")):
                    continue
                ds = name[5:]
                if len(ds) != 10:
                    continue
                try:
                    date.fromisoformat(ds)
                except ValueError:
                    continue
                if earliest is None or ds < earliest:
                    earliest = ds
                if latest is None or ds > latest:
                    latest = ds
    except OSError:
        return {"earliest_date": None, "latest_date": None}
    return {"earliest_date": earliest, "latest_date": latest}


# ================================================================
# 扩展数据(行业 / 概念)维度聚合
# ================================================================

def _dimension_field(config: ExtConfig, kind: str) -> str | None:
    candidates = ["概念", "concept", "theme"] if kind == "concept" else ["行业", "industry", "sector"]
    for candidate in candidates:
        needle = candidate.lower()
        for field in config.fields:
            haystack = f"{field.name} {field.label}".lower()
            if needle in haystack:
                return field.name
    return None


def _ext_files(data_dir, config: ExtConfig) -> list[str]:
    base = data_dir / "ext_data" / config.id
    if config.mode == "timeseries":
        root = base / "timeseries"
        return [str(p) for p in sorted(root.rglob("*.parquet")) if p.is_file()]
    return [str(p) for p in sorted(base.glob("*.parquet")) if p.is_file()]


# (文件集+mtime+size 签名, 维度字段) → 解析结果缓存 — 总览每次重建都重读 ext parquet,
# 与 api/screener._load_ext_value_maps 同模式; 新导入/覆盖文件因 mtime/size 变化自动失效
_EXT_ROWS_CACHE: dict[tuple, tuple[MappingProxyType, ...]] = {}
_EXT_PARSED_CACHE: dict[tuple, tuple[tuple[tuple[str, ...], tuple[str, ...]], ...]] = {}
_EXT_ROWS_CACHE_LOCK = threading.Lock()
_EXT_ROWS_CACHE_MAX = 64


def _ext_cache_sig(files: list[str], config: ExtConfig, dimension_field: str) -> tuple | None:
    try:
        file_sig = tuple((f, st.st_mtime_ns, st.st_size) for f in files for st in (os.stat(f),))
        return (
            file_sig,
            config.mode,
            json.dumps(config.symbol_map, sort_keys=True, default=str),
            json.dumps(config.code_map, sort_keys=True, default=str),
            dimension_field,
        )
    except OSError:
        return None


def _read_ext_rows(data_dir, config: ExtConfig, dimension_field: str) -> tuple[MappingProxyType, ...]:
    files = _ext_files(data_dir, config)
    if not files:
        return ()
    sig = _ext_cache_sig(files, config, dimension_field)
    if sig is not None:
        with _EXT_ROWS_CACHE_LOCK:
            cached = _EXT_ROWS_CACHE.get(sig)
        if cached is not None:
            return cached
    try:
        df = pl.read_parquet(files, hive_partitioning=True)
    except TypeError:
        try:
            df = pl.read_parquet(files)
        except Exception:  # noqa: BLE001
            return ()
    except Exception:  # noqa: BLE001
        return ()
    if df.is_empty() or dimension_field not in df.columns:
        return ()

    if config.mode == "timeseries" and "date" in df.columns:
        latest = df.get_column("date").max()
        if latest is not None:
            df = df.filter(pl.col("date") == latest)

    symbol_cols = ["symbol", "code", "股票代码", "代码"]
    for mapping in (config.symbol_map, config.code_map):
        if isinstance(mapping, dict) and mapping.get("type") == "mapped" and mapping.get("col"):
            symbol_cols.append(str(mapping["col"]))
    cols = []
    for col in [dimension_field, *symbol_cols]:
        if col in df.columns and col not in cols:
            cols.append(col)
    rows = tuple(MappingProxyType(r) for r in df.select(cols).to_dicts())
    if sig is not None:
        with _EXT_ROWS_CACHE_LOCK:
            if len(_EXT_ROWS_CACHE) >= _EXT_ROWS_CACHE_MAX:
                _EXT_ROWS_CACHE.clear()
            _EXT_ROWS_CACHE[sig] = rows
    return rows


def _read_ext_dimension_entries(
    data_dir,
    config: ExtConfig,
    dimension_field: str,
    level: int | None = None,
) -> tuple[tuple[tuple[str, ...], tuple[str, ...]], ...]:
    """按 mtime/size 签名缓存预解析的 (symbol_keys, group_values) 映射，避免热路径重复正则拆分。"""
    files = _ext_files(data_dir, config)
    if not files:
        return ()
    base_sig = _ext_cache_sig(files, config, dimension_field)
    parsed_sig = (base_sig, level) if base_sig is not None else None
    if parsed_sig is not None:
        with _EXT_ROWS_CACHE_LOCK:
            cached = _EXT_PARSED_CACHE.get(parsed_sig)
        if cached is not None:
            return cached

    rows = _read_ext_rows(data_dir, config, dimension_field)
    if not rows:
        return ()
    parsed: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    for ext_row in rows:
        keys = tuple(_symbol_keys(ext_row, config))
        if not keys:
            continue
        raw_vals = _dimension_values(ext_row.get(dimension_field))
        if not raw_vals:
            continue
        if level is not None:
            vals = tuple(
                (parts[level - 1] if level <= len(parts) else parts[-1])
                if "-" in v
                else v
                for v in raw_vals
                for parts in (v.split("-"),)
            )
        else:
            vals = tuple(raw_vals)
        parsed.append((keys, vals))
    result = tuple(parsed)
    if parsed_sig is not None:
        with _EXT_ROWS_CACHE_LOCK:
            if len(_EXT_PARSED_CACHE) >= _EXT_ROWS_CACHE_MAX:
                _EXT_PARSED_CACHE.clear()
            _EXT_PARSED_CACHE[parsed_sig] = result
    return result


def _dimension_values(raw: Any) -> list[str]:
    if raw is None:
        return []
    values = [
        v.strip()
        for v in _DIMENSION_SEP.split(str(raw).strip())
        if v.strip() and v.strip().casefold() not in {"nan", "none", "null"}
    ]
    return values


def _symbol_keys(row: dict, config: ExtConfig) -> list[str]:
    fields = ["symbol", "code", "股票代码", "代码"]
    for mapping in (config.symbol_map, config.code_map):
        if isinstance(mapping, dict) and mapping.get("type") == "mapped" and mapping.get("col"):
            fields.append(str(mapping["col"]))

    keys: list[str] = []
    for field in fields:
        raw = row.get(field)
        if raw is None:
            continue
        text = str(raw).strip().upper()
        if not text:
            continue
        keys.append(text)
        if "." in text:
            keys.append(text.split(".", 1)[0])
    return keys


def _leader_sort_key(row: dict) -> float:
    """领涨股排序键: 缺涨跌幅的成分股排最后。

    0.00% 是有效涨跌幅, 不能与"无行情"合并成同一个哨兵值 —— 板块整体下跌时
    平盘股就是领涨股。
    """
    value = _finite(row.get("change_pct"))
    return value if value is not None else float("-inf")


def _dimension_rank(rows: list[dict], repo, kind: str, limit: int = 5, level: int | None = None) -> dict:
    if not rows:
        return {"leading": [], "lagging": []}

    quote_map: dict[str, dict] = {}
    for row in rows:
        symbol = str(row.get("symbol") or "").strip().upper()
        if not symbol:
            continue
        quote_map[symbol] = row
        quote_map[symbol.split(".", 1)[0]] = row

    store = ExtConfigStore(repo.store.data_dir)
    groups: dict[str, dict[str, dict]] = {}
    group_source: dict[str, str] = {}  # 组名 → 首个命中的扩展字段 "configId.field" (看板成分股弹窗用)
    for config in store.load_all():
        field = _dimension_field(config, kind)
        if not field:
            continue
        source_field = f"{config.id}.{field}"
        for sym_keys, group_values in _read_ext_dimension_entries(
            repo.store.data_dir, config, field, level=level
        ):
            quote = None
            for key in sym_keys:
                quote = quote_map.get(key)
                if quote:
                    break
            if not quote:
                continue
            symbol = str(quote.get("symbol") or "")
            for value in group_values:
                groups.setdefault(value, {})[symbol] = quote
                group_source.setdefault(value, source_field)

    items = []
    for name, by_symbol in groups.items():
        stocks = list(by_symbol.values())
        changes = [_finite(s.get("change_pct")) for s in stocks]
        changes = [v for v in changes if v is not None]
        if not changes:
            continue
        leader = max(stocks, key=_leader_sort_key)
        items.append({
            "name": name,
            "count": len(stocks),
            "avg_pct": sum(changes) / len(changes),
            "up_count": sum(1 for v in changes if v > 0),
            "down_count": sum(1 for v in changes if v < 0),
            "amount": sum(_finite(s.get("amount")) or 0 for s in stocks),
            "source_field": group_source.get(name),
            "leader": {
                "symbol": leader.get("symbol"),
                "name": leader.get("name"),
                "change_pct": _finite(leader.get("change_pct")),
            },
        })

    leading = sorted(items, key=lambda x: x["avg_pct"], reverse=True)[:limit]
    lagging = sorted(items, key=lambda x: x["avg_pct"])[:limit]
    return {"leading": leading, "lagging": lagging}


# ================================================================
# Top 行 / 涨跌幅分桶
# ================================================================

def _top_rows(rows: list[dict], key: str, descending: bool, limit: int = 8) -> list[dict]:
    filtered = [r for r in rows if _finite(r.get(key)) is not None]
    filtered.sort(key=lambda r: _finite(r.get(key)) or 0, reverse=descending)
    return [
        {
            "symbol": r.get("symbol"),
            "name": r.get("name"),
            "close": _finite(r.get("close")),
            "change_pct": _finite(r.get("change_pct")),
            "amount": _finite(r.get("amount")),
            "turnover_rate": _finite(r.get("turnover_rate")),
            "board": _board(str(r.get("symbol") or "")),
        }
        for r in filtered[:limit]
    ]


def _pct_band_rows(values: list[float]) -> list[dict]:
    bands = [
        ("<-5%", None, -0.05),
        ("-5~-3%", -0.05, -0.03),
        ("-3~-1%", -0.03, -0.01),
        ("-1~0%", -0.01, 0),
        ("0~1%", 0, 0.01),
        ("1~3%", 0.01, 0.03),
        ("3~5%", 0.03, 0.05),
        (">5%", 0.05, None),
    ]
    total = len(values) or 1
    out = []
    for label, low, high in bands:
        count = 0
        for v in values:
            if (
                (low is None and v < high)
                or (high is None and v >= low)
                or (low is not None and high is not None and low <= v < high)
            ):
                count += 1
        out.append({"label": label, "count": count, "pct": count / total * 100})
    return out


# ================================================================
# 主装配入口
# ================================================================

def build_market_overview(
    repo,
    quote_service=None,
    depth_service=None,
    as_of: date | None = None,
) -> dict:
    """装配市场总览(与原 overview._build_overview 行为一致)。

    Args:
        repo: KlineRepository(必填)。
        quote_service: QuoteService(可选;实时指数行情来源)。
        depth_service: DepthService(可选;五档封板修正)。
        as_of: 指定日期,None 则取最新有数据日。
    """
    svc = ScreenerService(repo)
    # 调用方未指定日期时视为"最新"请求: 指数行情走实时缓存 (quote_service),
    # 其余装配仍以解析出的真实日期为准。显式指定日期(历史复盘)时才回退数据库。
    explicit_as_of = as_of is not None
    as_of = as_of or svc.latest_date()
    date_range = _enriched_date_range(repo.store.data_dir)
    status = _quote_status(quote_service)
    indices = _index_quotes(repo, quote_service, None if not explicit_as_of else as_of)

    if not as_of:
        return {
            "as_of": None,
            "date_range": date_range,
            "quote_status": status,
            "indices": indices,
            "breadth": {"total": 0, "up": 0, "down": 0, "flat": 0, "up_pct": 0, "down_pct": 0},
            "amount": {"total": 0, "avg": 0},
            "boards": [],
            "limit": {"limit_up": 0, "broken": 0, "failed": 0, "limit_down": 0, "max_boards": 0, "tiers": []},
            "distribution": [],
            "trend": {"above_ma5": 0, "above_ma20": 0, "above_ma60": 0, "above_ma5_pct": 0, "above_ma20_pct": 0, "above_ma60_pct": 0, "new_high": 0, "new_low": 0},
            "activity": {"avg_turnover": 0, "high_turnover": 0, "high_vol_ratio": 0, "vol_ratio": 1},
            "radar": [],
            "emotion": {"score": None, "label": "暂无"},
            "top_gainers": [],
            "top_losers": [],
            "turnover_leaders": [],
            "active_leaders": [],
            "concept_rank": {"leading": [], "lagging": []},
            "industry_rank": {"leading": [], "lagging": []},
        }

    df = svc._load_enriched_for_date(as_of)
    if not df.is_empty():
        cols = [
            "symbol", "name", "close", "change_pct", "amount", "turnover_rate", "volume",
            "vol_ratio_5d", "consecutive_limit_ups", "signal_limit_up", "signal_broken_limit_up", "signal_limit_down",
            "ma5", "ma20", "ma60", "high_60d", "low_60d", "signal_n_day_high", "signal_n_day_low",
        ]
        df = df.select([c for c in cols if c in df.columns])

    from app.services import preferences, regime_builder
    from app.services.market_mainline import load_risk_warning_symbols
    from app.services.sentiment_observations import (
        filter_universe,
        load_observation,
        load_previous_radar,
        observe_current,
    )
    exclude_st = preferences.get_sentiment_exclude_st()
    excluded = load_risk_warning_symbols(repo.store.data_dir) if exclude_st else set()
    if not df.is_empty():
        df = filter_universe(df, excluded)
        rows = df.to_dicts()
    else:
        rows = []
    total = len(rows)

    # 五档 sealed 修正: 假涨停/假跌停不计入(需 Pro+ depth5.batch 能力)
    sealed_ready = False
    fake_up = 0
    fake_down = 0
    if depth_service:
        up_map = depth_service.get_sealed_map(as_of, is_down=False)
        down_map = depth_service.get_sealed_map(as_of, is_down=True)
        sealed_ready = bool(up_map or down_map) and depth_service.is_sealed_ready(as_of)
        if up_map:
            fake_up = sum(1 for v in up_map.values() if v.get("sealed") is False)
        if down_map:
            fake_down = sum(1 for v in down_map.values() if v.get("sealed") is False)

    # 单次遍历汇总 regime_builder._aggregate_daily 未覆盖的总览明细字段，消除 20+ 轮冗余循环
    pct_values: list[float] = []
    strong_up = strong_down = 0
    above_ma5 = above_ma20 = above_ma60 = 0
    new_high = new_low = 0
    turnover_sum = 0.0
    turnover_cnt = high_turnover = 0
    vol_ratio_sum = 0.0
    vol_ratio_cnt = high_vol_cnt = 0
    limit_up = broken = limit_down = 0
    boards_map: dict[str, dict] = {}
    tiers_map: dict[int, int] = {}
    tiers_stocks: dict[int, list] = {}

    for r in rows:
        pct = _finite(r.get("change_pct"))
        if pct is not None:
            pct_values.append(pct)
            if pct >= 0.03:
                strong_up += 1
            elif pct <= -0.03:
                strong_down += 1

        close = _finite(r.get("close"))
        if close is not None:
            m5 = _finite(r.get("ma5"))
            if m5 is not None and m5 > 0 and close > m5:
                above_ma5 += 1
            m20 = _finite(r.get("ma20"))
            if m20 is not None and m20 > 0 and close > m20:
                above_ma20 += 1
            m60 = _finite(r.get("ma60"))
            if m60 is not None and m60 > 0 and close > m60:
                above_ma60 += 1
            h60 = _finite(r.get("high_60d"))
            if bool(r.get("signal_n_day_high")) or (h60 is not None and close >= h60):
                new_high += 1
            l60 = _finite(r.get("low_60d"))
            if bool(r.get("signal_n_day_low")) or (l60 is not None and close <= l60):
                new_low += 1
        else:
            if bool(r.get("signal_n_day_high")):
                new_high += 1
            if bool(r.get("signal_n_day_low")):
                new_low += 1

        tr = _finite(r.get("turnover_rate"))
        if tr is not None:
            turnover_sum += tr
            turnover_cnt += 1
            if tr >= 5:
                high_turnover += 1

        vr = _finite(r.get("vol_ratio_5d"))
        if vr is not None:
            vol_ratio_sum += vr
            vol_ratio_cnt += 1
            if vr >= 1.5:
                high_vol_cnt += 1

        sym = str(r.get("symbol") or "")
        amt = _finite(r.get("amount")) or 0.0
        b = _board(sym)
        b_item = boards_map.get(b)
        if b_item is None:
            b_item = {"board": b, "count": 0, "up": 0, "down": 0, "amount": 0.0}
            boards_map[b] = b_item
        b_item["count"] += 1
        if pct is not None:
            if pct > 0:
                b_item["up"] += 1
            elif pct < 0:
                b_item["down"] += 1
        b_item["amount"] += amt

        n = int(_finite(r.get("consecutive_limit_ups")) or 0)
        if n > 0:
            tiers_map[n] = tiers_map.get(n, 0) + 1
            if sym:
                tiers_stocks.setdefault(n, []).append({
                    "symbol": sym,
                    "name": r.get("name") or "",
                    "amount": amt,
                })

        if sealed_ready:
            if bool(r.get("signal_limit_up")) or n > 0:
                limit_up += 1
            if bool(r.get("signal_broken_limit_up")):
                broken += 1
            if bool(r.get("signal_limit_down")):
                limit_down += 1

    if sealed_ready:
        limit_up = max(0, limit_up - fake_up)
        limit_down = max(0, limit_down - fake_down)
    seal_rate = limit_up / (limit_up + broken) * 100 if (limit_up + broken) > 0 else 0

    avg_turnover = turnover_sum / turnover_cnt if turnover_cnt else 0
    avg_vol_ratio = vol_ratio_sum / vol_ratio_cnt if vol_ratio_cnt else 1
    high_vol_pct = high_vol_cnt / vol_ratio_cnt * 100 if vol_ratio_cnt else None

    boards = sorted(boards_map.values(), key=lambda x: x["amount"], reverse=True)
    for b in boards:
        count = b["count"] or 1
        b["up_pct"] = b["up"] / count * 100

    tiers = [
        {
            "boards": k,
            "count": v,
            "stocks": sorted(tiers_stocks.get(k, []), key=lambda x: x["amount"], reverse=True)[:5],
        }
        for k, v in sorted(tiers_map.items(), key=lambda item: -item[0])
    ]

    concept_rank = _dimension_rank(rows, repo, "concept")
    industry_rank = _dimension_rank(rows, repo, "industry", level=2)

    current: dict | None = None
    hist = regime_builder.load_regime_history(repo.store.data_dir)
    if not hist.is_empty() and "method_version" in hist.columns and "exclude_st" in hist.columns:
        persisted = hist.filter(
            (pl.col("date") == as_of)
            & (pl.col("method_version") == regime_builder.VERSION)
            & (pl.col("exclude_st") == exclude_st)
        )
        if not persisted.is_empty():
            current = persisted.to_dicts()[0]
    if current is None:
        # Shared daily statistics deliberately use the dated daily index, never live quotes.
        daily = regime_builder._aggregate_daily(
            df.with_columns(pl.lit(as_of).alias("date")) if not df.is_empty() else df,
            regime_builder._load_index_pct(repo, as_of, as_of),
        )
        daily = regime_builder._attach_daily_context(daily, repo, exclude_st)
        current = daily.to_dicts()[0] if not daily.is_empty() else {"date": as_of}
        current["is_complete_day"] = False
    sentiment = load_observation(repo.store.data_dir, str(as_of)) if current.get("is_complete_day") is not False else None
    if sentiment is None:
        sentiment = observe_current(repo.store.data_dir, current)
    previous_radar = None
    if not explicit_as_of and sentiment["coverage"]["is_complete_day"] is False:
        previous_radar = load_previous_radar(repo.store.data_dir, str(as_of))
    radar = [{"key": key, "label": label, "value": current.get(f"{key}_score")}
             for key, label in [("profit", "涨跌强弱"), ("speculation", "短线投机"), ("resilience", "下跌广度"), ("trend", "趋势广度")]]
    emotion_score = current.get("score")
    emotion_label = regime_builder.STATE_LABELS.get(current.get("state"), "不可计算")
    avg_pct, median_pct = current.get("avg_pct"), current.get("median_pct")
    total_amount = current.get("total_amount")
    total = current.get("total_count", total)
    up, down = current.get("up_count", 0), current.get("down_count", 0)
    flat = (current.get("change_valid_count") or 0) - up - down
    broken, max_boards = current.get("broken_limit"), current.get("max_consecutive")
    avg_amount = total_amount / total if total_amount is not None and total else None
    up_pct, down_pct = current.get("up_pct"), current.get("down_pct")
    if not sealed_ready:
        seal_rate = current.get("seal_rate")
        seal_rate = seal_rate * 100 if seal_rate is not None else None
        limit_up, limit_down = current.get("limit_up", limit_up), current.get("limit_down", limit_down)

    return _json_safe({
        "as_of": str(as_of),
        "date_range": date_range,
        "quote_status": status,
        "indices": indices,
        "breadth": {
            "total": total,
            "up": up,
            "down": down,
            "flat": flat,
            "up_pct": up_pct,
            "down_pct": down_pct,
            "avg_pct": avg_pct,
            "median_pct": median_pct,
            "strong_up": strong_up,
            "strong_down": strong_down,
        },
        "amount": {"total": total_amount, "avg": avg_amount},
        "boards": boards,
        "limit": {"limit_up": limit_up, "broken": broken, "failed": 0, "limit_down": limit_down, "max_boards": max_boards, "seal_rate": seal_rate, "tiers": tiers, "sealed_ready": sealed_ready, "fake_up": fake_up, "fake_down": fake_down},
        "distribution": _pct_band_rows(pct_values),
        "trend": {
            "above_ma5": above_ma5,
            "above_ma20": above_ma20,
            "above_ma60": above_ma60,
            "above_ma5_pct": above_ma5 / total * 100 if total else 0,
            "above_ma20_pct": current["above_ma20_pct"] * 100 if current.get("above_ma20_pct") is not None else None,
            "above_ma60_pct": current["above_ma60_pct"] * 100 if current.get("above_ma60_pct") is not None else None,
            "new_high": new_high,
            "new_low": new_low,
        },
        "activity": {
            "avg_turnover": avg_turnover,
            "high_turnover": high_turnover,
            "high_vol_ratio": high_vol_pct,
            "vol_ratio": avg_vol_ratio,
        },
        "radar": radar,
        "sentiment": sentiment,
        "previous_sentiment_radar": previous_radar,
        "emotion": {"score": emotion_score, "label": emotion_label, "method": "项目参考评分"},
        "top_gainers": _top_rows(rows, "change_pct", True),
        "top_losers": _top_rows(rows, "change_pct", False),
        "turnover_leaders": _top_rows(rows, "amount", True),
        "active_leaders": _top_rows(rows, "turnover_rate", True),
        "concept_rank": concept_rank,
        "industry_rank": industry_rank,
    })
