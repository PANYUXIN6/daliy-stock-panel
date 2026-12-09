"""共享题材噪音净化与个股主驱动板块归因。

从多概念标签中清洗复盘属性、交易通道、指数成分与风格噪音，结合成员规模约束、
当日同伴共振密度与连板周期轨迹一致性，为每只活跃股输出：
  - primary_sector: 主驱动题材（至多 1 个；无同伴联动时为 None）
  - secondary_sectors: 叠加共振题材（0～2 个）
  - is_independent: 是否独立走强 / 独苗
  - industry_l2: 回退展示用的二级行业
"""
from __future__ import annotations

import logging
import math
import re
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl

from app.parquet import scan_enriched_parquet
from app.services.evening_report_classification import exclusion as evening_exclusion
from app.services.rps_rotation import _load_concept_map_df

logger = logging.getLogger(__name__)

MIN_CONCEPT_MEMBERS = 4
MAX_FOCUSED_MEMBERS = 800
STRONG_GAIN_THRESHOLD = 0.06
MAX_STREAK_LOOKBACK = 15

# 在晚报精确排除表基础上，补充连板视图常见纯状态/通道/行情标签（严格全等匹配）。
_EXTRA_NOISE_LABELS = frozenset({
    "昨日涨停_含一字",
    "昨日连板_含一字",
    "昨日触板",
    "转融券标的",
    "深股通标的",
    "沪股通标的",
    "融资融券标的",
    "百元股",
    "破净股",
    "微盘股",
    "中盘股",
    "大盘股",
    "业绩预增",
    "业绩预亏",
    "业绩预降",
    "送转填权",
    "高送转",
    "股权激励",
    "回购增持再贷款概念",
    "机构重仓",
    "基金重仓",
    "社保重仓",
    "QFII重仓",
    "汇金持股",
    "证金概念",
    "陆股通",
    "深成500",
    "创业板综",
    "上证380",
    "中证500成份股",
    "中证1000成份股",
})
_FULL_SYMBOL_RE = re.compile(r"^\d{6}\.(SH|SZ|BJ)$")


def is_noise_concept(label: str | None) -> bool:
    """判断概念标签是否属于非产业题材噪音。"""
    if not label:
        return True
    text = label.strip()
    if not text:
        return True
    if evening_exclusion(text) is not None:
        return True
    return text in _EXTRA_NOISE_LABELS


def _extract_industry_l2(raw: str | None) -> str | None:
    if not raw:
        return None
    parts = [p.strip() for p in str(raw).split("-") if p.strip()]
    if not parts:
        return None
    return "-".join(parts[:2])


def _normalize_concept_maps(
    concept_df: pl.DataFrame,
    industry_df: pl.DataFrame | None = None,
) -> tuple[dict[str, list[str]], dict[str, int], dict[str, str]]:
    """把 (symbol, concept) 与 (symbol, industry) 映射整理为纯净的按代码字典与成员规模。"""
    sym_concepts: dict[str, list[str]] = defaultdict(list)
    concept_codes: dict[str, set[str]] = defaultdict(set)

    if not concept_df.is_empty() and {"_sym_up", "concept"}.issubset(concept_df.columns):
        seen_pairs: set[tuple[str, str]] = set()
        for sym_raw, concept_raw in concept_df.select("_sym_up", "concept").iter_rows():
            if not sym_raw or not concept_raw:
                continue
            sym = str(sym_raw).upper()
            concept = str(concept_raw).strip()
            if is_noise_concept(concept):
                continue
            code6 = sym.split(".", 1)[0]
            concept_codes[concept].add(code6)
            if _FULL_SYMBOL_RE.match(sym) and (sym, concept) not in seen_pairs:
                seen_pairs.add((sym, concept))
                sym_concepts[sym].append(concept)
        # 兼容调用方仅提供 6 位代码或无后缀映射的场景
        if not sym_concepts:
            for sym_raw, concept_raw in concept_df.select("_sym_up", "concept").iter_rows():
                if not sym_raw or not concept_raw:
                    continue
                sym = str(sym_raw).upper()
                concept = str(concept_raw).strip()
                if is_noise_concept(concept):
                    continue
                if (sym, concept) not in seen_pairs:
                    seen_pairs.add((sym, concept))
                    sym_concepts[sym].append(concept)

    member_counts = {c: len(codes) for c, codes in concept_codes.items()}

    sym_industry: dict[str, str] = {}
    if industry_df is not None and not industry_df.is_empty() and {"_sym_up", "industry"}.issubset(industry_df.columns):
        for sym_raw, ind_raw in industry_df.select("_sym_up", "industry").iter_rows():
            if not sym_raw or not ind_raw:
                continue
            sym = str(sym_raw).upper()
            l2 = _extract_industry_l2(str(ind_raw))
            if l2 and sym not in sym_industry:
                sym_industry[sym] = l2

    return dict(sym_concepts), member_counts, sym_industry


