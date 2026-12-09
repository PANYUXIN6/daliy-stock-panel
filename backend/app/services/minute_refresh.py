"""盘中分钟K增量落盘服务 (全量分钟能力, 按能力路由)。

两段式拉取 (见 feat/minute-strategy 方案):
- 全天修复轮: 全市场日内分时批量并发脉冲一次拉当日全部分钟K — 冷启动
  (如 10 点才开服务, 补 9:30 起缺口) / 覆盖滞后超阈值 / 连续空轮自愈时触发。
- 稳态增量轮: 传标的池/universe 单请求返回全市场每只最新 3 根, 靠
  _write_minute_partition 的 unique(symbol,datetime) 幂等合并滚出全天。

单轮合并写入当日 kline_minute 分区, 供分钟策略 (minute_filter) 读到新鲜数据。

数据源路由 (像其他能力一样可接入):
- 生效源由偏好 full_minute_data_provider 决定 (设置 → 数据源 → 全量分钟):
  TickFlow (Expert 档, intraday.batch + intraday.universe) 或声明 full_minute
  数据集的插件/自定义源。
- 自定义源契约 (docs/plugin-development.md): get_intraday_batch(symbols) 修复轮
  (未实现自动回退 get_minute 当日窗口); get_intraday_latest(count) 稳态增量
  (可选, 未实现自动降级为仅修复轮并放慢节奏至 >=60s)。
- 能力门控 Cap.INTRADAY_UNIVERSE: TickFlow 按档位探测, 自定义源声明数据集且
  被路由时由 policy._augment_custom_sources 补授 — 门控口径对两类源统一。

设计约束:
- 修复轮并发脉冲: TickFlow 路径全市场按 batch_size 分块 (5546/200 = 28 块)
  一次打出。任何 60s 滑动窗口至多一个脉冲 (28 < 48 安全 rpm); 单块失败不拖垮
  整轮, 失败块单独重试一次 (见 fetch_intraday_full_market_burst)。自定义源
  由 provider 自管批量与限速 (rpm 配置/内部并发), 服务不代限。
- 稳态轮单请求: 无脉冲并发, 间隔可低至 3s; 实际节奏 = max(间隔, 单轮完成),
  服务端响应 ~5s 时自动退化为响应节奏, 不会重叠请求。
- 固定节奏: 默认 6s 一轮 (clamp [3, 300]), 不补跑 (missed 轮次直接跳过);
  仅修复轮的自定义源下限抬到 60s (全天批量打不住 6s 节奏)。
- 仅连续竞价时段运行 (9:30-11:30 / 13:00-15:00), 午休/收盘自动暂停与恢复;
  午休后恢复因覆盖滞后会多跑一次修复轮, 幂等无害。
- 不与其他分钟能力冲突: 与 盘后分钟同步 (kline.minute.batch) / 分时监控路径
  分属不同限流池; 落盘走 _write_minute_partition 的 unique(symbol,datetime)
  合并, 与盘后同步写同一分区安全幂等。

分层: 本模块只做调度/落盘/状态; 取数全部经 kline_sync 边界层
(TickFlow: fetch_intraday_full_market_burst / fetch_intraday_universe_increment;
自定义: fetch_intraday_custom_batch / fetch_intraday_custom_latest),
保持插件化边界不泄漏。
"""
from __future__ import annotations

import contextlib
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import polars as pl
import pyarrow.parquet as pq

from app.market_time import cn_now, cn_today, in_continuous_session
from app.services import preferences

logger = logging.getLogger(__name__)

# 轮询间隔允许范围 (秒): 稳态轮单请求无并发脉冲, 下限 3s;
# 上限 120s — universe 端点每标的只回最新 3 根, 间隔超过 3 分钟必留缺口,
# 每轮都会触发修复轮, 稳态设计失效, 故不允许配到 120s 以上。
REFRESH_INTERVAL_MIN = 3
REFRESH_INTERVAL_MAX = 120
# 等待步长 (秒): 循环小步睡眠, 便于快速停止与偏好热生效。
_LOOP_STEP_S = 2.0
# 当日覆盖滞后超过该分钟数 (≈ universe 单请求 3 根余量) → 触发全天修复轮。
_REPAIR_LAG_MINUTES = 3.0
# 连续空轮达到该次数 → 强制全天修复轮 (自愈 universe 端点持续异常)。
_EMPTY_ROUNDS_TO_REPAIR = 2
# 仅修复轮的自定义源 (无 get_intraday_latest 廉价增量): 全天批量节奏下限,
# 6s 一轮全市场拉取会把绝大多数源打爆。
_REPAIR_ONLY_MIN_INTERVAL_S = 60


