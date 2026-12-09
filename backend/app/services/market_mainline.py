"""市场主线(板块/概念)识别 — 基于涨停梯队的历史聚合。

用户判据的量化: 主升阶段的主线 = 同一概念内涨停家数多、最高连板高、
梯队档位填得满(2 板到最高板之间不断层)。对每个交易日按概念聚合涨停梯队,
截面 rank 归一后加权成主线分, 持久化为日频时序, 供市场环境页展示
"什么阶段走什么主升"。

口径限制(重要): 概念成分来自 ext_gn_ths 快照(本地自 2026-07 起留存, 无历史
版本)。历史主线是把"今天的成分"回看历史 — 早年存在归属漂移(新概念不会
出现在旧时段、成分调整会错归属)。MEMBERSHIP_NOTE 随 API 返回给前端展示。

性能: 全量回填只窄扫 enriched 的 4 列并先过滤连板 >=1(全历史 ~10 万行),
join 概念映射后 group_by, 峰值内存 <100MB。
"""
from __future__ import annotations

import logging
import threading
from datetime import date
from pathlib import Path

import polars as pl

from app.market_time import cn_today
from app.polars_guard import guarded_collect
from app.services.fs_utils import atomic_write_parquet
from app.services.rps_rotation import _load_concept_map_df

logger = logging.getLogger(__name__)

MEMBERSHIP_NOTE = (
    "板块成分为当前快照回看历史，无历史成员版本，早年主线存在归属漂移。"
    "旧行业路径按前两级聚合，fuyao 行业按原始名称聚合；已保存的历史主线保留当时标签与结果"
)

MAINLINE_DIR = "mainline_history"
_TOP_PER_DAY = 30          # 每日持久化的主线数(按分数截断)
_INDUSTRY_LEVEL = 2        # 行业主线取前两级(如 计算机-软件开发)
_MIN_LIMIT_UP = 3          # 单概念当日最少涨停家数(低于此不参与排名)

# 主线分权重: 概念内涨停家数 / 最高连板 / 梯队档位数 / 二板以上家数
_SCORE_WEIGHTS = {
    "limit_up_count": 0.35,
    "max_boards": 0.25,
    "rungs_filled": 0.25,
    "ge2_count": 0.15,
}


def _resolve_filter_config(filter_cfg: dict | None) -> dict:
    """解析过滤配置; None 时读用户偏好(宽基/风格标签过滤, 见 preferences 文档)。"""
    if filter_cfg is not None:
        return {
            "min_members": int(filter_cfg.get("min_members", 4)),
            "max_members": int(filter_cfg.get("max_members", 600)),
            "blacklist": {str(x) for x in filter_cfg.get("blacklist") or []},
        }
    try:
        from app.services import preferences

        cfg = preferences.get_mainline_filter_config()
        return {
            "min_members": int(cfg["min_members"]),
            "max_members": int(cfg["max_members"]),
            "blacklist": set(cfg["blacklist"]),
        }
    except (OSError, UnicodeError, ValueError, TypeError, KeyError, AttributeError):
        logger.debug("主线过滤偏好读取失败", exc_info=True)
        return {"min_members": 4, "max_members": 600, "blacklist": set()}


def mainline_path(data_dir: Path) -> Path:
    return data_dir / MAINLINE_DIR / "part.parquet"


_ST_CACHE_LOCK = threading.Lock()
_ST_SYMBOLS_CACHE: dict[str, tuple[tuple[int, int], frozenset[str]]] = {}


def _enriched_files_in_range(enriched_dir: Path, start: date, end: date) -> list[Path]:
    """按 date=YYYY-MM-DD 分区目录裁剪目标日期区间文件，避免全目录 glob 扫描全部历史年份。"""
    files: list[Path] = []
    has_date_dirs = False
    for entry in sorted(enriched_dir.iterdir()):
        if entry.is_dir() and entry.name.startswith("date="):
            has_date_dirs = True
            try:
                d = date.fromisoformat(entry.name[5:15])
            except ValueError:
                continue
            if start <= d <= end:
                files.extend(sorted(entry.glob("*.parquet")))
    if not has_date_dirs:
        files = sorted(enriched_dir.rglob("*.parquet"))
    return files