def _day_concept_stats(
    day_rows: dict[str, tuple[bool, int, bool]],
    sym_concepts: dict[str, list[str]],
) -> dict[str, tuple[int, int, int]]:
    """统计单日每个概念的 (lu_count, ge2_count, strong_only_count)。"""
    lu_cnt: dict[str, int] = defaultdict(int)
    ge2_cnt: dict[str, int] = defaultdict(int)
    strong_cnt: dict[str, int] = defaultdict(int)
    for sym, (is_lu, boards, is_strong_only) in day_rows.items():
        if not (is_lu or is_strong_only):
            continue
        concepts = sym_concepts.get(sym) or sym_concepts.get(sym.split(".", 1)[0])
        if not concepts:
            continue
        for c in concepts:
            if is_lu:
                lu_cnt[c] += 1
                if boards >= 2:
                    ge2_cnt[c] += 1
            elif is_strong_only:
                strong_cnt[c] += 1
    keys = set(lu_cnt) | set(strong_cnt)
    return {c: (lu_cnt[c], ge2_cnt[c], strong_cnt[c]) for c in keys}


def _extract_day_facts(frame: pl.DataFrame) -> dict[str, tuple[bool, int, bool]]:
    """从单日行情帧提取 {symbol: (is_limit_up, boards, is_strong_only)}。"""
    if frame.is_empty() or "symbol" not in frame.columns:
        return {}
    has_lu = "signal_limit_up" in frame.columns
    has_boards = "consecutive_limit_ups" in frame.columns
    has_chg = "change_pct" in frame.columns
    cols = ["symbol"]
    if has_lu:
        cols.append("signal_limit_up")
    if has_boards:
        cols.append("consecutive_limit_ups")
    if has_chg:
        cols.append("change_pct")

    facts: dict[str, tuple[bool, int, bool]] = {}
    for row in frame.select(cols).iter_rows(named=True):
        sym = str(row["symbol"]).upper()
        raw_boards = row.get("consecutive_limit_ups") if has_boards else 0
        boards = int(raw_boards) if raw_boards is not None else 0
        lu_val = row.get("signal_limit_up") if has_lu else None
        is_lu = bool(lu_val) if lu_val is not None else (boards >= 1)
        if is_lu and boards < 1:
            boards = 1
        chg = row.get("change_pct") if has_chg else None
        is_strong_only = (
            not is_lu
            and chg is not None
            and isinstance(chg, (int, float))
            and math.isfinite(chg)
            and chg >= STRONG_GAIN_THRESHOLD
        )
        facts[sym] = (is_lu, boards, is_strong_only)
    return facts


