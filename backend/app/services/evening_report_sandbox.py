"""与正式归档物理隔离的晚报历史回放。"""

from contextlib import suppress
from datetime import date
from statistics import median

import polars as pl

from app.market_time import cn_today
from app.parquet import scan_enriched_parquet
from app.polars_guard import guarded_collect
from app.price_limits import is_risk_warning_name, parse_listing_date
from app.services import regime_builder
from app.services.daily_coverage import DailyCoverage, DailyCoverageError
from app.services.evening_report_backtest import compact_sample
from app.services.evening_report_engine import build_report
from app.services.evening_report_inputs import _scope, load_inputs
from app.services.evening_report_replay_coverage import (
    history_price_gaps,
    valid_prices,
)
from app.services.evening_report_rules import SELECTION_POLICY_VERSION, finite
from app.services.evening_report_store import EveningReportStore, atomic_json, read_json
from app.services.evening_report_wave import WINDOW
from app.services.ext_data import clone_ext_config
from app.services.ext_presets import backfill_timeseries_from_readiness, get_preset
from app.services.limit_up_micro import attach_limit_up_signals
from app.services.market_sentiment import cohort_performance
from app.services.postmarket import read_suspensions
from app.services.sentiment_observations import load_observation
from app.services.trading_day import calendar_status
from app.tickflow.sector_review_reader import SectorReviewReader

NOTICE = "采用当前概念快照回看，历史证券资格缺失时沿用当前维表。"
_HIGH_LOW_SWITCH_FIELDS = (
    "nuclear_ge3_ratio",
    "low_board_seal_rate",
    "low_board_touched_count",
)
_HIGH_LOW_DAILY_COLS = (
    "symbol",
    "date",
    "high",
    "close",
    "volume",
    "amount",
    "raw_close",
    "raw_high",
    "raw_low",
    "consecutive_limit_ups",
    "consecutive_limit_downs",
    "quote_ts",
)


def sandbox_path(root, day):
    path = (
        root.resolve()
        / "evening_report"
        / "backtest_sandbox"
        / SELECTION_POLICY_VERSION
        / (date.fromisoformat(day).isoformat() + ".json.gz")
    )
    if path.resolve() != path:
        raise ValueError("回放文件路径不能经过符号链接")
    return path


def _memberships_from_frame(frame: pl.DataFrame, field: str, kind: str) -> list[dict]:
    return [
        {"symbol": symbol, "sector_id": label, "sector_name": label, "source": kind}
        for symbol, labels in frame.select("symbol", field).iter_rows()
        for label in (labels or "").split(";")
        if label
    ]


def _classifications(reader):
    result = []
    for kind, preset, field in [
        ("concept", "ext_gn_ths", "所属概念"),
        ("industry", "ext_hy_ths", "所属同花顺行业"),
    ]:
        frame = reader.classification(get_preset(preset), field, cn_today())
        if frame.is_empty():
            if kind == "concept":
                raise DailyCoverageError("缺少当前概念快照，无法回放")
            continue
        result.append({"kind": kind, "source": kind, "memberships": _memberships_from_frame(frame, field, kind)})
    return result


def _industry_for_day(reader, target_day: date, readiness: dict | None) -> dict | None:
    preset = get_preset("ext_hy_ths")
    if preset is not None:
        ts_frame, _ = reader.classification_with_date(
            clone_ext_config(preset, mode="timeseries"), "所属同花顺行业", target_day,
        )
        if not ts_frame.is_empty():
            return {"kind": "industry", "source": "industry", "memberships": _memberships_from_frame(ts_frame, "所属同花顺行业", "industry")}
    if isinstance(readiness, dict) and readiness.get("complete") is True:
        for item in readiness.get("classifications") or ():
            if isinstance(item, dict) and item.get("kind") == "industry" and isinstance(item.get("memberships"), list):
                return item
    if preset is not None:
        snap_frame = reader.classification(preset, "所属同花顺行业", cn_today())
        if not snap_frame.is_empty():
            return {"kind": "industry", "source": "industry", "memberships": _memberships_from_frame(snap_frame, "所属同花顺行业", "industry")}
    return None