def load_risk_warning_symbols(data_dir: Path) -> frozenset[str]:
    """当前维表快照中名称含 ST 标记的 symbol 集合(大写), 供主线/情绪统计剔除。

    判定与 indicators 涨跌停口径共用同一权威实现(price_limits.polars_is_risk_warning_name,
    即名称含 "ST", 覆盖 ST/*ST/S*ST)。按 (str(data_dir), latest_mtime) 缓存，
    维表更新后立即失效，跨目录隔离。
    """
    global _ST_SYMBOLS_CACHE
    from app.price_limits import polars_is_risk_warning_name

    resolved = str(Path(data_dir).resolve())
    inst_dir = Path(data_dir) / "instruments"
    files: list[Path] = []
    latest_mtime = 0
    if inst_dir.is_dir():
        try:
            files = sorted(inst_dir.rglob("*.parquet"))
            for p in files:
                try:
                    mt = p.stat().st_mtime_ns
                    if mt > latest_mtime:
                        latest_mtime = mt
                except OSError:
                    continue
        except OSError:
            files = []
    fp = (len(files), latest_mtime)
    with _ST_CACHE_LOCK:
        if _ST_SYMBOLS_CACHE is None:
            _ST_SYMBOLS_CACHE = {}
        cached = _ST_SYMBOLS_CACHE.get(resolved)
        if cached is not None and cached[0] == fp:
            return cached[1]

    syms: frozenset[str] = frozenset()
    if files:
        try:
            df = pl.read_parquet(files).select(["symbol", "name"])
            st = df.filter(polars_is_risk_warning_name(pl.col("name")))
            syms = frozenset(s.upper() for s in st["symbol"].to_list())
        except (OSError, pl.exceptions.PolarsError) as e:
            logger.warning("load risk-warning symbols failed: %s", e, exc_info=True)
    with _ST_CACHE_LOCK:
        if _ST_SYMBOLS_CACHE is None:
            _ST_SYMBOLS_CACHE = {}
        if len(_ST_SYMBOLS_CACHE) >= 32:
            _ST_SYMBOLS_CACHE.clear()
        _ST_SYMBOLS_CACHE[resolved] = (fp, syms)
    return syms


def load_mainline_history(data_dir: Path, kind: str = "concept") -> pl.DataFrame:
    """读取主线时序(全部 kind), 不存在返回空 DataFrame。"""
    p = mainline_path(data_dir)
    if not p.exists():
        return pl.DataFrame()
    try:
        df = pl.read_parquet(p)
    except (OSError, pl.exceptions.PolarsError) as e:
        logger.warning("load_mainline_history failed: %s", e, exc_info=True)
        return pl.DataFrame()
    if df.is_empty() or "kind" not in df.columns:
        return df
    return df.filter(pl.col("kind") == kind)