def attribute_sectors_from_frames(
    target_symbols: list[str],
    today_frame: pl.DataFrame,
    concept_df: pl.DataFrame,
    *,
    industry_df: pl.DataFrame | None = None,
    prior_frames: list[pl.DataFrame] | None = None,
    symbol_boards: dict[str, int] | None = None,
    min_members: int = MIN_CONCEPT_MEMBERS,
    max_focused_members: int = MAX_FOCUSED_MEMBERS,
) -> dict[str, dict[str, Any]]:
    """纯函数归因：给定当日及前序连板日行情与概念/行业映射，返回个股主驱动归属。

    prior_frames 按时间倒序排列（index 0 为 T-1，index 1 为 T-2，依此类推）。
    """
    sym_concepts, member_counts, sym_industry = _normalize_concept_maps(concept_df, industry_df)
    today_facts = _extract_day_facts(today_frame)
    today_stats = _day_concept_stats(today_facts, sym_concepts)

    prior_facts_list: list[dict[str, tuple[bool, int, bool]]] = []
    prior_stats_list: list[dict[str, tuple[int, int, int]]] = []
    for pf in prior_frames or []:
        pfacts = _extract_day_facts(pf)
        prior_facts_list.append(pfacts)
        prior_stats_list.append(_day_concept_stats(pfacts, sym_concepts))

    def _peer_score(
        sym: str,
        concept: str,
        facts: dict[str, tuple[bool, int, bool]],
        stats: dict[str, tuple[int, int, int]],
    ) -> tuple[float, int, int, int]:
        n_c = member_counts.get(concept, 0)
        if n_c <= 0:
            return 0.0, 0, 0, 0
        tot_lu, tot_ge2, tot_strong = stats.get(concept, (0, 0, 0))
        self_lu, self_boards, self_strong = facts.get(sym, (False, 0, False))
        peer_lu = max(0, tot_lu - (1 if self_lu else 0))
        peer_ge2 = max(0, tot_ge2 - (1 if self_lu and self_boards >= 2 else 0))
        peer_strong = max(0, tot_strong - (1 if self_strong else 0))
        score = (peer_lu + 0.6 * peer_ge2 + 0.2 * peer_strong) / math.sqrt(n_c)
        return score, peer_lu, peer_ge2, peer_strong

    results: dict[str, dict[str, Any]] = {}
    for raw_sym in target_symbols:
        sym = str(raw_sym).upper()
        concepts = sym_concepts.get(sym) or sym_concepts.get(sym.split(".", 1)[0]) or []
        industry_l2 = sym_industry.get(sym) or sym_industry.get(sym.split(".", 1)[0])
        today_self = today_facts.get(sym, (False, 0, False))
        boards = (symbol_boards or {}).get(sym, today_self[1])
        prev_days_count = min(max(0, boards - 1), len(prior_stats_list), MAX_STREAK_LOOKBACK)

        focused_candidates: list[dict[str, Any]] = []
        broad_candidates: list[dict[str, Any]] = []
        for c in concepts:
            n_c = member_counts.get(c, 0)
            if n_c < min_members:
                continue
            s_today, peer_lu, peer_ge2, peer_strong = _peer_score(sym, c, today_facts, today_stats)
            if not (peer_lu >= 1 or peer_strong >= 2):
                continue
            if prev_days_count > 0:
                prev_scores = [
                    _peer_score(sym, c, prior_facts_list[idx], prior_stats_list[idx])[0]
                    for idx in range(prev_days_count)
                ]
                avg_prev = sum(prev_scores) / len(prev_scores)
                total_score = 0.6 * s_today + 0.4 * avg_prev
            else:
                total_score = s_today
            item = {
                "name": c,
                "score": round(total_score, 6),
                "today_score": round(s_today, 6),
                "peer_lu": peer_lu,
                "peer_ge2": peer_ge2,
                "peer_strong": peer_strong,
                "member_count": n_c,
            }
            if n_c <= max_focused_members:
                focused_candidates.append(item)
            else:
                broad_candidates.append(item)

        pool = focused_candidates if focused_candidates else broad_candidates
        pool.sort(key=lambda x: (-x["score"], -x["peer_lu"], x["member_count"], x["name"]))

        if not pool:
            results[sym] = {
                "primary_sector": None,
                "secondary_sectors": [],
                "is_independent": True,
                "industry_l2": industry_l2,
                "primary_stats": None,
                "concepts": concepts,
            }
            continue

        primary = pool[0]
        secondaries = [
            cand["name"]
            for cand in pool[1:]
            if cand["peer_lu"] >= 2 and cand["score"] >= primary["score"] * 0.60
        ][:2]
        results[sym] = {
            "primary_sector": primary["name"],
            "secondary_sectors": secondaries,
            "is_independent": False,
            "industry_l2": industry_l2,
            "primary_stats": {
                "score": primary["score"],
                "peer_lu": primary["peer_lu"],
                "peer_ge2": primary["peer_ge2"],
                "peer_strong": primary["peer_strong"],
                "member_count": primary["member_count"],
            },
            "concepts": concepts,
        }
    return results