def _classifications_for_day(
    reader,
    target_day: date,
    *,
    readiness: dict | None = None,
) -> tuple[list[dict], str, str | None]:
    """按严格三层优先级解析目标交易日点时概念：
    ① 当日精确 timeseries 分区或 complete==True readiness -> point_in_time
    ② 早于当日的历史 timeseries 分区 -> point_in_time_lagged
    ③ 无历史分区回退顶层快照 -> current_fallback
    """
    concept_preset = get_preset("ext_gn_ths")
    ts_frame = pl.DataFrame()
    ts_date: date | None = None
    if concept_preset is not None:
        ts_frame, ts_date = reader.classification_with_date(
            clone_ext_config(concept_preset, mode="timeseries"), "所属概念", target_day,
        )
    if not ts_frame.is_empty() and ts_date == target_day:
        result = [{"kind": "concept", "source": "concept", "memberships": _memberships_from_frame(ts_frame, "所属概念", "concept")}]
        ind = _industry_for_day(reader, target_day, readiness)
        if ind is not None:
            result.append(ind)
        return result, "point_in_time", target_day.isoformat()

    ready = readiness
    if ready is None:
        ready = EveningReportStore(reader.data_dir).readiness(target_day.isoformat())
    if isinstance(ready, dict) and ready.get("complete") is True:
        ready_cls = [
            item for item in (ready.get("classifications") or ())
            if isinstance(item, dict) and isinstance(item.get("memberships"), list)
        ]
        concept_item = next((c for c in ready_cls if c.get("kind") == "concept"), None)
        if concept_item is not None:
            result = [concept_item]
            ind_item = next((c for c in ready_cls if c.get("kind") == "industry"), None) or _industry_for_day(reader, target_day, ready)
            if ind_item is not None:
                result.append(ind_item)
            return result, "point_in_time", target_day.isoformat()

    if not ts_frame.is_empty() and ts_date is not None and ts_date < target_day:
        result = [{"kind": "concept", "source": "concept", "memberships": _memberships_from_frame(ts_frame, "所属概念", "concept")}]
        ind = _industry_for_day(reader, target_day, ready)
        if ind is not None:
            result.append(ind)
        return result, "point_in_time_lagged", ts_date.isoformat()

    return _classifications(reader), "current_fallback", None


def _day_coverage(root, reader, target, metadata, original):
    raw = reader.raw("kline_daily", target, target)
    proofs = [*read_suspensions(root, [target.isoformat()]), *original.get("halted_evidence", [])]
    expected = {
        m["symbol"]
        for m in metadata
        if _scope(m) is True and (parse_listing_date(m.get("listing_date")) or date.min) <= target
    }
    observed = DailyCoverage(target)
    observed.observe(raw)
    active = observed.active & expected
    halted = ({r["symbol"] for r in proofs if r.get("confirmed")} | observed.halted) - active
    historical = original.get("complete") is True
    if historical:
        expected &= set(original["active_symbols"]) | set(original["halted_symbols"])
        active &= expected
    missing = expected - active - halted
    # Only a current membership estimate can drift from the historical universe.
    allowance = 0 if historical else len(expected) // 100
    if not active or len(missing) > allowance:
        raise DailyCoverageError(
            f"正式日线覆盖不足：应核对 {len(expected)} 只，"
            f"有行情或停牌证据 {len(expected - missing)} 只"
        )
    return (
        active,
        halted,
        {
            "universe": "当日归档" if historical else "当前维表估算",
            "expected": len(expected),
            "covered": len(expected - missing),
            "missing": len(missing),
        },
        proofs,
    )