def compute_mainline_range(repo, data_dir: Path, start: date, end: date,
                           kind: str = "concept",
                           filter_cfg: dict | None = None,
                           exclude_st: bool | None = None) -> pl.DataFrame:
    """计算 [start, end] 每日主线排行(按 _SCORE_WEIGHTS 加权截面分)。

    filter_cfg: {"min_members", "max_members", "blacklist"}; None 时读用户偏好。
    宽基/风格标签(融资融券/沪深股通等数千成分)按成员数上限过滤,
    用户黑名单按名称过滤(不论大小)。修改配置后重算主线生效。
    exclude_st: 是否剔除风险警示(ST)股(按当前维表名称); None 时读用户偏好
    (默认剔除 — ST 是状态桶非题材, 主板 5% 便宜板时代曾系统性霸榜)。

    返回列: date, kind, member, limit_up_count, ge2_count, max_boards,
    boards_sum, rungs_filled, leader_symbol, score, rank。空数据返回空表。
    """
    if start > end:
        return pl.DataFrame()
    enriched_dir = repo.store.data_dir / "kline_daily_enriched"
    if not enriched_dir.exists():
        return pl.DataFrame()

    # _load_concept_map_df 恒返回 (map_df, count), 命中缓存不再返回裸 DataFrame (#186)
    map_df, _ = _load_concept_map_df(repo, kind)
    if map_df.is_empty():
        return pl.DataFrame()

    # 先统一实际聚合粒度再计成员数；旧三级路径可能合到同一二级，
    # 同一股票不能因多条细分路径被重复计入人数、涨停家数和梯队。
    if kind == "industry":
        map_df = map_df.with_columns(pl.col(kind).str.split("-").list.slice(0, _INDUSTRY_LEVEL).list.join("-"))
    map_df = map_df.unique(subset=["_sym_up", kind])

    cfg = _resolve_filter_config(filter_cfg)
    if cfg["min_members"] > 1 or cfg["max_members"] < 5000 or cfg["blacklist"]:
        # 映射同时保留完整代码和六位代码用于匹配，成员数不能把别名算成两只股票。
        member_counts = map_df.group_by(kind).agg(
            pl.col("_sym_up").str.replace(r"\.(SH|SZ|BJ)$", "").n_unique().alias("_members"),
        )
        member_counts = member_counts.filter(
            pl.col("_members").ge(cfg["min_members"])
            & pl.col("_members").le(cfg["max_members"])
            & ~pl.col(kind).is_in(sorted(cfg["blacklist"]))
        )
        allowed = member_counts.select(kind)
        map_df = map_df.join(allowed, on=kind, how="semi")
        if map_df.is_empty():
            return pl.DataFrame()

    files = _enriched_files_in_range(enriched_dir, start, end)
    if not files:
        return pl.DataFrame()
    limit_rows = guarded_collect(
        pl.scan_parquet(files)
        .select(["date", "symbol", "consecutive_limit_ups", "amount"])
        .filter(
            (pl.col("date") >= start) & (pl.col("date") <= end)
            & (pl.col("consecutive_limit_ups") >= 1)
        )
    )
    if limit_rows.is_empty():
        return pl.DataFrame()

    limit_rows = limit_rows.with_columns(pl.col("symbol").str.to_uppercase().alias("_sym_up"))

    # 剔除风险警示股: ST 板块的涨停生态(主板曾 5% 便宜板)不代表题材主线。
    if exclude_st is None:
        try:
            from app.services import preferences
            exclude_st = preferences.get_sentiment_exclude_st()
        except (OSError, UnicodeError, ValueError, TypeError, KeyError, AttributeError):
            logger.debug("主线风险警示过滤偏好读取失败", exc_info=True)
            exclude_st = True
    if exclude_st:
        st_syms = load_risk_warning_symbols(repo.store.data_dir)
        if st_syms:
            limit_rows = limit_rows.filter(~pl.col("_sym_up").is_in(sorted(st_syms)))

    joined = limit_rows.join(map_df, on="_sym_up", how="inner")
    if joined.is_empty():
        return pl.DataFrame()
    joined = joined.with_columns(pl.col(kind).alias("member"))

    agg = (
        joined.group_by(["date", "member"])
        .agg(
            pl.len().alias("limit_up_count"),
            (pl.col("consecutive_limit_ups") >= 2).sum().alias("ge2_count"),
            pl.col("consecutive_limit_ups").max().alias("max_boards"),
            pl.col("consecutive_limit_ups").sum().alias("boards_sum"),
            pl.col("consecutive_limit_ups")
              .filter(pl.col("consecutive_limit_ups") >= 2)
              .n_unique()
              .alias("rungs_filled"),
            pl.col("symbol")
              .sort_by(
                  pl.col("consecutive_limit_ups"), pl.col("amount"),
                  descending=[True, True],
              )
              .first()
              .alias("leader_symbol"),
        )
    )

    # 截面 rank 归一(0-1) → 加权主线分(0-100)。分母 max(n-1,1) 保证单概念日不除零。
    agg = agg.filter(pl.col("limit_up_count") >= _MIN_LIMIT_UP)
    norm_exprs = []
    for col in _SCORE_WEIGHTS:
        norm_exprs.append(
            ((pl.col(col).rank(method="average") - 1.0)
             / pl.max_horizontal(pl.len().over("date") - 1, 1)).over("date").alias(f"_{col}_r")
        )
    agg = agg.with_columns(norm_exprs)
    agg = agg.with_columns(
        (
            100.0 * sum(
                _SCORE_WEIGHTS[col] * pl.col(f"_{col}_r") for col in _SCORE_WEIGHTS
            )
        ).alias("score")
    )
    agg = agg.with_columns(
        pl.col("score").rank(method="ordinal", descending=True).over("date").alias("rank")
    )
    result = (
        agg.filter(pl.col("rank") <= _TOP_PER_DAY)
        .drop([f"_{col}_r" for col in _SCORE_WEIGHTS])
        .with_columns(pl.lit(kind).alias("kind"))
        .select([
            "date", "kind", "member", "limit_up_count", "ge2_count",
            "max_boards", "boards_sum", "rungs_filled", "leader_symbol",
            "score", "rank",
        ])
        .sort(["date", "rank"])
    )
    return result


