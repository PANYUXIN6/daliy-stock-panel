"""Screener 服务(§6.3)。

性能优化:
  - enriched parquet 仅存 14 列基础数据, 指标和信号即时计算
  - preset 策略: 从内存缓存或即时计算获取完整指标, ~10-50ms
  - custom SQL: DuckDB (用户传 SQL WHERE 字符串), ~10-50ms
"""
from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from app.indicators.pipeline import ENRICHED_COLUMNS_BY_CATEGORY
from app.market_time import cn_today
from app.parquet import scan_enriched_parquet
from app.services.snapshot_cache import SnapshotCache
from app.tickflow.read_scope import cached_market_only
from app.tickflow.repository import KlineRepository

logger = logging.getLogger(__name__)

# 常用指标 (MA5/10/20、BOLL(20)、量比等) 的近似最小暖机窗口。
# 用于没有精确回看需求的场景 (自定义 SQL 选股、盘后管道) 的数据充足性提示 (#303);
# 策略运行用 engine.required_history_bars 的精确值。
MIN_INDICATOR_WARMUP_DAYS = 30

# 回算保留供应商换手率及行情时间戳，供偏离窗口与盘中量比使用。
_HISTORY_INPUT_COLS = (
    "symbol", "date", "open", "high", "low", "close", "volume", "amount",
    "raw_close", "raw_high", "raw_low", "turnover_rate", "quote_ts",
)


# 已知盘面历史已耗尽（如次新股/无更早分区）的短窗口标的缓存，避免每 120s 或实时
# generation 刷新都因次新股行数 < lookback_days+1 架空 0ms repo 内存缓存。
_EXHAUSTED_LOCK = threading.RLock()
_EXHAUSTED_SHORT_SYMBOLS: OrderedDict[tuple, dict[str, int]] = OrderedDict()
_EXHAUSTED_MAX_ENTRIES = 32


def _enriched_dir_mtime(enriched_dir: Path) -> int | None:
    try:
        return enriched_dir.stat().st_mtime_ns
    except OSError:
        return None


def _filter_recent_ipo_symbols(
    short_counts: dict[str, int],
    instruments: pl.DataFrame | None,
    target_date: date,
    lookback_days: int,
) -> set[str]:
    """自然日上市不足 lookback_days + 1 天的次新股在磁盘上不可能有更多交易日。"""
    if not short_counts or instruments is None or instruments.is_empty() or "listing_date" not in instruments.columns:
        return set()
    from app.price_limits import parse_listing_date

    sub = instruments.filter(pl.col("symbol").is_in(list(short_counts))).select("symbol", "listing_date")
    recent: set[str] = set()
    min_days = lookback_days + 1
    for sym, raw_dt in sub.iter_rows():
        listed = parse_listing_date(raw_dt)
        if listed is not None and (target_date - listed).days < min_days:
            recent.add(str(sym))
    return recent


def _join_instruments(frame: pl.DataFrame, instruments: pl.DataFrame) -> pl.DataFrame:
    """保留行情已有名称与股本，仅用维表补足缺列和空名。"""
    if instruments.is_empty():
        return frame
    fields = [c for c in ("name", "total_shares", "float_shares")
              if c in instruments.columns and c not in frame.columns]
    fill_names = "name" in frame.columns and "name" in instruments.columns
    if fill_names:
        name = pl.col("name").cast(pl.String).str.strip_chars()
        missing = name.is_null() | name.is_in(["", "UNKNOWN", "N/A", "NONE"]) | (name == pl.col("symbol")) | name.str.contains(r"^\d+$")
        fill_names = frame.select(missing.any()).item()
    if not fields and not fill_names:
        return frame
    selection = [pl.col("symbol"), *(pl.col(c) for c in fields)]
    if fill_names:
        selection.append(pl.col("name").alias("_instrument_name"))
    joined = frame.join(instruments.select(selection), on="symbol", how="left")
    if fill_names:
        joined = joined.with_columns(
            pl.when(missing & pl.col("_instrument_name").is_not_null()).then(pl.col("_instrument_name"))
            .otherwise(pl.col("name")).alias("name")
        ).drop("_instrument_name")
    return joined