def _causal_limit_up_median_20d(
    root,
    days: list[str],
    pos: int,
    markets: dict[str, dict],
    daily_lu_cache: dict[str, float | None],
    non_st_symbols: set[str],
) -> float | None:
    """按 D-20..D-1 严格因果计算近 20 日涨停中位数；旧 regime_history 缺列时由日线 parquet 补算。"""
    day = days[pos]
    existing = (markets.get(day) or {}).get("limit_up_median_20d")
    if finite(existing):
        return float(existing)
    prior_days = days[max(0, pos - 20) : pos]
    if len(prior_days) < 10:
        return None
    counts: list[float] = []
    for d in prior_days:
        row = markets.get(d) or {}
        if row.get("is_complete_day") is True and finite(row.get("limit_up")):
            counts.append(float(row["limit_up"]))
            continue
        if d not in daily_lu_cache:
            part_dir = root / "kline_daily_enriched" / f"date={d}"
            paths = sorted(part_dir.glob("*.parquet")) if part_dir.is_dir() else []
            if not paths:
                daily_lu_cache[d] = None
            else:
                lf = scan_enriched_parquet(paths, hive_partitioning=True).filter(
                    pl.col("quote_ts").is_null() & (pl.col("consecutive_limit_ups") > 0)
                )
                if non_st_symbols:
                    lf = lf.filter(pl.col("symbol").is_in(sorted(non_st_symbols)))
                cnt = guarded_collect(lf.select("symbol").unique()).height
                daily_lu_cache[d] = float(cnt)
        val = daily_lu_cache[d]
        if val is not None:
            counts.append(val)
    return float(median(counts)) if len(counts) >= 10 else None


def _sentiment_evidence(market: dict) -> dict | None:
    sentiment = market.get("sentiment")
    if isinstance(sentiment, dict):
        classification = sentiment.get("classification")
        if isinstance(classification, dict) and isinstance(classification.get("evidence"), dict):
            return classification["evidence"]
    classification = market.get("classification")
    if isinstance(classification, dict) and isinstance(classification.get("evidence"), dict):
        return classification["evidence"]
    return None


def _lookup_market_field(mapping: dict, key: str, evidence: dict | None = None) -> tuple[bool, object]:
    if isinstance(evidence, dict) and key in evidence:
        return True, evidence[key]
    if key in mapping:
        return True, mapping[key]
    return False, None


def _extract_valid_high_low_fields(
    mapping: dict,
    evidence: dict | None = None,
) -> dict[str, int | float | None]:
    """提取合法的高低切三字段；区分键缺失与零分母合法 None。"""
    valid: dict[str, int | float | None] = {}
    _, nb_raw = _lookup_market_field(mapping, "nuclear_button_count", evidence)
    nb = float(nb_raw) if finite(nb_raw) else None

    lbt_has, lbt_raw = _lookup_market_field(mapping, "low_board_touched_count", evidence)
    lbt = float(lbt_raw) if finite(lbt_raw) and float(lbt_raw) >= 0 else None
    if lbt_has and lbt is not None:
        valid["low_board_touched_count"] = int(lbt)

    lbs_has, lbs_raw = _lookup_market_field(mapping, "low_board_seal_rate", evidence)
    if lbs_has:
        if finite(lbs_raw):
            valid["low_board_seal_rate"] = float(lbs_raw)
        elif lbs_raw is None and lbt == 0.0:
            valid["low_board_seal_rate"] = None

    ngr_has, ngr_raw = _lookup_market_field(mapping, "nuclear_ge3_ratio", evidence)
    if ngr_has:
        if finite(ngr_raw):
            valid["nuclear_ge3_ratio"] = float(ngr_raw)
        elif ngr_raw is None and nb == 0.0:
            valid["nuclear_ge3_ratio"] = None

    return valid


def _market_universe_meta(market: dict) -> tuple[str | None, bool | None]:
    mv = market.get("method_version")
    ex_st = market.get("exclude_st")
    sent = market.get("sentiment") if isinstance(market.get("sentiment"), dict) else {}
    cls = (sent.get("classification") if isinstance(sent.get("classification"), dict) else None) or (
        market.get("classification") if isinstance(market.get("classification"), dict) else {}
    )
    cls_u = cls.get("universe") if isinstance(cls.get("universe"), dict) else {}
    sent_u = sent.get("universe") if isinstance(sent.get("universe"), dict) else {}
    if mv is None:
        mv = cls_u.get("method_version")
    if ex_st is None:
        ex_st = sent_u.get("exclude_st") if sent_u.get("exclude_st") is not None else cls_u.get("exclude_st")
    return mv, ex_st