def _load_prior_day_frames(
    data_dir: Path,
    as_of: date,
    max_days: int,
    allowed_symbols: set[str] | None = None,
) -> list[pl.DataFrame]:
    """窄扫 as_of 之前最近 max_days 个已存交易日 enriched 分区，返回按时间倒序的帧列表。"""
    if max_days <= 0:
        return []
    root = Path(data_dir) / "kline_daily_enriched"
    if not root.is_dir():
        return []
    as_of_s = as_of.isoformat()
    partitions: list[tuple[str, Path]] = []
    for entry in root.iterdir():
        if entry.is_dir() and entry.name.startswith("date="):
            d_str = entry.name[5:]
            if d_str < as_of_s:
                partitions.append((d_str, entry))
    partitions.sort(key=lambda pair: pair[0], reverse=True)
    target_days = [d_str for d_str, _ in partitions[:max_days]]
    if not target_days:
        return []
    # 额外向前多读最多 3 个前序交易日用于按 symbol 向量化推导 change_pct（零未来函数，全部严格 < as_of）
    load_parts = partitions[: max_days + 3]
    allowed_list = sorted({str(s).upper() for s in allowed_symbols}) if allowed_symbols is not None else None
    parts: list[pl.DataFrame] = []
    for d_str, part_dir in load_parts:
        files = sorted(part_dir.glob("*.parquet"))
        if not files:
            continue
        try:
            lf = scan_enriched_parquet(files)
            if allowed_list is not None:
                lf = lf.filter(pl.col("symbol").is_in(allowed_list))
            df_part = lf.select(
                pl.col("symbol").cast(pl.String).str.to_uppercase().alias("symbol"),
                pl.coalesce(pl.col("date").cast(pl.String).str.slice(0, 10), pl.lit(d_str)).alias("date"),
                pl.col("close").cast(pl.Float64),
                pl.col("consecutive_limit_ups").cast(pl.UInt32),
                pl.col("quote_ts").cast(pl.Int64),
            ).collect()
            if not df_part.is_empty():
                parts.append(df_part)
        except (OSError, pl.exceptions.PolarsError):
            logger.debug("读取前序连板分区失败: %s", part_dir, exc_info=True)
            continue

    if not parts:
        return []
    combined = (
        pl.concat(parts, how="vertical")
        .with_columns(pl.col("quote_ts").is_null().alias("_is_formal"))
        .sort(["symbol", "date", "_is_formal", "quote_ts"], descending=[False, False, True, True], nulls_last=True)
        .unique(subset=["symbol", "date"], keep="first")
        .drop("_is_formal", "quote_ts")
        .sort(["symbol", "date"])
    )
    prev_close = pl.col("close").shift(1).over("symbol")
    combined = (
        combined.with_columns(
            pl.when(prev_close > 0)
            .then(pl.col("close") / prev_close - 1.0)
            .otherwise(None)
            .alias("change_pct"),
            (pl.col("consecutive_limit_ups").fill_null(0) >= 1).alias("signal_limit_up"),
        )
        .filter(pl.col("date").is_in(target_days))
        .select("symbol", "date", "signal_limit_up", "consecutive_limit_ups", "change_pct")
    )
    if combined.is_empty():
        return []
    by_day = {
        str(k[0]): sub.drop("date")
        for k, sub in combined.partition_by("date", as_dict=True).items()
    }
    return [by_day[d_str] for d_str in target_days if d_str in by_day]


def attribute_sectors_for_date(
    repo: Any,
    as_of: date,
    target_symbols: list[str],
    today_frame: pl.DataFrame,
    *,
    symbol_boards: dict[str, int] | None = None,
) -> dict[str, dict[str, Any]]:
    """结合仓库概念/行业快照与前序连板日行情，批量计算个股主驱动板块归因。"""
    if not target_symbols:
        return {}
    try:
        concept_df, _ = _load_concept_map_df(repo, "concept")
    except Exception:  # noqa: BLE001 -- 可选扩展数据缺失时降级为空映射
        logger.debug("读取概念映射失败，降级为空归因", exc_info=True)
        concept_df = pl.DataFrame()
    try:
        industry_df, _ = _load_concept_map_df(repo, "industry")
    except Exception:  # noqa: BLE001
        logger.debug("读取行业映射失败", exc_info=True)
        industry_df = pl.DataFrame()

    max_boards = max((symbol_boards or {}).values(), default=1)
    lookback = min(max(0, max_boards - 1), MAX_STREAK_LOOKBACK)
    allowed = (
        set(today_frame["symbol"].drop_nulls().to_list())
        if not today_frame.is_empty() and "symbol" in today_frame.columns
        else None
    )
    data_dir = getattr(getattr(repo, "store", None), "data_dir", None)
    prior_frames = (
        _load_prior_day_frames(Path(data_dir), as_of, lookback, allowed_symbols=allowed)
        if data_dir is not None and lookback > 0
        else []
    )
    return attribute_sectors_from_frames(
        target_symbols,
        today_frame,
        concept_df,
        industry_df=industry_df,
        prior_frames=prior_frames,
        symbol_boards=symbol_boards,
    )