def enriched_history_days(data_dir, asset_type: str = "stock", as_of: date | None = None) -> int:
    """本地 enriched 在 as_of 及之前覆盖的交易日数 (#303)。

    按 date=* 分区目录名计数 (目录列举 O(天数)), 不读 parquet 内容 —
    只做数据充足性提示, 不进入指标计算路径。
    """
    from app.tickflow.repository import enriched_dirname

    root = Path(data_dir) / enriched_dirname(asset_type)
    if not root.exists():
        return 0
    days = [d.name[5:] for d in root.glob("date=*") if d.is_dir() and len(d.name) > 5]
    if as_of is not None:
        as_of_s = as_of.isoformat()
        days = [d for d in days if d <= as_of_s]
    return len(days)


# ── 进程级历史数据缓存 (避免 run_all 每次重新扫描 parquet + 计算指标) ──

_history_cache = SnapshotCache(ttl=120.0, maxsize=10)

# load_prior_consecutive 最多回看多少个已存在的日分区 (缺列时继续往前找的上限)
_PRIOR_PARTITION_SCAN = 10


@dataclass
class ScreenerResult:
    as_of: date
    strategy: str | None
    rows: list[dict] = field(default_factory=list)
    total: int = 0
    elapsed_ms: float = 0.0


class ScreenerService:
    def __init__(self, repo: KlineRepository, asset_type: str = "stock") -> None:
        self.repo = repo
        self.asset_type = asset_type
        from app.tickflow.repository import enriched_dirname
        self._enriched_dirname = enriched_dirname(asset_type)

    @staticmethod
    def clear_history_cache() -> None:
        """清空进程级 _history_cache (TTL 缓存)。

        清除数据后调用, 避免内存里的旧历史窗口残留导致策略/看板仍命中旧数据。
        """
        _history_cache.clear()

    def _assert_integrity(self, end: date, *, enriched_only=False) -> None:
        from app.services.daily_health import assert_usable

        root = getattr(getattr(self.repo, "store", None), "data_dir", None)
        if root is not None:
            assert_usable(root, self.asset_type, end=end, enriched_only=enriched_only)

    def _load_enriched_for_date(self, target_date: date, *, required_bars: int | None = None) -> pl.DataFrame:
        """从 enriched parquet 读取指定日期的基础数据并即时计算完整指标+信号。

        enriched parquet 仅存 14 列。读取后需要即时计算 ma/ema/macd/kdj/rsi/boll/momentum/signal 等列。
        对于最新日, 优先使用内存缓存 (已包含完整指标)。
        required_bars 指定历史计算所需的逐股交易记录数（含目标日），避免长期停牌
        跨越固定自然日暖机窗口；补读与缓存复用现有历史加载器。
        """
        self._assert_integrity(target_date, enriched_only=True)
        # 优先使用 repo 最新日缓存
        cache, cache_date = self.repo.get_enriched_latest_asset(self.asset_type, end=target_date)
        if cache is not None and not cache.is_empty() and cache_date == target_date:
            df = cache
            if self.asset_type == "stock" and target_date < cn_today() and "quote_ts" in df.columns:
                df = df.with_columns(
                    pl.when(pl.col("quote_ts").is_null()).then(col)
                    for col in ENRICHED_COLUMNS_BY_CATEGORY["deviation"] if col in df.columns
                )
            return _join_instruments(df, self.repo.get_instruments_asset(self.asset_type))

        if required_bars is not None:
            if required_bars < 1:
                raise ValueError("required_bars 必须大于零")
            history = self._load_enriched_history(target_date, required_bars - 1)
            return history.filter(pl.col("date") == target_date) if not history.is_empty() else history

        # 尝试从 repo 级预计算历史缓存中提取目标日期 (仅 stock: 该缓存为股票专用)
        if self.asset_type == "stock":
            cached_hist = self.repo.get_enriched_history(target_date, 1)
            if cached_hist is not None and not cached_hist.is_empty() and "date" in cached_hist.columns:
                df = cached_hist.filter(pl.col("date") == target_date)
                if not df.is_empty():
                    logger.debug("_load_enriched_for_date: repo history cache for %s", target_date)
                    return _join_instruments(df, self.repo.get_instruments_asset(self.asset_type))

        # 历史日期: 从 parquet 读取 14 列, 即时计算指标 (慢路径)
        enriched_dir = self.repo.store.data_dir / self._enriched_dirname
        ds = target_date.isoformat()
        target_parquet = enriched_dir / f"date={ds}" / "part.parquet"

        if not target_parquet.exists():
            return pl.DataFrame()

        if cached_market_only.get():
            raise ValueError("全市场指标缓存尚未就绪，请稍后查询。")
        try:
            df = pl.read_parquet(target_parquet)
        except Exception as e:  # noqa: BLE001
            logger.warning("load_enriched_for_date failed: %s", e)
            return pl.DataFrame()

        if df.is_empty():
            return df

        # 即时计算指标: 需要加载历史窗口作 warmup
        df_full = self._compute_enriched_full(df, target_date)
        return df_full

    def load_prior_consecutive(self, as_of: date, consec_col: str) -> pl.DataFrame:
        """窄读: 仅取前一交易日的 [symbol, consec_col] 两列 (谓词下推到单日 parquet)。

        consecutive_limit_ups / consecutive_limit_downs 是 enriched 的存储列,
        可直接从 parquet 读取, 无需 _load_enriched_for_date 的全量指标重算
        (历史日期该慢路径最坏会触发 9 次全市场 compute_enriched_full)。

        由近到远取 as_of 之前已存在的日分区 (即前一交易日), 读取其
        symbol + consec_col。存储列的值与重算值逐位一致 (连板计数为 run-length,
        150 天 warmup 完全覆盖 A 股最长连板, 二者相等)。

        返回列: symbol, prev_consec。找不到前一交易日时返回空 DataFrame。
        """
        enriched_dir = self.repo.store.data_dir / self._enriched_dirname
        for candidate in self._prior_partition_dates(as_of, _PRIOR_PARTITION_SCAN):
            target_parquet = enriched_dir / f"date={candidate.isoformat()}" / "part.parquet"
            if not target_parquet.exists():
                continue
            try:
                lf = pl.scan_parquet(target_parquet)
                cols = lf.collect_schema().names()
            except Exception as e:  # noqa: BLE001
                logger.warning("load_prior_consecutive scan failed for %s: %s", candidate, e)
                return pl.DataFrame()
            # 存储列理论上必含 consec_col; 若该分区缺列则继续向前找 (与旧循环一致)
            if "symbol" not in cols or consec_col not in cols:
                continue
            try:
                return lf.select(
                    "symbol",
                    pl.col(consec_col).alias("prev_consec"),
                ).collect()
            except Exception as e:  # noqa: BLE001
                logger.warning("load_prior_consecutive read failed for %s: %s", candidate, e)
                return pl.DataFrame()
        return pl.DataFrame()

    def _prior_partition_dates(self, as_of: date, limit: int) -> list[date]:
        """enriched 目录里早于 as_of 的分区日期, 由近到远最多 limit 个。

        枚举分区目录而不是按自然日回看固定天数: 春节长假连着调休周末,
        相邻两个交易日能隔 10~11 个自然日 (如 2024-02-08 → 2024-02-19),
        固定窗口会整段落空。与 auction_benchmark._prev_trading_day
        「本地日K分区日期 = 已知交易日集合」同口径。
        """
        enriched_dir = self.repo.store.data_dir / self._enriched_dirname
        days: list[date] = []
        try:
            entries = list(enriched_dir.iterdir())
        except OSError:
            return []
        for part in entries:
            if not part.name.startswith("date="):
                continue
            try:
                day = date.fromisoformat(part.name[5:])
            except ValueError:
                continue
            if day < as_of:
                days.append(day)
        days.sort(reverse=True)
        return days[:limit]

    def _compute_enriched_full(self, df_target: pl.DataFrame, target_date: date) -> pl.DataFrame:
        """从 14 列基础数据即时计算完整 enriched (含全部指标和信号)。

        读取历史数据作为指标计算的 warmup, 计算完成后只返回目标日期的行。
        """
        from app.indicators.pipeline import (
            attach_deviation_columns,
            compute_indicators,
            compute_limit_signals,
            compute_signals,
        )

        # 加载 warmup 历史 (目标日期前 ~120 天)
        enriched_dir = self.repo.store.data_dir / self._enriched_dirname
        start = target_date - timedelta(days=150)
        try:
            lf = (
                scan_enriched_parquet(str(enriched_dir / "**" / "*.parquet"))
                .filter(
                    (pl.col("date") >= start)
                    & (pl.col("date") <= target_date)
                )
                .sort(["symbol", "date"])
            )
            df_hist = lf.select(_HISTORY_INPUT_COLS).collect()
        except Exception as e:  # noqa: BLE001
            logger.warning("warmup history load failed: %s", e)
            df_hist = df_target

        if df_hist.is_empty():
            df_hist = df_target

        # 计算指标
        df_full = compute_indicators(df_hist)
        instruments = self.repo.get_instruments_asset(self.asset_type)
        if self.asset_type == "stock":
            df_full = attach_deviation_columns(df_full, self.repo.store.data_dir, instruments)
        df_full = compute_signals(df_full)

        # 计算涨跌停信号 (需要 instruments; 涨停为股票专有, ETF 跳过)
        if self.asset_type == "stock" and instruments is not None and not instruments.is_empty():
            df_full = compute_limit_signals(
                df_full,
                instruments,
                historical_shares=self.repo.get_historical_shares(),
            )

        # 只保留目标日期
        df_result = df_full.filter(pl.col("date") == target_date)

        return _join_instruments(df_result, instruments)

    def _load_enriched_history(self, target_date: date, lookback_days: int) -> pl.DataFrame:
        """读取目标日期之前的基础行情数据, 供历史窗口策略使用。

        优先从 repo 内存缓存获取 (启动时已预计算), 命中时 0ms。
        缓存 miss 时走 scan_parquet + compute_indicators 慢路径。
        """
        self._assert_integrity(target_date, enriched_only=True)
        # 优先级 1: repo 级预计算缓存 (启动时 _refresh_enriched 已计算完整历史; 仅 stock)
        t0 = time.perf_counter()
        cached = None
        short_symbols = []
        exhausted_key = None
        store = getattr(self.repo, "store", None)
        if self.asset_type == "stock":
            cached = self.repo.get_enriched_history(target_date, lookback_days)
            if cached is not None and not cached.is_empty():
                short_df = (
                    cached.group_by("symbol").len()
                    .filter(pl.col("len") < lookback_days + 1)
                )
                short_counts = {str(sym): int(cnt) for sym, cnt in short_df.iter_rows()}
                # JOIN instruments (repo 缓存不含 name 等列)
                instruments = self.repo.get_instruments_asset(self.asset_type)
                if instruments is not None and not instruments.is_empty() and "name" not in cached.columns:
                    inst_cols = [c for c in ["symbol", "name", "total_shares", "float_shares"]
                                 if c in instruments.columns]
                    cached = cached.join(instruments.select(inst_cols), on="symbol", how="left")
                if short_counts:
                    recent_ipos = _filter_recent_ipo_symbols(short_counts, instruments, target_date, lookback_days)
                    known_exhausted: dict[str, int] = {}
                    if store is not None:
                        exhausted_key = (
                            str(store.data_dir.resolve()),
                            self.asset_type,
                            target_date,
                            lookback_days,
                            _enriched_dir_mtime(store.data_dir / self._enriched_dirname),
                        )
                        with _EXHAUSTED_LOCK:
                            known_exhausted = _EXHAUSTED_SHORT_SYMBOLS.get(exhausted_key, {})
                    short_symbols = [
                        sym for sym, cnt in short_counts.items()
                        if sym not in recent_ipos and cnt < known_exhausted.get(sym, lookback_days + 1)
                    ]
                if not short_symbols:
                    elapsed = (time.perf_counter() - t0) * 1000
                    logger.info("_load_enriched_history(%s, %d): repo cache hit, %.1fms, %d rows",
                                target_date, lookback_days, elapsed, len(cached))
                    return cached

        generation_fn = getattr(self.repo, "get_matrix_data_generation", None)
        generation = generation_fn(self.asset_type) if callable(generation_fn) else None
        cache_key = (str(self.repo.store.data_dir.resolve()), self.asset_type, target_date, lookback_days, generation)
        if cached_market_only.get():
            history = _history_cache.get_cached(cache_key)
            if history is None:
                raise ValueError("全市场历史指标缓存尚未就绪，请稍后查询。")
            return history
        return _history_cache.get_or_compute(
            cache_key, lambda: self._compute_history(target_date, lookback_days, cached, short_symbols, exhausted_key),
            cache_if=lambda frame: not frame.is_empty() and frame is not cached,
        )

    def _compute_history(self, target_date, lookback_days, cached, short_symbols, exhausted_key=None):
        t0 = time.perf_counter()
        # 优先级 3: scan_parquet + compute_indicators (慢路径, ~5s)
        logger.warning("_load_enriched_history cache miss, computing indicators (%s, %d)...",
                       target_date, lookback_days)
        from app.indicators.pipeline import (
            attach_deviation_columns,
            compute_indicators,
            compute_limit_signals,
            compute_signals,
        )

        warmup = 60
        # 叠加条件可引用长周期因子及前 N 日值；180 自然日上限会截断其暖机。
        start = target_date - timedelta(days=(lookback_days + warmup) * 2)

        enriched_dir = self.repo.store.data_dir / self._enriched_dirname
        try:
            lf = scan_enriched_parquet(str(enriched_dir / "**" / "*.parquet"))
            lf = lf.filter(pl.col("date") <= target_date).select(_HISTORY_INPUT_COLS)
            if cached is not None and not cached.is_empty():
                # 只补缺行标的，普通缓存命中不扫描磁盘；新股耗尽历史后沿用 TTL 缓存。
                df_hist = (
                    lf.filter(pl.col("symbol").is_in(short_symbols))
                    .sort(["symbol", "date"])
                    .group_by("symbol", maintain_order=True).tail(lookback_days + warmup + 1)
                    .collect()
                )
                # 同日内存行情可能新于落盘行；补历史时仍以缓存已有的行情为准。
                cached_rows = cached.filter(pl.col("symbol").is_in(short_symbols)).select(
                    [col for col in _HISTORY_INPUT_COLS if col in cached.columns],
                )
                df_hist = (
                    pl.concat([df_hist, cached_rows], how="diagonal_relaxed")
                    .unique(subset=["symbol", "date"], keep="last")
                    .sort(["symbol", "date"])
                    .group_by("symbol", maintain_order=True).tail(lookback_days + warmup + 1)
                )
                if exhausted_key is not None and short_symbols:
                    actual_counts = {
                        str(sym): int(cnt)
                        for sym, cnt in df_hist.group_by("symbol").len().iter_rows()
                    }
                    newly_exhausted = {
                        sym: actual_counts.get(sym, 0)
                        for sym in short_symbols
                        if actual_counts.get(sym, 0) < lookback_days + 1
                    }
                    if newly_exhausted:
                        with _EXHAUSTED_LOCK:
                            existing_map = dict(_EXHAUSTED_SHORT_SYMBOLS.get(exhausted_key, {}))
                            existing_map.update(newly_exhausted)
                            _EXHAUSTED_SHORT_SYMBOLS[exhausted_key] = existing_map
                            _EXHAUSTED_SHORT_SYMBOLS.move_to_end(exhausted_key)
                            while len(_EXHAUSTED_SHORT_SYMBOLS) > _EXHAUSTED_MAX_ENTRIES:
                                _EXHAUSTED_SHORT_SYMBOLS.popitem(last=False)
            else:
                df_hist = lf.filter(pl.col("date") >= start).sort(["symbol", "date"]).collect()
                short_symbols = (
                    df_hist.group_by("symbol").len()
                    .filter(pl.col("len") < lookback_days + warmup + 1)["symbol"].to_list()
                ) if not df_hist.is_empty() else []
                if short_symbols:
                    # 停牌可能跨越自然日读取边界；只为缺行标的读取有界交易行（含暖机）。
                    prior = (
                        lf.filter(pl.col("symbol").is_in(short_symbols))
                        .sort(["symbol", "date"])
                        .group_by("symbol", maintain_order=True).tail(lookback_days + warmup + 1)
                        .collect()
                    )
                    df_hist = pl.concat([
                        df_hist.filter(~pl.col("symbol").is_in(short_symbols)), prior,
                    ]).sort(["symbol", "date"])
        except Exception as e:  # noqa: BLE001
            logger.warning("load_enriched_history failed: %s", e)
            return cached if cached is not None else pl.DataFrame()

        if df_hist.is_empty():
            return cached if cached is not None else pl.DataFrame()

        df_full = compute_indicators(df_hist)
        instruments = self.repo.get_instruments_asset(self.asset_type)
        if self.asset_type == "stock":
            df_full = attach_deviation_columns(df_full, self.repo.store.data_dir, instruments)
        df_full = compute_signals(df_full)

        if self.asset_type == "stock" and instruments is not None and not instruments.is_empty():
            df_full = compute_limit_signals(
                df_full,
                instruments,
                historical_shares=self.repo.get_historical_shares(),
            )

        if instruments is not None and not instruments.is_empty():
            inst_cols = [c for c in ["symbol", "name", "total_shares", "float_shares"] if c in instruments.columns]
            if "name" not in df_full.columns:
                df_full = df_full.join(instruments.select(inst_cols), on="symbol", how="left")

        if cached is not None and not cached.is_empty():
            df_full = pl.concat([
                cached.filter(~pl.col("symbol").is_in(short_symbols)), df_full,
            ], how="diagonal_relaxed")

        # 各标的独立裁掉暖机行，返回大小只随标的数和所需偏移增长。
        df_full = (
            df_full.sort(["symbol", "date"])
            .group_by("symbol", maintain_order=True).tail(lookback_days + 1)
        )

        elapsed = (time.perf_counter() - t0) * 1000
        logger.info("_load_enriched_history(%s, %d): computed in %.1fms, %d rows",
                    target_date, lookback_days, elapsed, len(df_full))

        return df_full

    def run(
        self,
        as_of: date,
        conditions: list[str],
        order_by: str | None = None,
        limit: int = 30,
        pool: list[str] | None = None,
    ) -> ScreenerResult:
        """自定义 SQL 条件选股。

        先通过 Polars 即时计算完整指标, 再用 DuckDB 做 SQL WHERE 过滤。
        kline_enriched DuckDB 视图只有 14 列, 不能直接用于指标过滤。
        """
        self._assert_integrity(as_of)
        t0 = time.perf_counter()

        if not conditions:
            return ScreenerResult(as_of=as_of, strategy=None)

        # 从即时计算获取完整 enriched 数据
        df = self._load_enriched_for_date(as_of)
        if df.is_empty():
            return ScreenerResult(as_of=as_of, strategy=None)

        # Pool 过滤
        if pool:
            df = df.filter(pl.col("symbol").is_in(pool))

        # 用 DuckDB 做 SQL 过滤 (注册临时视图)
        # 用独立的 :memory: 连接 (而非复用 repo 共享连接的 cursor): conditions 是用户
        # 传入的 SQL 片段, 隔离连接下注入至多能碰 read_csv/read_parquet 文件; 若复用共享
        # 连接则会把 app 已注册的真实业务表也暴露给注入, 扩大攻击面。隔离连接创建开销极低。
        # 再关闭 external_access, 让注入的文件读写函数 (read_parquet/COPY 等) 直接报错,
        # 视图数据仍通过 con.register 注入, 不受该开关影响 (#224)。
        con = None
        try:
            import duckdb
            con = duckdb.connect(
                database=":memory:", config={"enable_external_access": False}
            )
            con.register("enriched", df.to_arrow())
            where = " AND ".join(f"({c})" for c in conditions)
            sql = f"SELECT * FROM enriched WHERE {where}"
            if order_by:
                sql += f" ORDER BY {order_by}"
            if limit:
                sql += f" LIMIT {limit}"
            df_result = con.execute(sql).pl()
        except Exception as e:  # noqa: BLE001
            logger.warning("screener SQL query failed: %s", e)
            df_result = pl.DataFrame()
        finally:
            if con is not None:
                with suppress(Exception):
                    con.close()

        rows = df_result.to_dicts() if not df_result.is_empty() else []
        elapsed = (time.perf_counter() - t0) * 1000

        return ScreenerResult(
            as_of=as_of,
            strategy=None,
            rows=rows,
            total=len(rows),
            elapsed_ms=elapsed,
        )

    def build_strategy_context(
        self,
        engine,
        as_of: date,
        strategy_ids: list[str],
        *,
        timeframe: str = "1d",
        params_map: dict[str, dict] | None = None,
        overrides_map: dict[str, dict] | None = None,
        current: pl.DataFrame | None = None,
        market=None,
        cache_key: str | None = None,
        prepare_financials: bool = False,
        fetch_missing_financials: bool = True,
        pool: list[str] | None = None,
    ):
        """按调用方要求装配标准策略数据上下文，不解释策略公式。"""
        self._assert_integrity(as_of)
        from app.strategy.engine import StrategyDataContext

        if current is None:
            current = self._load_enriched_for_date(as_of)
        financial_names = set()
        earnings_prices = None
        allow_fetch = fetch_missing_financials
        if prepare_financials and self.asset_type == "stock" and timeframe == "1d":
            from app.services.auth import AuthError, require_current_session
            from app.services.earnings_breakout import EarningsPriceSnapshot
            from app.services.financial_demand import prepare_strategies
            from app.services.user_context import current_user

            owner = current_user(required=False)
            if allow_fetch and owner is not None:
                if owner.session_token:
                    allow_fetch = require_current_session()["role"] == "admin"
                else:
                    allow_fetch = owner.role == "admin"

            def _require_admin_write():
                user = require_current_session()
                if user["role"] != "admin":
                    raise AuthError("此操作仅限管理员", 403, "ADMIN_REQUIRED")
                return user

            earnings_prices = EarningsPriceSnapshot()
            inputs = current.filter(pl.col("symbol").is_in(pool)) if pool and not current.is_empty() else current
            financial_names = prepare_strategies(
                self.repo, engine, strategy_ids, inputs, as_of, overrides_map=overrides_map,
                params_map=params_map,
                before_write=_require_admin_write,
                price_snapshot=earnings_prices,
                allow_fetch=allow_fetch,
            )
        if timeframe == "1m":
            # 分钟策略数据源是本地当日分钟K分区 (单分区文件直读), 与日线
            # enriched 历史窗口无关, 不走 required_history_bars 日线路径。
            history = self._load_minute_history(as_of, current)
            # 策略声明 META["daily_history_bars"] 时额外装配日线 enriched 窗口,
            # 供分钟策略叠加日线维度条件 (如 N 日内涨停过)。
            daily_history = None
            if engine is not None:
                daily_bars = engine.minute_daily_history_bars(strategy_ids)
                if daily_bars > 0:
                    daily_history = self._load_enriched_history(as_of, daily_bars)
            return StrategyDataContext(
                asset_type=self.asset_type,
                timeframe=timeframe,
                as_of=as_of,
                current=current,
                history=history,
                daily_history=daily_history,
                market=None,
                cache_key=cache_key,
            )
        history_bars = engine.required_history_bars(
            strategy_ids,
            params_map=params_map,
            overrides_map=overrides_map,
        )
        history = None
        if history_bars > 1:
            history = self._load_enriched_history(as_of, history_bars)
            # 历史缓存可能尚未包含最新日K；当前快照是本次筛选的同日行情依据。
            if not current.is_empty() and "date" in current.columns:
                latest = current.filter(pl.col("date") == as_of)
                if not latest.is_empty():
                    history = pl.concat([
                        history.join(latest.select("symbol", "date"),
                                     on=["symbol", "date"], how="anti") if not history.is_empty() else history,
                        latest,
                    ], how="diagonal_relaxed").sort(["symbol", "date"])
        if financial_names:
            from app.factors.fundamentals import (
                attach_fundamental_factors,
                load_fundamental_snapshot,
            )
            snapshot = load_fundamental_snapshot(self.repo.store.data_dir)
            current = attach_fundamental_factors(current, snapshot, financial_names)
            if history is not None and not history.is_empty():
                history = attach_fundamental_factors(history, snapshot, financial_names)
        return StrategyDataContext(
            asset_type=self.asset_type,
            timeframe=timeframe,
            as_of=as_of,
            current=current,
            history=history,
            market=market,
            cache_key=cache_key,
            earnings_prices=earnings_prices,
            local_financial_factors=frozenset(financial_names) if not allow_fetch else frozenset(),
        )

    def _load_minute_history(self, as_of: date, current: pl.DataFrame | None) -> pl.DataFrame:
        """分钟策略数据源: 优先 as_of 当日分钟分区, 缺失时回退全市场最近分区。

        只按日期直读单个分区文件 (get_minute_by_dates), 与全量 glob 扫描解耦,
        内存只随当日分区大小 (~67万行) 走。标的池限定为 enriched 快照 universe;
        分区与快照的日期差是允许的 (分钟分区可能比 enriched 更新, 行自带时间戳)。
        """
        if self.asset_type != "stock":
            raise ValueError("分钟策略当前仅支持 A 股")
        symbols: list[str] = []
        if current is not None and not current.is_empty():
            symbols = current["symbol"].cast(pl.Utf8).unique().to_list()
        if not symbols:
            return pl.DataFrame()
        df = self.repo.get_minute_by_dates(symbols, [as_of])
        if df.is_empty():
            fallback = self.repo.latest_minute_date_global()
            if fallback is None:
                raise ValueError(
                    "无分钟K数据 — 请先在 数据→分钟K 完成同步, 或开启盘中增量刷新"
                )
            if fallback != as_of:
                df = self.repo.get_minute_by_dates(symbols, [fallback])
        return df

    def latest_date(self) -> date | None:
        if self.asset_type != "stock":
            _, d = self.repo.get_enriched_latest_asset(self.asset_type)
            return d
        d = self.repo.enriched_latest_date()
        if d:
            return d
        # 回退 DuckDB
        try:
            res = self.repo.execute_one(
                "SELECT max(date) FROM kline_enriched",
            )
            if res and res[0]:
                d = res[0]
                return d if isinstance(d, date) else date.fromisoformat(str(d))
        except Exception:  # noqa: BLE001
            return None
        return None

    def coverage_warnings(self, as_of: date, *, required_bars: int | None = None) -> list[str]:
        """数据充足性提示 (#303): enriched 覆盖不足时返回用户可读警告, 充足返回 []。

        空库首跑只拉到 1 个交易日时, 均线/动量/量比等指标暖机不足, 选股会静默
        全 0 — 这里把"数据不够"显式说出来。required_bars 缺省用通用暖机窗口
        (自定义 SQL 选股); 策略运行传 engine.required_history_bars 的精确值。
        available 为 0 时 enriched 为空, 上层 latest_date 已 400, 不重复提示。
        """
        available = enriched_history_days(self.repo.store.data_dir, self.asset_type, as_of)
        if available == 0:
            return []
        need = required_bars if required_bars and required_bars > 0 else MIN_INDICATOR_WARMUP_DAYS
        if available >= need:
            return []
        return [
            f"本地数据仅覆盖 {available} 个交易日, 低于本次计算所需约 {need} 天暖机窗口 — "
            "指标可能失真或全部落空 (选股 0 命中)。建议先全量回填日K并重算指标 "
            "(数据页「日K批量同步」, 符号需带交易所后缀)"
        ]