@dataclass
class _RefreshState:
    """服务运行状态 (status() 的内存镜像, 循环线程内更新)。"""

    rounds: int = 0
    last_round_at: float | None = None      # epoch 秒
    last_round_ms: float | None = None      # 单轮耗时
    last_rows: int = 0                      # 上轮写入行数 (合并后)
    last_symbols: int = 0                   # 上轮覆盖标的数
    last_requests: int = 0                  # 上轮请求数 (增量恒 1, 修复=分块数+重试)
    last_mode: str | None = None            # 上轮模式: "increment" / "full"
    last_error: str | None = None
    next_round_at: float | None = None      # epoch 秒
    extra: dict[str, Any] = field(default_factory=dict)


class MinuteRefreshService:
    """盘中分钟增量刷新: 单实例挂 app.state.minute_refresh, 后台守护线程。"""

    def __init__(self, repo) -> None:
        self._repo = repo
        self._app_state: Any | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._state = _RefreshState()
        self._round_lock = threading.Lock()  # 同时只允许一轮 (手动触发与定时轮互斥)
        self._empty_rounds = 0               # 连续空轮计数 (escalate 到全天修复)
        # 普通单股分钟与全量分钟共用分区，文件最新时间不能证明已回补全市场历史。
        # 每个进程、交易日和生效源先成功执行一次全天修复，再允许稳态增量。
        self._full_round_key: tuple[date, str] | None = None
        self._last_full_round_at: float | None = None
        # (part_path, mtime_ns, size, max_dt) 缓存，避免每 6s 解压 133 万行 Parquet
        self._coverage_max_cache: tuple[str, int, int, datetime | None] | None = None

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def set_repo(self, repo) -> None:
        self._repo = repo

    def set_app_state(self, app_state: Any) -> None:
        self._app_state = app_state

    def start(self) -> bool:
        """启动后台线程 (幂等)。开关/时段/能力判断都在循环内每轮做, 热生效。"""
        if self._thread is not None and self._thread.is_alive():
            return True
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="minute-refresh", daemon=True,
        )
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()

    # ------------------------------------------------------------------
    # 门控
    # ------------------------------------------------------------------

    def capability_ok(self) -> bool:
        """Cap.INTRADAY_UNIVERSE (全量分钟) 存在。能力探测结果缓存在 app.state。

        门控挂在稳态增量的主能力上; TickFlow 路径全天修复轮用的 intraday.batch
        与其同属 Expert 档 (tiers.yaml), 两者必然同时持有。自定义源声明
        full_minute 数据集且被路由时, 由 policy._augment_custom_sources 补授
        同一能力键 — 门控口径对两类源统一。
        """
        capset = getattr(self._app_state, "capabilities", None) if self._app_state else None
        if capset is None:
            return False
        try:
            from app.tickflow.capabilities import Cap

            return capset.has(Cap.INTRADAY_UNIVERSE)
        except Exception:  # noqa: BLE001 — 能力检测异常保持关闭门控，禁止执行本轮采集
            logger.debug("全量分钟能力检测失败", exc_info=True)
            return False

    def active_provider(self) -> str:
        """全量分钟生效源名 ("tickflow" 或自定义源名, 偏好 full_minute_data_provider)。"""
        try:
            return preferences.get_full_minute_data_provider()
        except Exception:  # noqa: BLE001 — 偏好文件异常按 TickFlow 处理
            return "tickflow"

    def _resolve_custom(self) -> tuple[object | None, str]:
        """解析自定义源。返回 (provider_or_None, effective_name):

        - 偏好 tickflow / 源未声明 full_minute 数据集 / 解析异常 → (None, "tickflow")
          (与 minute 数据集同纪律: 静默降级 TickFlow, 能力门控决定能否真正运行)
        - 成功 → (provider, name)
        """
        from app.services import kline_sync

        name = self.active_provider()
        if name == "tickflow":
            return (None, "tickflow")
        provider, use_tickflow, err = kline_sync._resolve_full_minute_provider(name)
        if use_tickflow:
            if err is not None:
                logger.warning(
                    "full_minute provider %s 解析失败, 本轮降级 TickFlow: %s", name, err,
                )
            return (None, "tickflow")
        return (provider, name)

    def _custom_supports_increment(self, provider: object) -> bool:
        """自定义源是否实现 get_intraday_latest (稳态增量); 否则仅修复轮。"""
        return callable(getattr(provider, "get_intraday_latest", None))

    def repair_only(self) -> bool:
        """当前生效源只能全天修复轮 (无廉价增量端点) — 节奏下限抬到 60s。"""
        provider, _name = self._resolve_custom()
        return provider is not None and not self._custom_supports_increment(provider)

    def _effective_interval(self) -> int:
        """本轮间隔: 偏好值; 仅修复轮的自定义源下限 60s (全天批量打不住 6s 节奏)。"""
        interval = preferences.get_minute_refresh_interval()
        if self.repair_only():
            return max(interval, _REPAIR_ONLY_MIN_INTERVAL_S)
        return interval

    def _gate_reason(self) -> str | None:
        """返回本轮不执行的原因 (None = 放行)。"""
        if not preferences.get_minute_refresh_enabled():
            return "disabled"
        if not self.capability_ok():
            return "capability"
        if not in_continuous_session():
            return "outside_trading_hours"
        # 仅在本地日历确认的交易日采集。
        # 日历未覆盖 (None) 或确认休市时停止本轮。
        from app.services import trading_day

        if trading_day.is_trading_day() is not True:
            return "holiday"
        return None

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                reason = self._gate_reason()
                if reason is None:
                    interval = self._effective_interval()
                    started = time.time()
                    self._run_round()
                    # 固定节奏: 下一轮 = max(本轮起点+间隔, 本轮完成), 不补跑
                    finish = time.time()
                    self._state.next_round_at = max(started + interval, finish)
                    # 等到下一轮 (小步睡眠保持可停/偏好热切换)
                    while not self._stop.is_set():
                        now = time.time()
                        gate = self._gate_reason()
                        if gate is not None:
                            self._state.next_round_at = None
                            break  # 门控关闭 → 回外层等待重评估
                        if now >= self._state.next_round_at:
                            break
                        self._stop.wait(min(_LOOP_STEP_S, max(0.0, self._state.next_round_at - now)))
                    continue
            except Exception as e:  # noqa: BLE001 — 采集轮次异常记入 last_error，不终止后续独立轮次
                self._state.last_error = f"round failed: {e}"
                logger.warning("全量分钟轮次异常: %s", e, exc_info=True)
            self._stop.wait(_LOOP_STEP_S)

    # ------------------------------------------------------------------
    # 单轮
    # ------------------------------------------------------------------

    @staticmethod
    def _parquet_max_datetime(part) -> datetime | None:
        """优先读 Parquet footer row-group 统计获取 max(datetime)，零解压全列；缺失统计时回退列读。"""
        pf = pq.ParquetFile(part)
        meta = pf.metadata
        if meta is not None and meta.num_row_groups > 0:
            col_idx = None
            rg0 = meta.row_group(0)
            for idx in range(rg0.num_columns):
                if rg0.column(idx).path_in_schema == "datetime":
                    col_idx = idx
                    break
            if col_idx is not None:
                found_all = True
                max_val = None
                for rg_idx in range(meta.num_row_groups):
                    col_meta = meta.row_group(rg_idx).column(col_idx)
                    stats = col_meta.statistics if col_meta.is_stats_set else None
                    if stats is None or not stats.has_min_max:
                        found_all = False
                        break
                    val = stats.max
                    if val is not None and (max_val is None or val > max_val):
                        max_val = val
                if found_all and isinstance(max_val, datetime):
                    return max_val.replace(tzinfo=None)
        mx = pl.read_parquet(part, columns=["datetime"])["datetime"].max()
        return mx.replace(tzinfo=None) if isinstance(mx, datetime) else mx

    def _today_coverage_lag_minutes(self) -> float | None:
        """当日分区最新K距现在的分钟数; None = 当日无数据。

        优先按文件 stat 签名命中内存缓存，未命中时仅读 Parquet footer row-group 统计
        (微秒级、不解压全市场 133 万行); 任何异常按无数据处理 → 走全天修复。
        """
        with contextlib.suppress(Exception):
            part = (
                self._repo.store.data_dir / "kline_minute"
                / f"date={cn_today().isoformat()}" / "part.parquet"
            )
            if not part.exists():
                self._coverage_max_cache = None
                return None
            st = part.stat()
            cache = self._coverage_max_cache
            part_key = str(part)
            if cache is not None and cache[0] == part_key and cache[1] == st.st_mtime_ns and cache[2] == st.st_size:
                mx = cache[3]
            else:
                mx = self._parquet_max_datetime(part)
                self._coverage_max_cache = (part_key, st.st_mtime_ns, st.st_size, mx)
            if mx is None:
                return None
            # 分区 datetime 为北京墙钟 naive, cn_now 带时区 → 剥齐再比
            return (cn_now().replace(tzinfo=None) - mx).total_seconds() / 60
        return None

    def _select_mode(self, provider_name: str | None = None) -> str:
        """选轮次模式: 稳态增量 (universe 单请求) vs 全天修复 (burst 脉冲)。

        本进程已完成同交易日、同源全天修复且覆盖滞后 ≤ 3 分钟 → 增量;
        冷启动 / 跨日 / 换源 / 断档超阈值 / 连续空轮 → 全天修复。
        """
        if provider_name is None:
            _, provider_name = self._resolve_custom()
        if self._full_round_key != (cn_today(), provider_name):
            return "full"
        if self._empty_rounds >= _EMPTY_ROUNDS_TO_REPAIR:
            return "full"
        lag = self._today_coverage_lag_minutes()
        if lag is None or lag > _REPAIR_LAG_MINUTES:
            return "full"
        return "increment"

    def _run_round(self) -> None:
        from app.services import kline_sync

        t0 = time.perf_counter()
        custom, provider_name = self._resolve_custom()
        round_key = (cn_today(), provider_name)
        mode = self._select_mode(provider_name)
        if mode == "increment" and custom is not None and not self._custom_supports_increment(custom):
            # 无廉价增量端点的源: 增量轮退化为修复轮 (全天批量幂等覆盖, 数据不丢)
            mode = "full"
        mode_label = "增量" if mode == "increment" else "全天修复"
        full_round_complete = True
        from app.services.ordinary_minute import MINUTE_COLLECTION_LOCK
        # 仅 _round_lock 串行本服务轮次，MINUTE_COLLECTION_LOCK 仅保护分区写盘，不包网络取数。
        with self._round_lock:
            if mode == "full":
                # 修复失败或分区持续滞后时，也不能按 6s 稳态节奏反复打全市场脉冲。
                now = time.monotonic()
                if self._last_full_round_at is not None and now - self._last_full_round_at < 60:
                    return
                self._last_full_round_at = now
                self._full_round_key = None
            if mode == "increment":
                # fetch 计时只覆盖网络取数; full 分支的 universe 维表读取不计入
                fetch_started = time.perf_counter()
                if custom is not None:
                    latest = kline_sync.fetch_intraday_custom_latest(custom, provider_name)
                    df, requests = latest if latest is not None else (pl.DataFrame(), 0)
                else:
                    df, requests = kline_sync.fetch_intraday_universe_increment()
                self._state.last_symbols = (
                    df["symbol"].n_unique() if not df.is_empty() else 0
                )
            else:
                symbols = self._universe()
                self._state.last_symbols = len(symbols)
                if not symbols:
                    self._state.last_error = "empty universe (instruments 未加载)"
                    logger.warning("全量分钟[%s] 本轮中止: 标的池为空 (instruments 未加载)", mode_label)
                    return
                fetch_started = time.perf_counter()
                if custom is not None:
                    df, requests = kline_sync.fetch_intraday_custom_batch(
                        custom, provider_name, symbols,
                    )
                else:
                    capset = getattr(self._app_state, "capabilities", None) if self._app_state else None
                    df, requests, full_round_complete = kline_sync.fetch_intraday_full_market_burst(symbols, capset)
            fetch_ms = (time.perf_counter() - fetch_started) * 1000
            self._state.last_requests = requests
            if df.is_empty():
                self._empty_rounds += 1
                self._state.last_error = f"intraday {mode} returned no data"
                logger.warning(
                    "全量分钟[%s] 本轮返回空数据: %d 请求, 取数 %.0fms",
                    mode_label, requests, fetch_ms,
                )
                return
            self._empty_rounds = 0
            write_started = time.perf_counter()
            with MINUTE_COLLECTION_LOCK, self._repo._write_lock:
                written = kline_sync._write_minute_partition(
                    df, self._repo.store.data_dir / "kline_minute",
                )
                from app.jobs.daily_pipeline import _refresh_single_view
                _refresh_single_view(self._repo, "kline_minute")
            self._coverage_max_cache = None
            from app.services.shared_runtime import publish_data_update
            publish_data_update(self._repo.store.data_dir, ["minute"])
            write_ms = (time.perf_counter() - write_started) * 1000
            if mode == "full" and full_round_complete:
                self._full_round_key = round_key

        self._state.rounds += 1
        self._state.last_round_at = time.time()
        self._state.last_round_ms = (time.perf_counter() - t0) * 1000
        self._state.last_rows = written
        self._state.last_mode = mode
        self._state.last_error = None if full_round_complete else "intraday full partially failed; repair pending"
        logger.info(
            "全量分钟[%s] 第 %d 轮: 取数 %.0fms (%d 请求, %d 标的), "
            "落盘 %.0fms (%d 行), 总计 %.0fms",
            mode_label, self._state.rounds, fetch_ms, self._state.last_requests,
            self._state.last_symbols, write_ms, written, self._state.last_round_ms,
        )

    def _universe(self) -> list[str]:
        """全市场 A 股标的 (instruments 维表, 与盘后分钟同步同一来源)。"""
        inst = self._repo.get_instruments()
        if inst.is_empty() or "symbol" not in inst.columns:
            return []
        return inst["symbol"].cast(pl.Utf8).unique().sort().to_list()

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------

    def is_healthy(self) -> bool:
        """读侧 freshness 判定: 本地 kline_minute 分区是否正被服务持续写入。

        条件: 偏好开启 + 轮询线程存活 + 最近一轮距现在 ≤ max(2*间隔, 30s)。
        健康时消费方 (自选分时等) 可信任本地分区、跳过批量补拉;
        连续失败轮不更新 last_round_at → 自动超时判不健康, 无需单独盯 last_error。
        """
        try:
            if not preferences.get_minute_refresh_enabled():
                return False
        except Exception:  # noqa: BLE001 — 偏好文件异常按不健康处理
            return False
        if self._thread is None or not self._thread.is_alive():
            return False
        last = self._state.last_round_at
        if last is None:
            return False
        interval = preferences.get_minute_refresh_interval()
        return (time.time() - float(last)) <= max(2.0 * interval, 30.0)

    def status(self) -> dict[str, Any]:
        enabled = False
        with contextlib.suppress(Exception):
            enabled = preferences.get_minute_refresh_enabled()
        running = self._thread is not None and self._thread.is_alive()
        gate: str | None = "disabled"
        with contextlib.suppress(Exception):
            gate = self._gate_reason()
        return {
            "enabled": enabled,
            "running": running,
            "healthy": self.is_healthy(),
            "provider": self.active_provider(),
            "provider_effective": self._resolve_custom()[1],
            "repair_only": self.repair_only(),
            "interval_seconds": preferences.get_minute_refresh_interval(),
            "capability_ok": self.capability_ok(),
            "in_trading_hours": in_continuous_session(),
            "gate_reason": gate if (enabled and running) else (gate or "disabled"),
            "rounds": self._state.rounds,
            "last_round_at": self._state.last_round_at,
            "last_round_ms": self._state.last_round_ms,
            "last_rows": self._state.last_rows,
            "last_symbols": self._state.last_symbols,
            "last_requests": self._state.last_requests,
            "last_mode": self._state.last_mode,
            "next_round_at": self._state.next_round_at,
            "last_error": self._state.last_error,
        }