def _same_methodology_regime_row(reg_row: dict | None, market: dict) -> bool:
    if not isinstance(reg_row, dict) or reg_row.get("is_complete_day") is not True:
        return False
    reg_mv = reg_row.get("method_version")
    if not reg_mv:
        return False
    market_mv, market_st = _market_universe_meta(market)
    expected_mv = market_mv if market_mv is not None else regime_builder.VERSION
    if reg_mv != expected_mv:
        return False
    reg_st = reg_row.get("exclude_st")
    return not (market_st is not None and reg_st is not None and reg_st != market_st)


def _resolve_exclude_st(market: dict) -> bool:
    _, market_st = _market_universe_meta(market)
    if market_st is not None:
        return bool(market_st)
    try:
        from app.services import preferences

        return bool(preferences.get_sentiment_exclude_st())
    except Exception:  # noqa: BLE001
        return True


def _extract_frozen_nuclear_count(
    market: dict,
    evidence: dict | None = None,
) -> int | None:
    """提取旧版 market/evidence 中已冻结同口径的核按钮总数（仅接受非负整数）。"""
    market_mv, _ = _market_universe_meta(market)
    if market_mv is not None and market_mv != regime_builder.VERSION:
        return None
    has_nb, nb_raw = _lookup_market_field(market, "nuclear_button_count", evidence)
    if not has_nb or isinstance(nb_raw, bool) or not finite(nb_raw):
        return None
    nb_val = float(nb_raw)
    if nb_val < 0 or nb_val != int(nb_val):
        return None
    return int(nb_val)


def _compute_nuclear_ge3_count_from_d1_d(
    frame: pl.DataFrame,
    d_prev: date,
    d_curr: date,
) -> int | None:
    """在 D-3..D-2 缺失时，仅凭完整的 D-1/D 正式行情计算三板以上核按钮分子家数。"""
    suspended = (pl.col("volume").eq(0) & pl.col("change_pct").eq(0)).fill_null(False)
    formal = pl.col("quote_ts").is_null()
    df = frame.with_columns(suspended.alias("_suspended"), formal.alias("_formal"))
    prev_df = df.filter(pl.col("date") == d_prev)
    curr_df = df.filter(pl.col("date") == d_curr)
    if prev_df.is_empty() or curr_df.is_empty():
        return None
    prev_ok = prev_df.select(
        ((pl.col("consecutive_limit_ups").is_not_null() | pl.col("_suspended")) & pl.col("_formal")).all()
    ).item()
    today_ld_ok = curr_df.select(
        pl.col("_formal").all()
        & (pl.col("signal_limit_down").is_not_null().any() | pl.col("_suspended").all())
    ).item()
    if not prev_ok or not today_ld_ok:
        return None
    ge3_prev = prev_df.filter(
        ~pl.col("_suspended") & pl.col("consecutive_limit_ups").ge(3).fill_null(False)
    ).select("symbol").unique()
    ld_today = curr_df.filter(
        pl.col("signal_limit_down").eq(True) & pl.col("_formal") & ~pl.col("_suspended")
    ).select("symbol").unique()
    return ge3_prev.join(ld_today, on="symbol", how="inner").height