def replace_mainline_range(data_dir: Path, start: date, end: date, kind: str, new_rows: pl.DataFrame) -> None:
    """历史修正按范围替换: 新结果为空时, 也要移除该范围旧主线。"""
    path = mainline_path(data_dir)
    old = pl.read_parquet(path) if path.exists() else pl.DataFrame()
    kept = old.filter(~((pl.col("kind") == kind) & pl.col("date").is_between(start, end))) if not old.is_empty() else old
    combined = pl.concat([kept, new_rows], how="diagonal_relaxed").sort(["date", "kind", "rank"])
    atomic_write_parquet(combined, path)


def upsert_mainline_history(data_dir: Path, new_rows: pl.DataFrame, *,
                           replace_range: tuple[date, date, str] | None = None) -> None:
    """按 (date, kind) 整日覆盖 upsert; schema 以 new_rows 为权威(同 regime 模式)。"""
    if replace_range is None and (new_rows.is_empty() or "date" not in new_rows.columns):
        return
    p = mainline_path(data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    old = pl.read_parquet(p) if p.exists() else pl.DataFrame()
    if replace_range is not None and not old.is_empty():
        start, end, kind = replace_range
        old = old.filter(~(pl.col("date").is_between(start, end) & (pl.col("kind") == kind)))
    if new_rows.is_empty():
        combined = old
    elif old.is_empty():
        combined = new_rows
    else:
        # 按 (date, kind) 整日覆盖: anti-join 掉本次重算的 (日, 维度) 组合
        kept = old.join(
            new_rows.select(["date", "kind"]).unique(),
            on=["date", "kind"],
            how="anti",
        )
        target_cols = new_rows.columns
        keep_exprs = [
            pl.col(c) if c in kept.columns else pl.lit(None).alias(c)
            for c in target_cols
        ]
        kept = kept.select(keep_exprs)
        combined = pl.concat([kept, new_rows.select(target_cols)], how="vertical_relaxed")
    if not combined.columns:
        return
    combined = combined.sort(["date", "kind", "rank"])
    atomic_write_parquet(combined, p)


def compute_mainline_incremental(repo, data_dir: Path, *, today: date | None = None,
                                 kind: str = "concept", refresh_today: bool = False,
                                 refresh_from: date | None = None) -> pl.DataFrame:
    """增量补算主线(供 daily_pipeline / 手动触发): 补 enriched 已有而主线缺失的日。"""
    today = today or cn_today()
    from app.services.regime_builder import enriched_date_set

    enriched_dates = enriched_date_set(repo)
    existing = load_mainline_history(data_dir, kind)
    existing_dates = set(existing["date"].to_list()) if not existing.is_empty() else set()
    missing = sorted(d for d in enriched_dates if d not in existing_dates and d <= today)
    if refresh_today and today in enriched_dates:
        missing = sorted(set(missing) | {today})
    if refresh_from is not None:
        missing = sorted(set(missing) | {day for day in enriched_dates if refresh_from <= day <= today})
    if not missing:
        return pl.DataFrame()
    logger.info("mainline incremental(%s): compute %d days", kind, len(missing))
    new_rows = compute_mainline_range(repo, data_dir, missing[0], missing[-1], kind=kind)
    # 历史修正后没有主线也是新结果，须原子移除区间内的旧主线。
    upsert_mainline_history(data_dir, new_rows,
                           replace_range=(missing[0], missing[-1], kind))
    return new_rows