def _compute_high_low_fields_from_daily(
    root,
    days: list[str],
    pos: int,
    members: list[dict],
    *,
    exclude_st: bool,
    frozen_nuclear_count: int | None = None,
) -> dict[str, int | float | None]:
    """有界读取 D-3..D 正式行情，复用 cohort_performance 计算高低切三字段。"""
    if pos < 1 or pos >= len(days):
        return {}
    win_days = days[max(0, pos - 3) : pos + 1]
    win_dates = [date.fromisoformat(d) for d in win_days]
    prev_day, cur_day = days[pos - 1], days[pos]
    d_prev, d_curr = date.fromisoformat(prev_day), date.fromisoformat(cur_day)
    day_paths: dict[str, list] = {}
    for d_str in win_days:
        part_dir = root / "kline_daily_enriched" / f"date={d_str}"
        day_paths[d_str] = sorted(part_dir.glob("*.parquet")) if part_dir.is_dir() else []
    if not day_paths[prev_day] or not day_paths[cur_day]:
        return {}
    all_paths = [p for d_str in win_days for p in day_paths[d_str]]
    frame = guarded_collect(
        scan_enriched_parquet(all_paths, hive_partitioning=True)
        .filter(pl.col("quote_ts").is_null() & pl.col("date").is_in(win_dates))
        .select(_HIGH_LOW_DAILY_COLS)
    )
    if frame.is_empty():
        return {}
    frame = frame.unique(subset=["symbol", "date"], keep="last", maintain_order=True)
    if exclude_st:
        if members:
            st_syms = {
                m["symbol"].upper()
                for m in members
                if isinstance(m.get("symbol"), str)
                and (m.get("is_st") is True or is_risk_warning_name(m.get("name")))
            }
        else:
            from app.services.market_mainline import load_risk_warning_symbols

            st_syms = set(load_risk_warning_symbols(root))
        if st_syms:
            frame = frame.filter(~pl.col("symbol").str.to_uppercase().is_in(sorted(st_syms)))
    prior_frame = frame.filter(pl.col("date") < d_curr)
    prev_frame = prior_frame.filter(pl.col("date") == d_prev)
    curr_frame = frame.filter(pl.col("date") == d_curr)
    if prev_frame.is_empty() or curr_frame.is_empty():
        return {}
    # 保留 D-3..D-1 任一日有记录的标的：避免丢弃 D-3/D-2 曾二板但 D-1 缺行或停牌的核按钮股，
    # 同时排除窗口内无前置收盘价的长期停牌复牌股/首日新股拖垮当日炸板完整性标记。
    prior_syms = prior_frame["symbol"].unique().to_list()
    curr_frame = curr_frame.filter(pl.col("symbol").is_in(prior_syms))
    if curr_frame.is_empty():
        return {}
    frame = pl.concat([prior_frame, curr_frame]).sort(["symbol", "date"])
    raw_halt = ((pl.col("volume") == 0) & (pl.col("amount") == 0)).fill_null(False)
    frame = frame.with_columns(
        pl.when(raw_halt)
        .then(0.0)
        .otherwise(pl.col("close") / pl.col("close").shift(1).over("symbol") - 1.0)
        .alias("change_pct"),
        (pl.col("consecutive_limit_ups") > 0).alias("signal_limit_up"),
        (pl.col("consecutive_limit_downs") > 0).alias("signal_limit_down"),
    )
    inst_df = pl.DataFrame(members, infer_schema_length=None) if members else None
    frame = attach_limit_up_signals(frame, instruments=inst_df, calendar=days[: pos + 1])
    cohorts = cohort_performance(frame, win_dates)
    hit = cohorts.filter(pl.col("date") == d_curr)
    if hit.is_empty():
        return {}
    result = _extract_valid_high_low_fields(hit.to_dicts()[0])
    if (
        "nuclear_ge3_ratio" not in result
        and frozen_nuclear_count is not None
        and frozen_nuclear_count > 0
    ):
        ge3_count = _compute_nuclear_ge3_count_from_d1_d(frame, d_prev, d_curr)
        if ge3_count is not None and frozen_nuclear_count >= ge3_count:
            result["nuclear_ge3_ratio"] = float(ge3_count) / float(frozen_nuclear_count)
    return result


def _apply_market_updates(market: dict, updates: dict[str, int | float | None]) -> dict:
    if not updates:
        return market
    merged = {**market, **updates}
    sent = merged.get("sentiment")
    if isinstance(sent, dict):
        cls = sent.get("classification")
        if isinstance(cls, dict) and isinstance(cls.get("evidence"), dict):
            merged["sentiment"] = {
                **sent,
                "classification": {**cls, "evidence": {**cls["evidence"], **updates}},
            }
    cls = merged.get("classification")
    if isinstance(cls, dict) and isinstance(cls.get("evidence"), dict):
        merged["classification"] = {**cls, "evidence": {**cls["evidence"], **updates}}
    return merged


def _backfill_high_low_switch_fields(
    root,
    days: list[str],
    pos: int,
    market: dict,
    markets: dict[str, dict],
    members: list[dict],
) -> dict:
    """补齐旧版 readiness.market 缺失的高低切三字段：优先同日同口径 regime_history，否则 D-3..D 正式行情回算。"""
    evidence = _sentiment_evidence(market)
    existing_valid = _extract_valid_high_low_fields(market, evidence)
    missing = [k for k in _HIGH_LOW_SWITCH_FIELDS if k not in existing_valid]
    if not missing:
        return market

    updates: dict[str, int | float | None] = {}
    day = days[pos]
    reg_row = markets.get(day)
    if _same_methodology_regime_row(reg_row, market):
        reg_valid = _extract_valid_high_low_fields(reg_row)
        for k in missing:
            if k in reg_valid:
                updates[k] = reg_valid[k]

    frozen_nb: int | None = None
    if "nuclear_ge3_ratio" in missing and "nuclear_ge3_ratio" not in updates:
        frozen_nb = _extract_frozen_nuclear_count(market, evidence)
        if frozen_nb == 0:
            updates["nuclear_ge3_ratio"] = None

    still_missing = [k for k in missing if k not in updates]
    if still_missing:
        computed = _compute_high_low_fields_from_daily(
            root,
            days,
            pos,
            members,
            exclude_st=_resolve_exclude_st(market),
            frozen_nuclear_count=frozen_nb if "nuclear_ge3_ratio" in still_missing else None,
        )
        for k in still_missing:
            if k in computed:
                updates[k] = computed[k]

    return _apply_market_updates(market, updates)


def replay(repo, start: date, end: date, progress):
    root = repo.store.data_dir
    with suppress(Exception):  # 近端回填失败不阻断回放
        backfill_timeseries_from_readiness(root)
    reader = SectorReviewReader(root)
    calendar = calendar_status(root)
    days = calendar.get("days", [])
    selected = [d for d in days if start.isoformat() <= d <= end.isoformat()]
    if not selected:
        raise ValueError("区间内没有已确认交易日")
    instruments = root / "instruments" / "instruments.parquet"
    metadata = pl.read_parquet(instruments).to_dicts() if instruments.is_file() else []
    markets = {str(r["date"]): r for r in regime_builder.load_regime_history(root).to_dicts()}
    non_st_symbols = {
        m["symbol"]
        for m in metadata
        if isinstance(m.get("symbol"), str)
        and m.get("is_st") is not True
        and not is_risk_warning_name(m.get("name"))
    }
    daily_lu_cache: dict[str, float | None] = {}
    store = EveningReportStore(root)
    first = days.index(selected[0])
    issues = {}
    # 旧失败记录仅定位需要按逐股口径复验的日期。原始行情、停牌和复权指标均取本轮数据。
    rechecked: dict[str, set[str] | None] = {}
    for day in days[max(26, first - WINDOW + 1) : first]:
        prior = read_json(sandbox_path(root, day))
        if prior and prior.get("status") == "unavailable":
            progress("evening_sandbox", 0, f"复核历史行情 {day}", skip_log=True)
            original = store.readiness(day) or {}
            try:
                active, _, _, _ = _day_coverage(
                    root, reader, date.fromisoformat(day), original.get("metadata") or metadata, original
                )
                rechecked[day] = active
            except DailyCoverageError:
                rechecked[day] = None
    completed = 0
    exact_pit_days = lagged_pit_days = fallback_days = 0
    pit_dates: list[str] = []
    for i, day in enumerate(selected):
        pos = first + i

        def check(i=i, day=day):
            progress("evening_sandbox", int(i * 100 / len(selected)), f"回放 {day}", skip_log=True)

        check()
        target = date.fromisoformat(day)
        snapshot = {"trade_date": day, "mode": "sandbox", "notice": NOTICE, "selection_policy_version": SELECTION_POLICY_VERSION}
        try:
            if pos < 26:
                raise DailyCoverageError("题材强度所需市场交易日历不足 27 日")
            original = store.readiness(day) or {}
            classifications, concept_source, concept_snapshot_date = _classifications_for_day(
                reader, target, readiness=original,
            )
            members = original.get("metadata") or metadata
            active, halted, coverage, proofs = _day_coverage(root, reader, target, members, original)
            lu_median_20d = _causal_limit_up_median_20d(
                root, days, pos, markets, daily_lu_cache, non_st_symbols
            )
            market = original.get("market") or {
                **markets.get(day, {}),
                "sentiment": load_observation(root, day),
            }
            if lu_median_20d is not None and not finite(market.get("limit_up_median_20d")):
                market = {**market, "limit_up_median_20d": lu_median_20d}
            market = _backfill_high_low_switch_fields(root, days, pos, market, markets, members)
            evidence = {
                **{k: v for k, v in original.items() if k not in ("style_spread", "index_context", "abnormal_ecology")},
                "date": day,
                "calendar": calendar,
                "cutoff": day + "T16:00:00+08:00",
                "classifications": classifications,
                "classification_comparisons": [],
                "market": market,
                "limit_up_median_20d": lu_median_20d,
                "industry_status": "available" if len(classifications) == 2 else "missing",
                "metadata": members,
                "stock_generation": original.get("stock_generation"),
                "active_symbols": active,
                "halted_symbols": halted,
                "halted_evidence": proofs,
            }
            inputs = load_inputs(repo, target, evidence, check, replay=True)
            enriched = valid_prices(inputs.prices)
            missing = active - set(enriched.filter(pl.col("date") == target)["symbol"])
            if missing:
                raise DailyCoverageError(
                    f"正式复权日线或涨跌停指标缺少 {len(missing)} / {len(active)} 只"
                )
            lookback = days[max(0, pos - WINDOW + 1) : pos]
            price_gaps = history_price_gaps(
                lookback,
                enriched,
                members,
                inputs.provenance.get("suspensions", []),
                rechecked,
            )
            recent = set(days[max(0, pos - 26):pos])
            history_gaps = sorted(recent.intersection(issues.keys() | set(price_gaps)))
            report = build_report(inputs, cancel_check=check)
            coverage["theme_members"] = report["audit"]["branch_coverage"]
            snapshot.update(
                status="complete",
                concept_source=concept_source,
                concept_snapshot_date=concept_snapshot_date,
                coverage=coverage,
                history_gaps=history_gaps,
                price_gaps=price_gaps,
                market={"phase": market.get("phase"), "state": market.get("state")},
                selection_policy_version=SELECTION_POLICY_VERSION,
                regime_route=report["regime_route"],
                abnormal_ecology=report.get("abnormal_ecology"),
                statistics=report["statistics"],
                capacity_exclusions=[
                    {"symbol": row["symbol"], "branch": row["observation"]["primary_branch"]["id"],
                     "reason": row["observation"]["quota"]["decision"]}
                    for row in report["records"]
                    if not row["selected"] and (row["observation"].get("niche") or {}).get("id") == "core_cap"
                ],
                records=[compact_sample(r) for r in report["records"] if r["selected"]],
            )
            if concept_source == "point_in_time":
                exact_pit_days += 1
                pit_dates.append(concept_snapshot_date or day)
            elif concept_source == "point_in_time_lagged":
                lagged_pit_days += 1
                pit_dates.append(concept_snapshot_date or day)
            else:
                fallback_days += 1
            completed += 1
            del report, inputs
        except DailyCoverageError as exc:
            issues[day] = str(exc)
            if pos >= 26:
                rechecked[day] = None
            snapshot.update(status="unavailable", reason=str(exc))
        atomic_json(sandbox_path(root, day), snapshot, before_commit=check)
    return {
        "days": completed,
        "start": selected[0],
        "end": selected[-1],
        "notice": NOTICE,
        "concept_coverage": {
            "exact_pit_days": exact_pit_days,
            "lagged_pit_days": lagged_pit_days,
            "fallback_days": fallback_days,
            "first_pit_date": min(pit_dates) if pit_dates else None,
        },
        "unavailable": {d: reason for d, reason in issues.items() if d >= selected[0]},
        "warmup_unavailable": {d: reason for d, reason in issues.items() if d < selected[0]},
    }
