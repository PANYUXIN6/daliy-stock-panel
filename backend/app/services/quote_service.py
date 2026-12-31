"""全局实时行情服务。

集中管理全市场行情拉取 + enriched 缓存，供盘中选股、自选股等所有模块复用。

架构:
  - 后台线程轮询 TickFlow get_by_universes(["CN_Equity_A", "CN_ETF"]) + 核心指数按码拉取
    (自定义源走 provider.get_realtime() + 可选 get_realtime_indices() 指数补充)
  - 拉取行情 → 写 kline_daily (不复权) + 增量计算 enriched → 写盘 + 更新缓存
  - _enriched_cache 是唯一的盘中数据源 (OHLCV + 全套技术指标)
  - _live_agg_cache 是递推状态 (只加载一次, 盘中不变)

数据流 (默认每轮 30s):
  1. API 拉取 → raw_records (临时变量)
  2. raw_records → 写 kline_daily (不复权原始价格)
  3. raw_records → 更新 _enriched_cache 的 OHLCV
  4. 增量计算 enriched 指标 (~50ms)
  5. 写 kline_daily_enriched + 替换 _enriched_cache
  6. 通知 SSE

生命周期:
  - 服务启动时读取 preferences，若 enabled 则自动启动线程
  - 运行中可通过 API 切换开关
  - 关闭时停止线程
"""
from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime
from datetime import time as dt_time

import polars as pl

from app.market_time import CN_TZ, cn_now, cn_today, in_continuous_session
from app.parquet import scan_daily_parquet
from app.polars_guard import guarded_collect
from app.services.external_notifications import allowed as external_notifications_allowed
from app.services.external_notifications import submit as submit_notification
from app.services.index_const import CORE_INDEX_SYMBOLS, PIPELINE_INDEX_SYMBOLS
from app.strategy.intraday_signals import IntradaySignalEvaluator
from app.strategy.monitor import format_alert_quote

# 告警来源 → 中文标签 (webhook 标题 / 系统通知标题共用)
SOURCE_LABELS = {
    "strategy": "策略", "signal": "信号", "price": "价格",
    "market": "异动", "ladder": "连板梯队", "sector": "板块",
    "volume_delta": "放量", "abnormal": "异动", "date": "日期提醒",
    "paper": "模拟盘",
}

# final 定版确认容差: 快照时间戳允许早于边界 5s 内 (供应商时间戳精度不一)
_FINAL_CONFIRM_SLACK_MS = 5_000

# final 定版边界与重试窗口终点 (北京时间)。收盘窗口在 15:30 结束,
# 未确认的快照不写盘; 当日分区等待用户在数据页手动同步官方日线校正。
_FINAL_BOUNDARY = {"morning_final": dt_time(11, 30), "close_final": dt_time(15, 0)}
_FINAL_DEADLINE = {"morning_final": dt_time(12, 10), "close_final": dt_time(15, 30)}


def _body_with_quote(body: str, ev: dict) -> str:
    """推送正文尾部补上触发时的现价/涨跌幅 (日期提醒无行情, 自然为空)。

    默认告警的 message 已由引擎拼过引语 (monitor._default_message), 这里仅在正文
    尚未带引语时追加, 避免「现价」出现两遍 (自定义 message 的规则则补上这一句)。
    """
    quote_tail = format_alert_quote(ev.get("price"), ev.get("change_pct"))
    if not quote_tail or body.endswith(quote_tail):
        return body
    return f"{body} · {quote_tail}"

logger = logging.getLogger(__name__)

# Webhook(飞书等)投递专用线程池 —— 与行情轮询线程隔离。
# send_feishu 内置重试(最坏 ~3×5s 超时 + 退避), 若在 _poll_loop 上同步投递,
# webhook 慢/宕机会逐条累加, 拖垮整条实时行情+告警轮询。这里 fire-and-forget,
# 失败由 webhook_adapter 记 WARNING(可见), 但绝不阻塞热路径。
_WEBHOOK_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="feishu-webhook")


def shutdown_webhook_executor() -> None:
    """应用关闭时放弃仍在排队的投递并关闭线程池 (lifespan shutdown 调用)。

    不调用则 daemon 工作线程随进程退出, 排队中的 webhook 静默丢失。
    """
    _WEBHOOK_EXECUTOR.shutdown(wait=False, cancel_futures=True)


class QuoteSubscriber:
    """一个 SSE 连接对应一个订阅者: 独立事件 + 独立队列。

    此前四个通道共用服务级 Event + pending 列表, pop 是「取走」语义:
    多客户端 (多标签页/多设备) 时告警只会被先醒来的连接消费, 其余永远
    收不到; 共享 Event 的 clear/wait 也存在互相吞信号的竞态。
    改为每连接独立订阅者后, 事件对所有客户端广播。
    """

    def __init__(self, max_alerts: int = 1000) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._max_alerts = max_alerts
        self._quote_updated = False
        self._strategy_results_updated = False
        self._depth_updated = False
        self._alerts: list[dict] = []
        self._on_notify: Callable[[], None] | None = None

    def set_wakeup(self, cb: Callable[[], None] | None) -> None:
        """注册异步唤醒回调（如 asyncio loop.call_soon_threadsafe），零轮询唤醒 SSE。"""
        with self._lock:
            self._on_notify = cb
            already_set = self._event.is_set()
        if already_set and cb is not None:
            with contextlib.suppress(RuntimeError):
                cb()

    def _signal_locked(self) -> Callable[[], None] | None:
        self._event.set()
        return self._on_notify

    @staticmethod
    def _invoke_wakeup(cb: Callable[[], None] | None) -> None:
        if cb is not None:
            with contextlib.suppress(RuntimeError):
                cb()

    # ── 消费侧 (SSE generator 线程) ──────────────────────
    def wait(self, timeout: float = 5.0) -> bool:
        """阻塞等待任一通道有新信号。"""
        return self._event.wait(timeout=timeout)

    def pop(self) -> dict:
        """原子取走全部待推送内容并复位事件。"""
        with self._lock:
            out = {
                "quote_updated": self._quote_updated,
                "strategy_results_updated": self._strategy_results_updated,
                "depth_updated": self._depth_updated,
                "alerts": self._alerts,
            }
            self._quote_updated = False
            self._strategy_results_updated = False
            self._depth_updated = False
            self._alerts = []
            self._event.clear()
            return out

    # ── 生产侧 (行情轮询 / depth) ─────────────
    def push_alerts(self, alerts: list[dict]) -> None:
        with self._lock:
            self._alerts.extend(alerts)
            if len(self._alerts) > self._max_alerts:  # 背压: 丢弃最旧
                self._alerts = self._alerts[-self._max_alerts:]
            cb = self._signal_locked()
        self._invoke_wakeup(cb)

    def clear_alerts(self) -> None:
        with self._lock:
            self._alerts = []
            if (
                not self._quote_updated
                and not self._strategy_results_updated
                and not self._depth_updated
            ):
                self._event.clear()

    def notify_quote(self) -> None:
        with self._lock:
            self._quote_updated = True
            cb = self._signal_locked()
        self._invoke_wakeup(cb)

    def notify_strategy_results(self) -> None:
        with self._lock:
            self._strategy_results_updated = True
            cb = self._signal_locked()
        self._invoke_wakeup(cb)

    def notify_depth(self) -> None:
        with self._lock:
            self._depth_updated = True
            cb = self._signal_locked()
        self._invoke_wakeup(cb)


# 落盘节流间隔: last_fetch_ms 仅在进程重启后用于显示"最后获取时间"(运行中读内存值),
# 每 30s 持久化一次足够, 避免 expert 档每秒一轮的全量 preferences 重写磁盘。
_LAST_FETCH_WRITE_INTERVAL_MS = 30_000.0
_last_fetch_written_at_ms: float = 0.0


def _persist_last_fetch(fetched_at_ms: float) -> None:
    """把"最后获取"时间戳持久化到 preferences, 使进程重启后仍可显示。

    放在锁外调用 (IO); 失败不影响主流程 (内存值已更新, 下次 fetch 再写)。
    距上次成功落盘不足 30s 时跳过 (节流只影响落盘频率, 内存值不受影响)。
    """
    global _last_fetch_written_at_ms
    if (fetched_at_ms - _last_fetch_written_at_ms) < _LAST_FETCH_WRITE_INTERVAL_MS:
        return
    try:
        from app.services import preferences
        preferences.save({"last_fetch_ms": round(fetched_at_ms, 0)})
        _last_fetch_written_at_ms = fetched_at_ms
    except Exception as e:  # noqa: BLE001
        logger.debug("last_fetch_ms 持久化失败 (不影响行情): %s", e)


def _monitor_name_map(repo) -> dict[str, str]:
    """监控回填用的 symbol → name 映射 (股票 + ETF + 指数, 股票优先)。

    走 repo.get_name_map() 的进程内 memo (三份 instruments 维表刷新时失效),
    避免每轮监控对 ~7000 行维表 iter_rows 重建。过滤空名称与旧行为一致。
    """
    return {s: n for s, n in repo.get_name_map().items() if n}


def rule_event_to_alert(ev: dict) -> dict:
    """规则事件到 SSE 的显式字段契约，保留实际命中条件及各类告警上下文。"""
    alert = {
        "source": ev["source"], "type": ev["type"], "rule_id": ev.get("rule_id"),
        "strategy_id": ev.get("strategy_id") if ev["source"] == "strategy" else None,
        "symbol": ev["symbol"], "name": ev["name"], "message": ev["message"],
        "price": ev["price"], "change_pct": ev["change_pct"], "signals": ev["signals"],
        "severity": ev.get("severity", "info"), "conditions": ev.get("conditions") or [],
        "matched_conditions": ev.get("matched_conditions") or [],
        "logic": ev.get("logic") or "and",
    }
    for key in (
        "sector_kind", "sector_key", "sector_name", "sector_source_field", "sector_value", "sector_level",
        "window_change_pct", "coverage_ratio", "valid_count", "total_count", "up_count", "down_count", "leader",
        "abnormal_window", "abnormal_value", "abnormal_threshold", "abnormal_closeness",
        "volume_delta", "volume_delta_span", "volume_delta_amount",
    ):
        if key in ev:
            alert[key] = ev[key]
    return alert


class QuoteService:
    """全局实时行情服务 — 单例。"""

    MIN_INTERVAL = 30.0
    DEFAULT_INTERVAL = MIN_INTERVAL
    MAX_INTERVAL = 60.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # 串行化行情拉取: 手动 POST /refresh 与后台轮询线程可能并发调用
        # _fetch_quotes, 两者同时写同一批 parquet/缓存会互相覆盖
        self._fetch_lock = threading.Lock()
        # 监控评估专用锁: 评估已移出 _fetch_lock (评估链含告警落盘/模拟盘逐账户
        # IO/webhook 判定, 留在取数锁内会阻塞下一轮拉取与手动刷新), 此锁保证
        # 两轮评估不并发 (原先由取数锁隐式串行)。
        self._evaluate_lock = threading.Lock()
        self._running = False
        self._enabled = False      # 全局开关 (持久化到 preferences)
        # 暂停态: 盘后管道/数据修正运行期间临时暂停取数, 防止与管道写同一批 parquet 竞态。
        # 与 _enabled 不同 — pause 不改 preferences、不 stop 线程, 仅让轮询循环跳过取数;
        # 进程重启后 _paused 归零, 从 preferences 恢复真实开关态, 无"假关闭"副作用。
        self._paused = False
        self._interval = self.DEFAULT_INTERVAL
        self._thread: threading.Thread | None = None
        self._repo = None          # 延迟注入, 避免循环导入
        # SSE 订阅者集合: 每个 /stream 连接一个 QuoteSubscriber, 事件广播到所有订阅者
        self._subscribers: set[QuoteSubscriber] = set()
        self._app_state = None                   # 延迟注入 (FastAPI app.state)
        # 每个账号上次成功评估的时刻及可用基准，用于区分普通轮询和基准刚恢复的轮询。
        self._abnormal_last_eval: dict[str, tuple[float, frozenset[str]]] = {}

        # 拉取元信息 (给 SSE / status 用)
        self._fetch_time: float = 0.0       # perf_counter (用于计算 quote_age_ms)
        self._fetch_ms: float = 0.0         # 拉取耗时 (毫秒)
        # _fetched_at 持久化到 preferences: 进程重启后仍能显示"最后获取"时间,
        # 不因关闭开关/重启而归零 (数据页卡片常驻显示, 方便判断上次拉取时刻)。
        try:
            from app.services import preferences as _prefs
            self._fetched_at: float = float(_prefs.load().get("last_fetch_ms", 0.0))
        except Exception:  # noqa: BLE001
            self._fetched_at = 0.0      # 拉取完成的 Unix 时间戳 (毫秒)
        self._symbol_count: int = 0
        self._index_symbol_count: int = 0
        self._etf_symbol_count: int = 0
        self._index_quotes_cache: pl.DataFrame | None = None
        self._intraday_signal_states: dict[str, tuple[IntradaySignalEvaluator, dict[str, str]]] = {}
        # 午休/收盘最终同步状态: 到边界后必须成功拉取一版行情, 再进入休盘态。
        self._final_sync_done: set[tuple[date, str]] = set()
        self._final_sync_failed: dict[tuple[date, str], str] = {}
        # 最近一次 final 定版拉取是否取得边界后快照 (None=非 final 拉取)
        self._last_final_confirmed: bool | None = None
        self._holiday_active = False  # 交易日探针当前是否判休市 (日志去重)
        # 轮询放量 (volume_delta 规则): 上一轮全市场股票快照的 (累计成交量[手], 累计成交额[元])。
        # 每轮全量快照后更新 (含非连续竞价时段, 保证 13:00 恢复时 prev 是 12:59
        # 而非 11:30); 跨交易日清空; cur < prev (数据源重置) 时丢弃该轮差值。
        self._prev_stock_volume: dict[str, tuple[float, float]] | None = None
        self._prev_volume_fetched_at: float | None = None   # epoch 毫秒
        self._prev_volume_date: date | None = None
        # 最近一轮的有效差值 (vol_delta[手], amt_delta[元]) - 仅连续竞价时段内、
        # prev 不早于本时段开盘时计算
        self._volume_delta: dict[str, tuple[float, float]] = {}
        self._volume_delta_span_s: float = 0.0
        # index/etf 盘中实时 enriched 历史滑窗缓存: asset_type -> (today, dir_sig, hist_df)
        self._asset_hist_cache: dict[str, tuple[date, tuple, pl.DataFrame]] = {}
        self._last_round_fetched: bool = False

    # ================================================================
    # 生命周期
    # ================================================================

    def start(self, interval: float = 0.0) -> None:
        """启动后台行情轮询线程。"""
        with self._lock:
            if self._running:
                return
            if interval <= 0:
                from app.services import preferences
                interval = preferences.get_realtime_quote_interval()
            self._interval = self._clamp_interval(interval)
            self._running = True
            self._enabled = True
            thread = threading.Thread(target=self._poll_loop, daemon=True)
            self._thread = thread
            effective_interval = self._interval
        thread.start()
        self._save_enabled(True)
        logger.info("行情服务已启动, 轮询间隔 %.1fs", effective_interval)

    def stop(self) -> None:
        """停止后台行情轮询线程。"""
        with self._lock:
            self._running = False
            self._enabled = False
            thread = self._thread
            self._thread = None
            self._asset_hist_cache.clear()
        if thread:
            thread.join(timeout=10)
        # 此处不持久化关闭: lifespan shutdown (容器停止/重启) 也调用 stop,
        # 持久化 False 会让每次重启后实时行情都变关闭、需手动再开。
        # 持久化语义归 disable() (用户主动关闭)。
        logger.info("行情服务已停止")

    def enable(self) -> bool:
        """开启自动行情线程, 按交易日历和时段决定是否取数。

        none 档无实时行情权限,拒绝开启并返回 False;
        free 档开启自选股实时,starter+ 开启全市场实时。返回值表示是否真正开启。
        """
        if not self.is_realtime_allowed():
            logger.warning("实时行情开启被拒:当前档位(none)无实时行情权限")
            return False
        thread_to_start: threading.Thread | None = None
        with self._lock:
            self._enabled = True
            if not self._running:
                from app.services import preferences
                self._interval = self._clamp_interval(preferences.get_realtime_quote_interval())
                self._running = True
                thread_to_start = threading.Thread(target=self._poll_loop, daemon=True)
                self._thread = thread_to_start
            effective_interval = self._interval
        self._save_enabled(True)
        if thread_to_start is not None:
            thread_to_start.start()
        logger.info("行情服务已启用, 轮询间隔 %.1fs", effective_interval)
        return True

    def disable(self) -> None:
        """关闭自动行情。"""
        self.stop()
        self._save_enabled(False)
        logger.info("行情服务已关闭")

    # ================================================================
    # 临时暂停 (盘后管道/数据修正期间, 防止写盘竞态)
    # ================================================================

    def pause(self) -> None:
        """临时暂停行情轮询取数 (不关闭线程、不改 preferences)。

        用于盘后管道/数据修正运行期间, 防止实时行情覆写管道正在写的 parquet。
        与 stop() 的区别: 线程继续存活但跳过 _fetch_quotes; preferences 开关态不变,
        管道结束调用 resume() 即恢复。线程级检查, 即时生效, 无 join 等待。
        """
        self._paused = True
        logger.info("行情轮询已临时暂停 (管道/修正运行中)")

    def resume(self) -> None:
        """恢复暂停的行情轮询取数 (对应 pause)。"""
        self._paused = False
        logger.info("行情轮询已恢复")

    def is_paused(self) -> bool:
        """是否处于临时暂停态 (管道运行期间)。"""
        return self._paused

    @contextmanager
    def paused(self):
        """上下文管理器: 进入时暂停轮询取数, 退出时(含异常)自动恢复。

        供盘后管道/数据修正复用:
            with quote_service.paused():
                run_pipeline(...)
        无论正常结束还是异常/crash, finally 都会 resume (除非进程直接被 kill)。
        """
        self.pause()
        try:
            yield
        finally:
            self.resume()

    def boot_check(self) -> None:
        """启动时检查 preferences，若 enabled 则自动启动。

        none 档无实时行情权限:即使 preferences 标记为 enabled,
        也不启动,并同步 preferences 为关闭(避免 UI 误显示已开启)。
        """
        from app.services import preferences
        if not self.is_realtime_allowed():
            if preferences.get_realtime_quotes_enabled():
                self._save_enabled(False)
            logger.info("实时行情未启动:当前档位(none)无实时行情权限")
            return
        if preferences.get_realtime_quotes_enabled():
            self.start()
        else:
            logger.info("实时行情未启动:采集开关已关闭")

    def set_repo(self, repo) -> None:
        """注入 KlineRepository, 用于实时落盘。"""
        self._repo = repo

    def set_app_state(self, app_state) -> None:
        """注入应用状态，供行情轮询访问账号运行实例和盘口服务。"""
        self._app_state = app_state

    def set_interval(self, interval: float) -> float:
        """运行时更新轮询间隔（立即生效）。"""
        clamped = self._clamp_interval(interval)
        self._interval = clamped
        from app.services import preferences
        preferences.set_realtime_quote_interval(clamped)
        logger.info("轮询间隔已更新为 %.1fs", clamped)
        return clamped

    def get_min_interval(self) -> float:
        """返回行情采集允许的最小间隔。"""
        return self.MIN_INTERVAL

    # ================================================================
    # SSE 订阅管理 — 每个 /stream 连接一个订阅者, 事件广播
    # ================================================================

    def subscribe(self) -> QuoteSubscriber:
        """注册一个 SSE 订阅者 (连接建立时调用)。"""
        sub = QuoteSubscriber()
        from app.services.user_context import current_user
        owner = current_user(required=False)
        sub.owner_id = owner.id if owner else None
        with self._lock:
            self._subscribers.add(sub)
        return sub

    def unsubscribe(self, sub: QuoteSubscriber) -> None:
        """注销订阅者 (连接断开时调用)。"""
        with self._lock:
            self._subscribers.discard(sub)

    def _snapshot_subscribers(self) -> list[QuoteSubscriber]:
        with self._lock:
            return list(self._subscribers)

    def _broadcast_quote_updated(self) -> None:
        # 实时行情刷新后清空总览聚合缓存, 使看板 (overview-market) 在 SSE 触发的
        # 重取中拿到最新指数/聚合值。与 _broadcast 同时进行, 与侧栏 /intraday/indices
        # (无缓存, 直读实时缓存) 行为对齐, 避免看板落后于侧栏。
        # 延迟导入规避 services <-> api 层循环依赖。
        from app.api.overview import invalidate_overview_cache

        invalidate_overview_cache()
        from app.services.shared_runtime import publish_quotes
        publish_quotes(self)
        for sub in self._snapshot_subscribers():
            sub.notify_quote()

    def notify_strategy_results_updated(self) -> None:
        """策略监控完成实时结果更新后调用，仅刷新策略页结果缓存。"""
        from app.services.shared_runtime import runtime_bus
        from app.services.user_context import current_user
        owner = current_user()
        runtime_bus.publish('strategy_results_updated', {'owner_id': owner.id}, '*')
        for sub in self._snapshot_subscribers():
            if getattr(sub, 'owner_id', None) == owner.id:
                sub.notify_strategy_results()

    def notify_depth_updated(self) -> None:
        """五档盘口修正完成后调用: 清空总览缓存并通知 SSE 推送 depth_updated, 触发连板梯队刷新。

        与行情/告警通道独立 — 只刷新连板梯队与总览聚合, 不连带刷新 watchlist 等。
        """
        from app.api.overview import invalidate_overview_cache

        invalidate_overview_cache()
        for sub in self._snapshot_subscribers():
            sub.notify_depth()

    def _broadcast_alerts(self, alerts: list[dict]) -> None:
        from app.services.shared_runtime import runtime_bus
        from app.services.user_context import current_user
        owner = current_user()
        runtime_bus.publish('strategy_alert', {'alerts': alerts, 'owner_id': owner.id}, '*')
        for sub in self._snapshot_subscribers():
            if getattr(sub, 'owner_id', None) == owner.id:
                sub.push_alerts(alerts)

    def push_alerts(self, alerts: list[dict]) -> None:
        self._broadcast_alerts(alerts)

    def push_system_alerts(self, alerts: list[dict]) -> None:
        from app.services.user_context import user_scope
        registry = getattr(self._app_state, 'user_runtimes', None)
        if registry is not None:
            for runtime in registry.active():
                if runtime.user.role == 'admin':
                    with user_scope(runtime.user):
                        self.push_alerts(alerts)

    def clear_pending_alerts(self) -> None:
        from app.services.user_context import current_user
        owner = current_user()
        for sub in self._snapshot_subscribers():
            if getattr(sub, 'owner_id', None) == owner.id:
                sub.clear_alerts()

    # ================================================================
    # 档位感知间隔限制
    # ================================================================

    @staticmethod
    def _current_tier() -> str:
        """获取当前档位名（小写）。"""
        from app.tickflow.policy import tier_label
        return tier_label().split()[0].split("+")[0].strip().lower()

    @classmethod
    def realtime_mode(cls) -> str:
        """当前实时行情模式: none / full_market。

        TickFlow 免费档不再提供"自选前 5 只"降级实时(自定义源 fuyao 的全市场
        快照已全面覆盖且免费); TickFlow 免费档 = 无实时, 接入自定义实时源
        (如 fuyao)或升级 TickFlow 后恢复全市场模式。
        """
        from app.services import preferences
        if preferences.get_realtime_data_provider() != "tickflow":
            return "full_market"
        tier = cls._current_tier()
        if tier in ("none", "free"):
            return "none"
        return "full_market"

    @classmethod
    def is_realtime_allowed(cls) -> bool:
        """当前档位是否允许使用实时行情。"""
        return cls.realtime_mode() != "none"

    def _clamp_interval(self, interval: float) -> float:
        return max(self.MIN_INTERVAL, min(self.MAX_INTERVAL, interval))

    # ================================================================
    # 行情数据访问
    # ================================================================

    def get_enriched_today(self) -> tuple[pl.DataFrame, date | None]:
        """返回今天 enriched 数据 + 日期 (线程安全)。

        所有页面统一通过此方法获取实时行情 + 技术指标。
        """
        if not self._repo:
            return pl.DataFrame(), None
        return self._repo.get_enriched_latest()

    def get_quotes_compat(self) -> pl.DataFrame:
        """兼容接口: 返回行情 DataFrame (用于盘中选股等需要 last_price/prev_close 的场景)。

        从 _enriched_cache 取 today 的数据, 只选行情基础列, 补上 last_price 别名。
        不返回指标列, 避免 JOIN live_agg 时列名冲突。
        """
        df, _ = self.get_enriched_today()
        if df.is_empty():
            return df

        # 只取盘中选股需要的行情基础列
        keep = [c for c in [
            "symbol", "close", "open", "high", "low", "volume", "amount",
            "prev_close", "change_pct", "change_amount", "amplitude", "turnover_rate",
        ] if c in df.columns]
        df = df.select(keep)

        # enriched 的 close 等价于 last_price
        if "close" in df.columns and "last_price" not in df.columns:
            df = df.with_columns(pl.col("close").alias("last_price"))
        return df

    def get_index_quotes(self, symbols: list[str] | None = None) -> pl.DataFrame:
        """返回实时指数行情缓存。不会触发 TickFlow 请求。"""
        with self._lock:
            df = self._index_quotes_cache.clone() if self._index_quotes_cache is not None else pl.DataFrame()
        if df.is_empty():
            return df
        if symbols:
            return df.filter(pl.col("symbol").is_in(symbols))
        return df

    def status(self) -> dict:
        """返回行情服务状态。"""
        age = (time.perf_counter() - self._fetch_time) * 1000 if self._fetch_time else -1
        mode = self.realtime_mode()
        phase = self._market_phase()
        final_key = self._final_sync_key(phase)
        if final_key is None and cn_now().time() >= _FINAL_BOUNDARY["close_final"]:
            final_key = self._final_sync_key("close_final")
        final_done = bool(final_key and final_key in self._final_sync_done)
        final_failed = self._final_sync_failed.get(final_key) if final_key else None
        from app.services import trading_day
        calendar_ready = trading_day.is_trading_day() is not None
        return {
            "calendar_ready": calendar_ready,
            "enabled": self._enabled,
            "running": self._running,
            "paused": self._paused,
            "mode": mode,
            "realtime_allowed": mode != "none",
            "interval_s": self._interval,
            "symbol_count": self._symbol_count,
            "index_symbol_count": self._index_symbol_count,
            "etf_symbol_count": self._etf_symbol_count,
            "quote_age_ms": round(age, 0) if age >= 0 else None,
            # 交易时段 = 连续竞价; polling_window 另行返回,避免午休/收盘缓冲误显示为交易中。
            "is_trading_hours": self._is_continuous_trading(),
            "is_polling_window": self._should_poll_for_phase(phase),
            "market_phase": phase,
            "final_sync_done": final_done,
            "final_sync_failed": final_failed,
            "last_fetch_ms": round(self._fetched_at, 0) if self._fetched_at else None,
        }

    def refresh(self) -> dict:
        """手动触发一次行情拉取。

        午休/收盘定版阶段同样走边界确认: 避免盘后手动刷新把竞价前的陈旧收盘价
        重新写回当日分区, 覆盖盘后管道按官方日线重建的结果。
        """
        phase = self._market_phase()
        # 自动确认窗口结束后仍允许手动采集, 但不能绕过收盘快照校验。
        if cn_now().time() >= _FINAL_BOUNDARY["close_final"]:
            phase = "close_final"
        is_final = phase in {"morning_final", "close_final"}
        updated = self._fetch_quotes(
            final=is_final,
            final_boundary_ms=self._final_boundary_ms(phase) if is_final else None,
        )
        return {**self.status(), "fetch_succeeded": updated}

    # ================================================================
    # 后台轮询
    # ================================================================

    def _poll_loop(self) -> None:
        while self._running and self._enabled:
            try:
                # 管道/数据修正运行期间临时暂停取数, 防止与管道写同一批 parquet 竞态。
                # 线程继续存活 + 分片 sleep, resume() 后即时恢复, 无需重启线程。
                if not self._paused:
                    phase = self._market_phase()
                    final_phase = phase
                    if phase == "closed" and self._past_final_deadline("close_final"):
                        final_phase = "close_final"
                    key = self._final_sync_key(final_phase)
                    label = "午休" if final_phase == "morning_final" else "收盘"
                    if key and self._past_final_deadline(final_phase):
                        # 窗口结束只收尾已尝试的失败状态, 不再向供应商请求行情。
                        if key in self._final_sync_failed and key not in self._final_sync_done:
                            self._final_sync_done.add(key)
                            logger.warning(
                                "%s 定版窗口结束仍未取得边界后快照 (%s), 停止轮询; "
                                "等待在数据页手动同步官方日线校正",
                                label, "拉取失败" if self._final_sync_failed[key] == "fetch_failed" else "快照未确认",
                            )
                    elif self._should_fetch_for_phase(phase):
                        is_final = phase in {"morning_final", "close_final"}
                        ok = self._fetch_quotes(
                            final=is_final,
                            final_boundary_ms=self._final_boundary_ms(phase),
                        )
                        if is_final:
                            if key and ok and self._last_final_confirmed:
                                self._final_sync_done.add(key)
                                self._final_sync_failed.pop(key, None)
                                logger.info("%s 最终行情同步完成 (快照时间戳已达边界), 进入休盘态", label)
                            elif key:
                                self._final_sync_failed[key] = (
                                    "fetch_failed" if not ok else "unconfirmed_snapshot"
                                )
                                if not ok:
                                    logger.warning("%s 最终行情同步失败, 将继续重试", label)
                    else:
                        logger.debug("非轮询阶段(%s), 跳过行情轮询", phase)
            except Exception as e:  # noqa: BLE001
                logger.warning("行情轮询异常: %s", e)

            waited = 0.0
            while self._running and self._enabled and waited < self._interval:
                time.sleep(0.5)
                waited += 0.5

    def _cleanup_day_scoped_state(self) -> None:
        """按日清理 final 同步状态 (键为 (date, phase), 严格无界累积)。

        旧日期键不再被 _final_sync_key 命中, 新交易日首次拉取时清掉;
        放在 _fetch_quotes 入口而非 _update_volume_delta, 避免依赖最小实例
        (测试用 __new__ 构造) 不具备的属性。
        """
        today = cn_today()
        if self._final_sync_done and any(k[0] != today for k in self._final_sync_done):
            self._final_sync_done = {k for k in self._final_sync_done if k[0] == today}
        if self._final_sync_failed and any(k[0] != today for k in self._final_sync_failed):
            self._final_sync_failed = {k: v for k, v in self._final_sync_failed.items() if k[0] == today}

    def _fetch_quotes(self, *, final: bool = False, final_boundary_ms: int | None = None) -> bool:
        """拉取行情。加锁串行化 (后台轮询 vs 手动 refresh)。返回本轮是否成功更新。

        final_boundary_ms: final 定版的边界时间戳 (ms)。传入时快照时间戳未达边界
        的本轮不落盘 (见 _process_full_market_records)。
        """
        self._cleanup_day_scoped_state()
        with self._fetch_lock:
            # 手动刷新也可能已在锁前排队, 取得锁后仍须尊重后台数据任务的暂停态。
            if self._paused:
                return False
            before = self._fetched_at
            self._last_round_fetched = False
            if final:
                logger.info("最终行情同步开始")
            snapshot = self._fetch_full_market_quotes(final_boundary_ms=final_boundary_ms)
            updated = self._fetched_at > before or self._last_round_fetched
        # 监控评估移出取数锁执行: 评估输入是本轮快照 (daily_df/quote_extra),
        # 离锁执行结果不变; 时序不变式 (enriched 替换后才评估) 仍由调用顺序保证。
        if snapshot is not None:
            with self._evaluate_lock:
                self._evaluate_monitors(*snapshot)
        return updated

    def _fetch_full_market_quotes(
        self, final_boundary_ms: int | None = None
    ) -> tuple[pl.DataFrame, pl.DataFrame | None] | None:
        """拉取全市场行情 → 写 daily + 计算 enriched + 更新缓存。

        返回 (daily_df, quote_extra) 快照供调用方在锁外评估监控; 空/失败轮返回 None。
        """
        from app.services import preferences

        provider_name = preferences.get_realtime_data_provider()
        if provider_name != "tickflow":
            from app.data_providers import custom as custom_sources
            if custom_sources.provider_has_dataset(provider_name, "realtime"):
                try:
                    t0 = time.perf_counter()
                    now_ts = time.perf_counter()
                    provider = custom_sources.get_provider(provider_name)
                    records = provider.get_realtime()
                    # 指数补充: A 股快照通常不含指数。插件可选实现
                    # get_realtime_indices(symbols) 用独立端点补拉 (如 fuyao 指数快照);
                    # 未实现的源指数缓存为空, 由日K兜底接管。
                    replace_index_cache = True
                    fetch_indices = getattr(provider, "get_realtime_indices", None)
                    if callable(fetch_indices):
                        # 偏离值基准指数 (科创50/创业板综指等) 一并拉取, 供盘中
                        # attach_deviation_columns_today 实时外推; 展示层仍按核心
                        # 四只过滤, 多拉的指数不进侧栏。
                        from app.indicators.pipeline import BENCHMARK_INDEX_SYMBOLS
                        wanted = sorted(
                            set(CORE_INDEX_SYMBOLS)
                            | BENCHMARK_INDEX_SYMBOLS
                            | self._collect_monitor_index_symbols()
                        )
                        try:
                            fetched_indices = fetch_indices(wanted)
                            if fetched_indices is None:
                                replace_index_cache = False
                            else:
                                records = records + fetched_indices
                        except Exception as e:  # noqa: BLE001
                            logger.warning("自定义源指数行情拉取失败: %s", e)
                            replace_index_cache = False
                except Exception as e:  # noqa: BLE001
                    logger.warning("自定义实时行情拉取失败: %s", e)
                    return
                return self._process_full_market_records(
                    records,
                    t0=t0,
                    now_ts=now_ts,
                    replace_index_cache=replace_index_cache,
                    final_boundary_ms=final_boundary_ms,
                )
            # 自定义源未配置 realtime → 回退 TickFlow

        from app.tickflow.client import get_paid_realtime_client

        tf = get_paid_realtime_client()
        if tf is None:
            logger.warning("实时行情拉取失败:未配置付费服务器 API Key")
            return
        t0 = time.perf_counter()
        now_ts = time.perf_counter()

        try:
            all_index_symbols = set(self._repo.get_index_symbol_set()) if self._repo else set()
            core_index_symbols = set(CORE_INDEX_SYMBOLS)
            all_index_symbols.update(core_index_symbols)
            # 指数监控规则标的并入显式拉取 (quotes.get 按码覆盖)
            monitor_index_symbols = self._collect_monitor_index_symbols()
            all_index_symbols.update(monitor_index_symbols)
            all_etf_symbols = set()
            if self._repo:
                etf_inst = self._repo.get_etf_instruments()
                if not etf_inst.is_empty() and "symbol" in etf_inst.columns:
                    all_etf_symbols = set(etf_inst["symbol"].cast(pl.Utf8).to_list())

            universes: list[str] = ["CN_Equity_A"]

            resp = []
            _u0 = time.perf_counter()
            logger.info("拉取全市场行情 (universes=%s, SDK超时=30s×重试3)", universes)
            resp.extend(tf.quotes.get_by_universes(universes=universes) or [])
            logger.info("全市场行情拉取完成: %d 条 (%.2fs)", len(resp), time.perf_counter() - _u0)
            # 指数: 固定核心四只 + 偏离值基准指数 + 监控规则标的, 按码显式拉取
            from app.indicators.pipeline import BENCHMARK_INDEX_SYMBOLS
            _core_syms = sorted(
                core_index_symbols | BENCHMARK_INDEX_SYMBOLS | monitor_index_symbols
            )
            if _core_syms:
                _i0 = time.perf_counter()
                resp.extend(tf.quotes.get(symbols=_core_syms) or [])
                logger.info("核心指数行情拉取完成: %d 只 (%.2fs)", len(_core_syms), time.perf_counter() - _i0)
        except Exception as e:  # noqa: BLE001
            logger.warning("行情拉取失败 (%.2fs): %s", time.perf_counter() - t0, e)
            return

        if not resp:
            logger.warning("行情数据为空")
            return

        # ---- 解析 API 响应 (临时变量, 用完丢弃) ----
        records = []
        for q in resp:
            ext = q.get("ext") or {}
            last_price = q.get("last_price")
            prev_close = q.get("prev_close")
            change_amount = ext.get("change_amount")
            change_pct = ext.get("change_pct")
            if change_amount is None and last_price is not None and prev_close is not None:
                change_amount = float(last_price) - float(prev_close)
            if change_pct is None and change_amount is not None and prev_close not in (None, 0):
                # 与 API ext.change_pct 同为小数制 (0.0366 = 3.66%),
                # enriched 全项目约定小数 (见 pipeline.py), 此处不可乘 100
                change_pct = float(change_amount) / float(prev_close)
            records.append({
                "symbol": q.get("symbol"),
                "name": q.get("name") or ext.get("name"),
                "last_price": last_price,
                "prev_close": prev_close,
                "open": q.get("open"),
                "high": q.get("high"),
                "low": q.get("low"),
                "volume": q.get("volume"),
                "amount": q.get("amount"),
                "change_pct": change_pct,
                "change_amount": change_amount,
                "amplitude": ext.get("amplitude"),
                "turnover_rate": ext.get("turnover_rate"),
                "timestamp": q.get("timestamp"),
                "session": q.get("session"),
            })

        return self._process_full_market_records(
            records,
            t0=t0,
            now_ts=now_ts,
            final_boundary_ms=final_boundary_ms,
            all_index_symbols=all_index_symbols,
            all_etf_symbols=all_etf_symbols,
        )

    def _process_full_market_records(
        self,
        records: list[dict],
        *,
        t0: float,
        now_ts: float,
        replace_index_cache: bool = True,
        final_boundary_ms: int | None = None,
        all_index_symbols: set[str] | None = None,
        all_etf_symbols: set[str] | None = None,
    ) -> tuple[pl.DataFrame, pl.DataFrame | None] | None:
        """把全市场 records 写盘并增量计算 enriched。

        final 定版逐标的检查时间戳；只合并已达边界的记录，未确认标的保留
        原分区和缓存。整批仍有当日未确认标的时，自动定版继续等待。
        """
        if not records:
            logger.warning("行情数据为空")
            return
        self._last_round_fetched = True

        # 停牌股的旧日快照不属于本次定版；同日陈旧或缺时间戳的记录不能
        # 借另一只股票/指数的较新时间戳通过，也不能覆盖原分区的有效收盘。
        if final_boundary_ms is not None:
            day_start_ms = int(
                datetime.combine(cn_today(), dt_time(0, 0), tzinfo=CN_TZ).timestamp() * 1000
            )
            current_records = [
                r for r in records
                if r.get("timestamp") is None or r["timestamp"] >= day_start_ms
            ]
            saved_timestamps = {}
            if self._repo:
                for asset_type in ("stock", "etf", "index"):
                    saved_timestamps.update(self._repo.get_live_daily_quote_timestamps(asset_type, cn_today()))
            records = [
                r for r in current_records
                if r.get("timestamp") is not None
                and final_boundary_ms - _FINAL_CONFIRM_SLACK_MS <= r["timestamp"] < day_start_ms + 86_400_000
                and r["timestamp"] >= saved_timestamps.get(r.get("symbol"), 0)
            ]
            self._last_final_confirmed = bool(current_records) and len(records) == len(current_records)
            if not self._last_final_confirmed:
                logger.info("final 快照仅 %d/%d 只达到定版边界，保留其他标的原值", len(records), len(current_records))
            if not records:
                logger.info("final 快照 0 条达到定版边界，保留原元信息、分区与缓存")
                return

        if all_index_symbols is None:
            all_index_symbols = set(self._repo.get_index_symbol_set()) if self._repo else set()
        else:
            all_index_symbols = set(all_index_symbols)
        all_index_symbols.update(PIPELINE_INDEX_SYMBOLS)
        if all_etf_symbols is None:
            all_etf_symbols = set()
            if self._repo:
                etf_inst = self._repo.get_etf_instruments()
                if not etf_inst.is_empty() and "symbol" in etf_inst.columns:
                    all_etf_symbols = set(etf_inst["symbol"].cast(pl.Utf8).to_list())

        index_records: list[dict] = []
        etf_records: list[dict] = []
        stock_records: list[dict] = []
        for r in records:
            sym = r.get("symbol")
            if sym in all_index_symbols:
                index_records.append(r)
            elif sym in all_etf_symbols:
                etf_records.append(r)
            else:
                stock_records.append(r)

        # 单批 records 一次性构帧后拆列复用，避免 6 次重复 Python->Polars 转换。
        all_df = pl.DataFrame(records, infer_schema_length=None)
        if "symbol" in all_df.columns:
            is_idx = pl.col("symbol").is_in(list(all_index_symbols)) if all_index_symbols else pl.lit(False)
            is_etf = pl.col("symbol").is_in(list(all_etf_symbols)) if all_etf_symbols else pl.lit(False)
            index_df = all_df.filter(is_idx)
            etf_df = all_df.filter(~is_idx & is_etf)
            stock_df = all_df.filter(~is_idx & ~is_etf)
        else:
            index_df = etf_df = stock_df = pl.DataFrame()

        fetch_ms = (time.perf_counter() - t0) * 1000
        fetched_at = int(time.time() * 1000)

        # ---- 更新元信息 ----
        with self._lock:
            self._fetch_time = now_ts
            self._fetch_ms = fetch_ms
            self._fetched_at = fetched_at
            self._symbol_count = len(stock_records)
            self._etf_symbol_count = len(etf_records)
            if replace_index_cache:
                index_quotes = self._build_index_quotes(index_df, fetched_at)
                if final_boundary_ms is not None and self._index_quotes_cache is not None and not self._index_quotes_cache.is_empty():
                    index_quotes = pl.concat(
                        [self._index_quotes_cache, index_quotes], how="diagonal_relaxed",
                    ).unique(subset=["symbol"], keep="last")
                self._index_quotes_cache = index_quotes
                self._index_symbol_count = index_quotes.height
            else:
                logger.info("指数本轮获取失败,沿用上轮缓存: %d 只", self._index_symbol_count)

        _persist_last_fetch(fetched_at)
        logger.info("行情刷新: %d 只股票, %d 只ETF, %d 只指数, 耗时 %.0fms", len(stock_records), len(etf_records), len(index_records), fetch_ms)

        # 轮询放量状态更新 (volume_delta 规则的差值来源)
        self._update_volume_delta(stock_records, fetched_at)

        # ---- 写 kline_daily (不复权原始价格, 只有 OHLCV) ----
        daily_df = self._build_daily(stock_df, fetched_at)
        if not daily_df.is_empty() and self._repo:
            try:
                if final_boundary_ms is not None:
                    self._repo.merge_live_daily_asset("stock", daily_df)
                else:
                    self._repo.flush_live_daily(daily_df)
            except Exception as e:  # noqa: BLE001
                logger.warning("日K写盘失败: %s", e)

        etf_daily_df = self._build_daily(etf_df, fetched_at)
        if not etf_daily_df.is_empty() and self._repo:
            try:
                if final_boundary_ms is not None:
                    self._repo.merge_live_daily_asset("etf", etf_daily_df)
                else:
                    self._repo.flush_live_daily_asset("etf", etf_daily_df)
            except Exception as e:  # noqa: BLE001
                logger.warning("ETF 日K写盘失败: %s", e)

        # ---- 构建 API 直接值的补充表 (不写 daily, 只用于 enriched 计算) ----
        quote_extra = self._build_quote_extra(stock_df)
        etf_quote_extra = self._build_quote_extra(etf_df)

        # ---- 增量计算 enriched + 写盘 + 更新缓存 ----
        if not daily_df.is_empty() and self._repo:
            self._flush_live_enriched(daily_df, quote_extra, asset_type="stock", merge=final_boundary_ms is not None)
        if not etf_daily_df.is_empty() and self._repo:
            self._flush_live_enriched(etf_daily_df, etf_quote_extra, asset_type="etf", merge=final_boundary_ms is not None)
        # ---- 指数: 核心四只每轮已显式拉取, 与股票/ETF 同口径 merge 写盘 ----
        # 不能再门控 has_asset_rules("index"): 默认配置无指数监控规则, 否则
        # 盘中 kline_index_enriched 停在上一交易日, 读侧守卫直接跳过不注入。
        # 指数为按码显式拉取 (部分标的) → merge 不截断分区。
        if self._repo:
            index_daily_df = self._build_daily(index_df, fetched_at)
            if not index_daily_df.is_empty():
                try:
                    self._repo.merge_live_daily_asset("index", index_daily_df)
                    from app.services.index_quotes_fallback import invalidate_index_fallback_cache
                    from app.services.index_wave_regime import invalidate_index_wave_cache

                    invalidate_index_fallback_cache()
                    invalidate_index_wave_cache()
                except Exception as e:  # noqa: BLE001
                    logger.warning("指数日K写盘失败: %s", e)
                self._flush_live_enriched(index_daily_df, self._build_quote_extra(index_df), asset_type="index", merge=True)

        # ---- 通知 SSE ----
        self._broadcast_quote_updated()

        # ---- 策略监控 + 告警评估 ----
        # 由调用方 (_fetch_quotes) 持 _evaluate_lock 在取数锁外执行;
        # 返回本轮快照 (daily_df, quote_extra) 作为评估输入
        return daily_df, quote_extra

    # ================================================================
    # 工具
    # ================================================================

    def _collect_monitor_index_symbols(self) -> set[str]:
        """启用中的指数监控规则标的 (asset_type=index & scope=symbols)。"""
        registry = getattr(self._app_state, "user_runtimes", None) if self._app_state else None
        if registry is None:
            return set()
        out: set[str] = set()
        rules = [r for runtime in registry.background_active() for r in runtime.monitor_engine.rules.values()]
        for _r in rules:
            if _r.get("enabled", True) and _r.get("asset_type") == "index" and _r.get("scope") == "symbols":
                out.update(s for s in _r.get("symbols", []) if s)
        return out

    @staticmethod
    def _build_daily(records: list[dict] | pl.DataFrame, fetched_ms: int | None = None) -> pl.DataFrame:
        """将 API records 转为日K格式 DataFrame (OHLCV + quote_ts, 写 kline_daily 用)。"""
        if isinstance(records, pl.DataFrame):
            if records.is_empty():
                return pl.DataFrame()
            df = records
        else:
            if not records:
                return pl.DataFrame()
            df = pl.DataFrame(records, infer_schema_length=None)
        if fetched_ms is None:
            fetched_ms = int(time.time() * 1000)
        cols_map = {
            "symbol": "symbol",
            "last_price": "close",
            "open": "open",
            "high": "high",
            "low": "low",
            "volume": "volume",
            "amount": "amount",
            "timestamp": "quote_ts",
        }
        select_exprs = []
        for src, dst in cols_map.items():
            if src in df.columns:
                select_exprs.append(pl.col(src).cast(pl.Int64, strict=False).alias(dst)
                                     if dst == "quote_ts" else pl.col(src).alias(dst))
        if not select_exprs:
            return pl.DataFrame()
        if "timestamp" not in df.columns:
            select_exprs.append(pl.lit(None, dtype=pl.Int64).alias("quote_ts"))
        day = cn_today()
        result = df.select(select_exprs).with_columns(
            pl.lit(day).cast(pl.Date).alias("date"),
        )
        # 停牌股回归: 实时源对停牌标的返回停牌前最后一份快照 — OHLCV 全为旧日
        # 真实值, 仅 timestamp 停在旧日。这类记录不属于当日, 不过滤会把旧日 K 线
        # 原样复制成当日假蜡烛 (如 301266.SZ 2026-09-04)。按 quote_ts 的北京
        # 日期归属过滤；仅对缺时间戳的实时报价补本轮抓取时间。
        day_start_ms = int(
            datetime.combine(day, dt_time(0, 0), tzinfo=CN_TZ).timestamp() * 1000
        )
        result = result.filter(
            pl.col("quote_ts").is_null()
            | pl.col("quote_ts").is_between(day_start_ms, day_start_ms + 86_400_000, closed="left")
        )
        result = result.with_columns(pl.col("quote_ts").fill_null(fetched_ms))
        # 停牌/尚无集合竞价的记录 open/high 均为 0。必须在下方用 close 填充前
        # 过滤, 否则零成交行会被伪装成有效日K, 并在 batch 同步后作为实时残留
        # 反复触发历史完整性修复。
        from app.indicators.pipeline import filter_halt_days
        result = filter_halt_days(result)
        # 修复: API 在非交易时段可能返回 open/high/low=0 或 null,
        # 导致蜡烛从 0 开始。用 close 填充这些异常值。
        for col in ("open", "high", "low"):
            if col in result.columns:
                result = result.with_columns(
                    pl.when((pl.col(col) == 0) | pl.col(col).is_null())
                    .then(pl.col("close"))
                    .otherwise(pl.col(col))
                    .alias(col)
                )
        return result

    @staticmethod
    def _build_quote_extra(records: list[dict] | pl.DataFrame) -> pl.DataFrame:
        """构建 API 直接提供的补充字段 (不写 daily, 只传给 enriched 计算)。

        包含: prev_close, change_pct, change_amount, amplitude, turnover_rate。
        """
        if isinstance(records, pl.DataFrame):
            if records.is_empty():
                return pl.DataFrame()
            df = records
        else:
            if not records:
                return pl.DataFrame()
            df = pl.DataFrame(records, infer_schema_length=None)
        keep = [c for c in [
            "symbol", "prev_close", "change_pct", "change_amount",
            "amplitude", "turnover_rate",
        ] if c in df.columns]
        if not keep or "symbol" not in keep:
            return pl.DataFrame()
        # 整列 null = 数据源未提供该字段 (如 fuyao 的 turnover_rate/amplitude 显式置 None),
        # 必须丢弃: 下游 compute_enriched_today 对这些列是「列存在即直接采用」,
        # 转发全空列会跳过回退计算, 当日换手/振幅将永远为空且每轮实时覆写自锁
        keep = [c for c in keep if c == "symbol" or df[c].null_count() < len(df)]
        out = df.select(keep)
        # 实时 API 的 turnover_rate 入口契约为小数制(0.05 = 5%).
        # enriched 内部统一存百分数值(5 = 5%), 后续页面/筛选直接展示和比较。
        if "turnover_rate" in out.columns:
            out = out.with_columns((pl.col("turnover_rate").cast(pl.Float64, strict=False) * 100).alias("turnover_rate"))
        return out

    @staticmethod
    def _build_index_quotes(records: list[dict] | pl.DataFrame, fetched_ms: int | None = None) -> pl.DataFrame:
        """构建指数实时行情缓存，不落股票 parquet。

        注意: API 返回的 change_pct/amplitude 是小数 (0.0366 = 3.66%),
        统一转成百分比输出, 与 _fallback_index_quotes_from_daily 口径一致
        (前端指数侧不×100, 直接 toFixed(2)% 展示)。
        """
        if isinstance(records, pl.DataFrame):
            if records.is_empty():
                return pl.DataFrame()
            df = records
        else:
            if not records:
                return pl.DataFrame()
            df = pl.DataFrame(records, infer_schema_length=None)
        keep = [c for c in [
            "symbol", "name", "last_price", "prev_close", "open", "high", "low",
            "volume", "amount", "change_pct", "change_amount", "amplitude", "timestamp", "session",
        ] if c in df.columns]
        if not keep or "symbol" not in keep:
            return pl.DataFrame()
        df = df.select(keep)
        if fetched_ms is not None:
            timestamp = (pl.col("timestamp").cast(pl.Int64, strict=False).fill_null(fetched_ms)
                         if "timestamp" in df.columns
                         else pl.lit(fetched_ms, dtype=pl.Int64))
            df = df.with_columns(timestamp.alias("timestamp"))
        # 自定义源可能不提供 change_pct/change_amount（或单批构帧从股票行继承全 null 列），
        # 按 last_price/prev_close 补算缺失值；已有值原样保留。
        if "last_price" in df.columns and "prev_close" in df.columns:
            last_price = pl.col("last_price").cast(pl.Float64, strict=False)
            prev_close = pl.col("prev_close").cast(pl.Float64, strict=False)
            # prev_close=0 → inf (非合法 JSON), prev_close=null → null; 用 when 守护
            computed_pct = (
                pl.when(prev_close != 0)
                .then((last_price - prev_close) / prev_close)
                .otherwise(None)
            )
            computed_amount = last_price - prev_close
            pct_expr = (
                pl.coalesce([pl.col("change_pct").cast(pl.Float64, strict=False), computed_pct])
                if "change_pct" in df.columns
                else computed_pct
            )
            amount_expr = (
                pl.coalesce([pl.col("change_amount").cast(pl.Float64, strict=False), computed_amount])
                if "change_amount" in df.columns
                else computed_amount
            )
            df = df.with_columns(
                pct_expr.alias("change_pct"),
                amount_expr.alias("change_amount"),
            )
        # change_pct / amplitude: 小数 → 百分比 (统一指数展示口径)
        for col in ("change_pct", "amplitude"):
            if col in df.columns:
                df = df.with_columns((pl.col(col).cast(pl.Float64, strict=False) * 100).alias(col))
        if "last_price" in df.columns and "close" not in df.columns:
            df = df.with_columns(pl.col("last_price").alias("close"))
        return df

    @staticmethod
    def _market_phase() -> str:
        """A股行情轮询阶段(北京时间)。

        收盘定版窗口为 15:00-15:30, 取得边界后快照即停止自动采集。
        """
        now = cn_now()
        t = now.time()
        if dt_time(9, 30) <= t < dt_time(11, 30):
            return "morning"
        if dt_time(13, 0) <= t < dt_time(15, 0):
            return "afternoon"
        if dt_time(15, 0) <= t < _FINAL_DEADLINE["close_final"]:
            return "close_final"
        return "closed"

    @staticmethod
    def _final_sync_key(phase: str) -> tuple[date, str] | None:
        if phase == "morning_final":
            return (cn_today(), "morning")
        if phase == "close_final":
            return (cn_today(), "close")
        return None

    @classmethod
    def _final_boundary_ms(cls, phase: str) -> int | None:
        """final 阶段定版边界的 epoch ms (按北京时间当日换算, 不依赖服务器时区)。"""
        b = _FINAL_BOUNDARY.get(phase)
        if b is None:
            return None
        return int(datetime.combine(cn_today(), b, tzinfo=CN_TZ).timestamp() * 1000)

    @classmethod
    def _past_final_deadline(cls, phase: str) -> bool:
        """是否已过 final 重试窗口终点 (用于放弃未确认的定版重试)。"""
        dl = _FINAL_DEADLINE.get(phase)
        return dl is not None and cn_now().time() >= dl

    def _holiday_gate(self) -> bool:
        """本地日历未就绪或休市时停止轮询。"""
        from app.services import trading_day

        unavailable = trading_day.is_trading_day() is not True
        if unavailable != self._holiday_active:
            self._holiday_active = unavailable
            if unavailable:
                logger.info("本地交易日历未就绪或确认休市，行情轮询暂停")
        return not unavailable

    def _should_poll_for_phase(self, phase: str) -> bool:
        """是否处于会主动拉行情的阶段。final 阶段成功后即停止。

        节假日 (工作日但休市) 由交易日探针剔除 — 周几门控覆盖不到的部分。
        """
        if not self._holiday_gate():
            return False
        if phase in {"morning", "afternoon"}:
            return True
        key = self._final_sync_key(phase)
        return bool(key and key not in self._final_sync_done)

    def _should_fetch_for_phase(self, phase: str) -> bool:
        return self._should_poll_for_phase(phase)

    @staticmethod
    def _is_continuous_trading() -> bool:
        """A股连续竞价时段(北京时间): 9:30-11:30 / 13:00-15:00, 仅本地日历确认的交易日。

        监控评估只在此窗口进行，排除集合竞价、午间与收盘后价格。
        本地日历未知或休市时不评估。
        """
        now = cn_now()
        from app.services import trading_day
        return in_continuous_session(now) and trading_day.is_trading_day(now) is True

    @staticmethod
    def _save_enabled(enabled: bool) -> None:
        from app.services import preferences
        preferences.save({"realtime_quotes_enabled": enabled})

    # ================================================================
    # 策略监控
    # ================================================================

    def _evaluate_monitors(self, daily_df: pl.DataFrame, quote_extra: pl.DataFrame | None) -> None:
        from contextlib import suppress

        from app.services.auth import AuthError
        from app.services.user_context import user_scope
        registry = getattr(self._app_state, "user_runtimes", None)
        if registry is None:
            return
        round_data = {}
        for runtime in registry.background_active():
            with suppress(AuthError), user_scope(runtime.user):
                self._evaluate_user_monitors(daily_df, quote_extra, runtime, round_data=round_data)

    def _evaluate_abnormal_monitors(self, runtime, round_data: dict) -> list[dict]:
        from app.indicators.pipeline import current_benchmark_returns
        from app.services import abnormal_moves

        enriched, day = round_data["enriched"]
        if "abnormal_benchmark_returns" not in round_data:
            round_data["abnormal_benchmark_returns"] = current_benchmark_returns(self.get_index_quotes(), day)
        benchmark_returns = round_data["abnormal_benchmark_returns"]
        now = time.time()
        previous = self._abnormal_last_eval.get(runtime.user.id)
        if previous is not None:
            last_time, last_benchmarks = previous
            if now - last_time < 30 and last_benchmarks.issuperset(benchmark_returns):
                return []

        if "abnormal_overview" not in round_data:
            round_data["abnormal_overview"] = abnormal_moves.build_overview(
                self._repo, min_closeness=0, limit=enriched.height, background=True,
                snapshot=round_data["enriched"], benchmark_returns=benchmark_returns,
                include_headroom=False,
            )
        overview = round_data["abnormal_overview"]
        if overview is None:
            return []  # 历史仍在预热，下轮继续尝试建立基线。
        events = runtime.monitor_engine.evaluate_abnormal(overview["rows"])
        self._abnormal_last_eval[runtime.user.id] = (now, frozenset(benchmark_returns))
        return events

    def _evaluate_user_monitors(self, daily_df: pl.DataFrame, quote_extra: pl.DataFrame | None, runtime, *, round_data=None) -> None:
        """行情更新后评估统一监控规则引擎,并刷新策略结果缓存。"""
        try:
            # 仅在「交易日 + 连续竞价时段」评估监控 —— 避开集合竞价指示价、盘前/收盘后
            # 缓冲。收盘确认仍可拉取行情，监控只使用连续竞价价格。
            if not self._is_continuous_trading():
                return
            # 获取 enriched 数据 (刚算好的)
            if round_data is None:
                round_data = {}
            if 'enriched' not in round_data:
                round_data['enriched'] = self.get_enriched_today()
            enriched_today, enriched_date = round_data['enriched']
            # 股票快照就绪 = 非空 + 日期为当日。未就绪时仅跳过股票轮,
            # ETF/指数轮有各自的空表+日期守卫, 不受影响 (纯指数行情/自选场景可独立评估)。
            stock_ready = (not enriched_today.is_empty()) and (enriched_date == cn_today())
            if not stock_ready:
                logger.debug("股票快照未就绪(空=%s, 日期=%s), 跳过股票轮",
                             enriched_today.is_empty(), enriched_date)

            all_alerts: list[dict] = []
            rule_events: list[dict] = []
            engine = None

            # 通用监控规则评估 (统一引擎: signal/price/market/strategy)
            if self._app_state:
                engine = runtime.monitor_engine
                if engine and engine.rule_count > 0:
                    # 预构建 symbol → name 映射 (enriched 已 drop name 列, 引擎触发时回填用)。
                    # 股票 + ETF + 指数三表合并走 _monitor_name_map -> repo.get_name_map()
                    # 的进程内 memo, 避免每轮监控对 ~7000 行维表 iter_rows 重建。
                    try:
                        name_map = _monitor_name_map(self._app_state.repo)
                        if name_map:
                            engine.set_name_map(name_map)
                    except Exception as e:  # noqa: BLE001
                        logger.debug("name_map 构建失败 (不影响监控): %s", e)
                    # 股票轮: 快照未就绪时跳过 (ladder 封单也依赖股票快照日期, 一并跳过)
                    if stock_ready:
                        eval_df = enriched_today
                        if engine.has_rule_type("ladder"):
                            eval_df = self._inject_sealed_vol(enriched_today, enriched_date)
                        if engine.has_rule_type("volume_delta"):
                            eval_df = self._inject_volume_delta(eval_df)
                        eval_df = self._inject_intraday_signals(eval_df, engine, "stock")
                        eval_df = self._inject_evening_dip_signals(eval_df, engine, round_data)
                        rule_events = engine.evaluate(eval_df, asset_type="stock")
                        if engine.consume_strategy_result_updates():
                            self.notify_strategy_results_updated()
                    if engine.has_rule_type("sector"):
                        rule_events += engine.evaluate_sectors(
                            enriched_today if stock_ready else pl.DataFrame(),
                            self.get_index_quotes(),
                        )
                    # 上穿判断需要阈值两侧的样本；同轮各账号复用行情，各自评估规则。
                    if stock_ready and engine.has_rule_type("abnormal") and self._repo is not None:
                        try:
                            rule_events += self._evaluate_abnormal_monitors(runtime, round_data)
                        except Exception as e:  # noqa: BLE001
                            round_data.setdefault("abnormal_overview", None)
                            logger.warning("异动监控规则评估失败 (不影响其他告警): %s", e)
                    # 日期提醒轮: 纯日历、无行情, 已在盘中; 引擎内按天 cooldown 保证每天一次
                    if engine.has_rule_type("date"):
                        try:
                            rule_events = rule_events + engine.evaluate_date_rules()
                        except Exception as e:  # noqa: BLE001
                            logger.warning("日期提醒评估失败 (不影响其他告警): %s", e)
                    # ETF 规则轮: 股票快照不含 ETF, 用 ETF enriched 快照单独评估。
                    # 独立 try —— ETF 轮任何异常都不得丢弃本轮已算出的股票告警。
                    # refresh=False —— 不在轮询线程上触发 ETF 冷缓存的同步重算 (缓存由 ETF 实时
                    # flush 焐热; 未焐热说明无 ETF 实时数据, 跳过本轮 ETF 评估)。
                    # 日期守卫同指数轮: 自选/选股等页面会把磁盘上一交易日的 ETF 快照读进缓存,
                    # ETF 实时拉取关闭 (默认) 或休市时它不会被当日数据替换, 不得当作当日评估。
                    if engine.has_asset_rules("etf") and self._repo is not None:
                        try:
                            etf_enriched, etf_date = self._repo.get_enriched_latest_asset("etf", refresh=False)
                            if not etf_enriched.is_empty() and etf_date == cn_today():
                                etf_enriched = self._inject_intraday_signals(etf_enriched, engine, "etf")
                                rule_events = rule_events + engine.evaluate(
                                    etf_enriched, asset_type="etf", reset_strategy_results=False,
                                )
                        except Exception as e:  # noqa: BLE001
                            logger.warning("ETF 监控评估失败 (不影响股票告警): %s", e)
                    # 指数规则轮: 复刻 ETF 轮。快照由指数实时 flush 焐热;
                    # refresh=False 冷缓存不同步重算; 显式日期守卫防陈旧 parquet 误告警
                    # (与 ETF 轮同口径)。
                    if engine.has_asset_rules("index") and self._repo is not None:
                        try:
                            index_enriched, index_date = self._repo.get_enriched_latest_asset("index", refresh=False)
                            if not index_enriched.is_empty() and index_date == cn_today():
                                index_enriched = self._inject_intraday_signals(index_enriched, engine, "index")
                                rule_events = rule_events + engine.evaluate(
                                    index_enriched, asset_type="index", reset_strategy_results=False,
                                )
                        except Exception as e:  # noqa: BLE001
                            logger.warning("指数监控评估失败 (不影响股票/ETF 告警): %s", e)
                    if rule_events:
                        rule_events = self._format_extension_notifications(rule_events)
                        # 落盘到 alerts.jsonl
                        try:
                            from app.services import alert_store
                            alert_store.append_many(
                                self._app_state.repo.store.data_dir, rule_events,
                            )
                        except Exception as e:  # noqa: BLE001
                            logger.warning("告警落盘失败: %s", e)
                        # 转为 SSE 推送格式 (兼容旧 alert schema)
                        for ev in rule_events:
                            all_alerts.append(rule_event_to_alert(ev))

            # 策略页实时回显: 不写文件 (实时行情每轮更新 enriched, 写文件会被 read_cache
            # 的 mtime 校验判过期, 反复读不到)。监控引擎本轮已算出的结果存在内存
            # (latest_strategy_results), 由 /api/screener/cached 端点直接叠加读取。

            # 广播到所有 SSE 订阅者 (背压保护在订阅者队列内做)
            if all_alerts:
                # 按 symbol 富化行业/概念 ext 字段, 使 toast + 触发记录统一展示板块标签。
                self._enrich_alerts_ext(all_alerts)
                self._broadcast_alerts(all_alerts)
                logger.info("监控评估完成: %d 条通知", len(all_alerts))

            # Webhook 推送 (飞书等外部 IM, 由规则 webhook_channels 指定渠道)。
            # 渠道失败不阻断主流程。
            if rule_events:
                self._maybe_send_webhook(rule_events, engine)

            # 模拟盘钩子: 与监控评估同频 —— ① 用同一份实时快照撮合 pending 即时单;
            # ② rule_events 喂给自动跟单规则触发自动下单。逐账户执行 (账户间规则与订单隔离)。
            # 即时撮合仅股票 (ETF 即时单在下单时已转次日开盘); 独立 try ——
            # 模拟盘任何异常只留痕, 不得影响监控告警链路。
            if stock_ready and self._app_state is not None:
                try:
                    from app.strategy import paper as paper_trading
                    from app.strategy import paper_auto
                    data_dir = self._app_state.repo.store.data_dir
                    account_ids = paper_trading.list_account_ids(data_dir)
                    if not account_ids:
                        return
                    if 'prices' not in round_data:
                        round_data['prices'] = dict(zip(
                            enriched_today["symbol"].to_list(),
                            enriched_today["raw_close"].to_list(), strict=False,
                        ))
                    snapshot = round_data['prices']
                    strategy_events = None
                    paper_engine = getattr(runtime, "paper_monitor_engine", None)
                    if paper_engine is not None:
                        internal_rules = paper_auto.strategy_monitor_rules(data_dir)
                        if internal_rules != list(paper_engine.rules.values()):
                            paper_engine.set_rules(internal_rules)
                        strategy_events = paper_engine.evaluate(enriched_today) if paper_engine.rule_count else []
                        # 策略计算沿用前复权价格，下单与即时撮合统一使用快照原始价。
                        strategy_events = [
                            {**event, "price": snapshot.get(event.get("symbol"))}
                            for event in strategy_events
                        ]
                    paper_events: list[dict] = []
                    for acc_id in account_ids:
                        paper_events.extend(
                            paper_trading.evaluate_intraday(data_dir, snapshot, account_id=acc_id))
                        if rule_events or strategy_events:
                            created = paper_auto.on_rule_events(
                                data_dir, rule_events, account_id=acc_id, strategy_events=strategy_events,
                            )
                            paper_events.extend(paper_auto.auto_order_events(created, account_id=acc_id))
                    has_evening_rule = any(
                        any(
                            r.get("match_kind") == "evening_plan" and r.get("side") in ("buy", "auto")
                            for r in paper_auto.load_auto_rules(data_dir, acc_id, enabled_only=True)
                        )
                        for acc_id in account_ids
                    )
                    if has_evening_rule:
                        ev_ctx = self._prepare_evening_intraday_context(enriched_today, round_data)
                        paper_events.extend(
                            paper_auto.evaluate_evening_intraday_for_user(
                                data_dir,
                                ev_ctx["today"],
                                snapshot,
                                feature_frames=ev_ctx["feature_frames"],
                                now=ev_ctx["now"],
                                slot_0925=ev_ctx["slot_0925"],
                                slot_1430=ev_ctx["slot_1430"],
                                report=ev_ctx["report"],
                                prev_close_map=ev_ctx["prev_close_map"],
                                account_ids=account_ids,
                            )
                        )
                    # 成交/自动跟单下单推送 (V3): 复用监控中心既有管道 —— SSE toast /
                    # 语音 (前端按 source 拼文案) / alert_store 留痕 /
                    # Webhook。全部静默降级。
                    if paper_events:
                        self._broadcast_alerts(paper_events)
                        try:
                            from app.services import alert_store
                            alert_store.append_many(data_dir, paper_events)
                        except Exception as e:  # noqa: BLE001
                            logger.warning("模拟盘成交留痕失败: %s", e)
                        self._maybe_send_paper_webhook(paper_events)
                except Exception as e:  # noqa: BLE001 — 可选模拟盘钩子隔离任意策略异常，不中断实时监控
                    logger.warning("模拟盘钩子失败 (不影响监控): %s", e, exc_info=True)

        except Exception as e:  # noqa: BLE001
            logger.warning("监控评估失败: %s", e)

    def _format_extension_notifications(self, events: list[dict]) -> list[dict]:
        """Apply optional copy formatters after evaluation and before every output channel."""
        registry = (
            getattr(self._app_state, "extension_registry", None)
            if self._app_state is not None
            else None
        )
        if registry is None or not registry.has_notification_formatters:
            return events

        from app.extensions.contracts import (
            BACKEND_EXTENSION_API_VERSION,
            NotificationFormatContext,
        )

        formatted_events: list[dict] = []
        for event in events:
            formatted = dict(event)
            context = NotificationFormatContext(
                api_version=BACKEND_EXTENSION_API_VERSION,
            )
            for registered in registry.notification_formatters():
                try:
                    message = registered.implementation.format_message(dict(formatted), context)
                    if not isinstance(message, str):
                        raise TypeError("notification formatter must return str")
                    formatted["message"] = message
                except Exception as exc:  # noqa: BLE001 — 二开格式化器失败隔离自身，保留原事件并处理其余格式化器
                    logger.warning(
                        "notification formatter failed %s: %s",
                        registered.implementation_id,
                        exc,
                        exc_info=True,
                    )
            formatted_events.append(formatted)
        return formatted_events

    def _enrich_alerts_ext(self, alerts: list[dict]) -> None:
        """就地给告警事件按 symbol 追加行业/概念 ext 字段。

        读 preferences.get_monitor_ext_fields() 取字段配置, 用 screener._load_ext_value_maps
        (带 parquet mtime 缓存) 富化。富化失败静默降级 (告警照常推送, 只是没标签)。
        每条事件新增 {configId}__{fieldName} 键 (与 watchlist/screener 输出约定一致)。
        """
        if not alerts or not self._app_state or self._repo is None:
            return
        try:
            from app.services import preferences
            fields = preferences.get_monitor_ext_fields()
            # 新结构 {field, maxTags, hiddenIndices}, 后端只需 .field
            parts = []
            for key in ("concept", "industry"):
                item = fields.get(key)
                if isinstance(item, dict) and item.get("field"):
                    parts.append(item["field"])
                elif isinstance(item, str) and item:
                    parts.append(item)  # 兼容旧格式
            if not parts:
                return
            ext_columns = ",".join(parts)
            from app.api.screener import _load_ext_value_maps
            value_maps = _load_ext_value_maps(self._repo, ext_columns)
            if not value_maps:
                return
            for ev in alerts:
                sym = ev.get("symbol")
                if not sym:
                    continue
                for out_col, vmap in value_maps.items():
                    ev[out_col] = vmap.get(str(sym))
        except Exception as e:  # noqa: BLE001
            logger.debug("告警 ext 富化失败 (不影响推送): %s", e)

    def _inject_intraday_signals(self, enriched: pl.DataFrame, engine, asset_type: str) -> pl.DataFrame:
        """每分钟为分时信号规则批量获取一次数据并注入临时布尔列。"""
        get_symbols = getattr(engine, "intraday_signal_symbols", None)
        if not callable(get_symbols):
            return enriched
        symbols = get_symbols(asset_type)
        if not symbols:
            return enriched

        from app.services.user_context import current_user
        owner = current_user()
        evaluator, buckets = self._intraday_signal_states.setdefault(owner.id, (IntradaySignalEvaluator(), {}))
        now = cn_now()
        bucket = now.strftime("%Y%m%d%H%M")
        if buckets.get(asset_type) == bucket:
            return evaluator.inject(enriched, [])
        buckets[asset_type] = bucket

        # 普通分钟服务与全量分钟服务负责落盘；监控复用同一份结果。
        minute_df = self._repo.get_minute_batch(sorted(symbols), cn_today(), asset_type=asset_type)
        prev_close: dict[str, float] = {}
        available_cols = set(enriched.columns)
        for row in enriched.filter(pl.col("symbol").is_in(sorted(symbols))).iter_rows(named=True):
            symbol = str(row.get("symbol") or "")
            reference = row.get("prev_close") if "prev_close" in available_cols else None
            if reference is None and "close" in available_cols and "change_pct" in available_cols:
                close = row.get("close")
                change_pct = row.get("change_pct")
                if close is not None and change_pct is not None and float(change_pct) > -1:
                    reference = float(close) / (1.0 + float(change_pct))
            if symbol and reference is not None:
                prev_close[symbol] = float(reference)

        signals = evaluator.evaluate(
            minute_df,
            symbols=symbols,
            prev_close=prev_close,
            asset_type=asset_type,
            now=now,
            signals=self._load_intraday_signal_defs(),
        )
        return evaluator.inject(enriched, signals)

    def _prepare_evening_intraday_context(
        self,
        enriched_today: pl.DataFrame,
        round_data: dict,
        *,
        extra_symbols: set[str] | None = None,
    ) -> dict:
        """每分钟批量读取一次晚报候选股 1m 特征帧，供管理员托管低吸提醒与全用户 paper_auto 共享。"""
        from app.services import evening_report_intraday
        from app.services.evening_report_rules import is_tradable_record
        from app.services.evening_report_store import EveningReportStore
        from app.strategy.intraday_features import build_feature_frame
        from app.strategy.paper_auto import is_tail_slot_window

        cached_round = round_data.get("evening_intraday_ctx")
        extra = set(extra_symbols or ())
        if cached_round is not None and extra.issubset(cached_round["cand_syms"]):
            return cached_round

        data_dir = self._app_state.repo.store.data_dir
        now = cn_now()
        today_d = now.date()
        today_str = today_d.isoformat()
        bucket = now.strftime("%Y%m%d%H%M")

        slot_0925 = evening_report_intraday.load_intraday_slot(data_dir, today_str, "0925")
        slot_1430 = (
            evening_report_intraday.load_intraday_slot(data_dir, today_str, "1430")
            if is_tail_slot_window(now)
            else None
        )
        prev_day = (
            (slot_0925 or {}).get("previous_trade_date")
            or (slot_1430 or {}).get("previous_trade_date")
            or evening_report_intraday._previous_trade_date(data_dir, today_str)
        )
        report = EveningReportStore(data_dir).get(prev_day, view=False) if prev_day else None
        cand_syms = {
            str(r["symbol"])
            for r in ((report or {}).get("records") or [])
            if r.get("symbol") and is_tradable_record(r)
        } | extra

        prev_close_map: dict[str, float] = {}
        cols = set(enriched_today.columns)
        if "prev_close" in cols:
            for sym, pc in zip(
                enriched_today["symbol"].to_list(),
                enriched_today["prev_close"].to_list(),
                strict=False,
            ):
                if sym and pc is not None and float(pc) > 0:
                    prev_close_map[str(sym)] = float(pc)
        elif {"raw_close", "change_pct"} <= cols:
            for sym, rc, chg in zip(
                enriched_today["symbol"].to_list(),
                enriched_today["raw_close"].to_list(),
                enriched_today["change_pct"].to_list(),
                strict=False,
            ):
                if sym and rc is not None and chg is not None and float(chg) > -1.0 and float(rc) > 0:
                    prev_close_map[str(sym)] = float(rc) / (1.0 + float(chg))

        feature_frames: dict[str, pl.DataFrame] = {}
        if cand_syms and self._repo is not None and hasattr(self._repo, "get_minute_batch"):
            minute_cache = getattr(self, "_evening_minute_cache", None)
            frozen_syms = frozenset(cand_syms)
            if (
                minute_cache is not None
                and minute_cache[0] == bucket
                and frozen_syms.issubset(minute_cache[1])
            ):
                feature_frames = minute_cache[2]
            else:
                try:
                    minute_df = self._repo.get_minute_batch(
                        sorted(cand_syms), today_d, asset_type="stock", adjust=False,
                    )
                    if minute_df is not None and not minute_df.is_empty():
                        cand_pc = {s: prev_close_map[s] for s in cand_syms if s in prev_close_map}
                        feat_df = build_feature_frame(minute_df, prev_close=cand_pc, cutoff=now)
                        if not feat_df.is_empty():
                            for part in feat_df.partition_by("symbol", maintain_order=False):
                                feature_frames[str(part["symbol"][0])] = part
                    self._evening_minute_cache = (bucket, frozen_syms, feature_frames)
                except Exception:  # noqa: BLE001 - 分钟特征读取失败不阻断监控与止损评估
                    logger.warning("晚报盘中 1m 特征批量读取失败", exc_info=True)

        ctx = {
            "now": now,
            "today": today_d,
            "today_str": today_str,
            "slot_0925": slot_0925,
            "slot_1430": slot_1430,
            "report": report,
            "cand_syms": cand_syms,
            "prev_close_map": prev_close_map,
            "feature_frames": feature_frames,
        }
        round_data["evening_intraday_ctx"] = ctx
        return ctx

    def _inject_evening_dip_signals(
        self,
        enriched: pl.DataFrame,
        engine,
        round_data: dict,
    ) -> pl.DataFrame:
        """为管理员托管的 evening_b_* / evening_dip_* 规则注入共享 5m 右侧确认信号列。"""
        if self._app_state is None or not getattr(engine, "rules", None):
            return enriched
        from app.services import evening_report_monitor

        data_dir = self._app_state.repo.store.data_dir
        today_str = cn_today().isoformat()
        dip_syms = evening_report_monitor.dip_5m_symbols(engine.rules.values(), data_dir, today_str)
        if not dip_syms:
            return enriched
        ctx = self._prepare_evening_intraday_context(enriched, round_data, extra_symbols=dip_syms)
        if "prices" not in round_data and {"symbol", "raw_close"} <= set(enriched.columns):
            round_data["prices"] = dict(zip(
                enriched["symbol"].to_list(),
                enriched["raw_close"].to_list(), strict=False,
            ))
        hits = evening_report_monitor.evaluate_dip_5m_rules(
            engine.rules.values(),
            ctx["feature_frames"],
            data_dir,
            ctx["today_str"],
            prices=round_data.get("prices", {}),
            now=ctx["now"],
        )
        field = evening_report_monitor.DIP_SIGNAL_FIELD
        base = enriched.drop(field) if field in enriched.columns else enriched
        return base.with_columns(pl.col("symbol").is_in(sorted(hits)).alias(field))

    def _load_intraday_signal_defs(self) -> list[dict]:
        """加载自定义盘中信号定义(带指纹缓存); 失败时退化为仅内置 4 信号。"""
        try:
            from app.strategy import custom_signals

            return custom_signals.load_intraday_all(self._repo.store.data_dir)
        except Exception as e:  # noqa: BLE001 — 可选自定义信号定义加载失败返回空集合，不中断行情线程
            logger.warning("load intraday signal defs failed: %s", e, exc_info=True)
            return []

    @staticmethod
    def _continuous_session_start_ms() -> float:
        """当前连续竞价时段的起点 (北京时间 9:30 或 13:00) 的 epoch 毫秒。"""
        now = cn_now()
        start_time = dt_time(13, 0) if now.time() >= dt_time(13, 0) else dt_time(9, 30)
        return datetime.combine(now.date(), start_time, tzinfo=now.tzinfo).timestamp() * 1000.0

    def _update_volume_delta(self, stock_records: list[dict], fetched_at_ms: float) -> None:
        """全市场相邻两次快照的股票累计成交量差值 (手), 供 volume_delta 规则。

        - prev 每轮都更新 (含非连续竞价时段); 差值只在连续竞价时段内计算
        - 开盘保护: prev 早于本时段起点 (9:30/13:00) 时本轮差值无效 -- 避免
          9:25 集合竞价撮合量 / 午休缺口被当成"突然放量"
        - cur < prev (数据源重置/口径跳变) 的个股丢弃差值; 跨交易日清空
        """
        today = cn_today()
        if self._prev_volume_date != today:
            self._prev_stock_volume = None
            self._prev_volume_fetched_at = None
            self._prev_volume_date = today
            self._volume_delta = {}

        cur: dict[str, tuple[float, float]] = {}
        for r in stock_records:
            sym = r.get("symbol")
            vol = r.get("volume")
            amt = r.get("amount")
            if not sym or not isinstance(vol, (int, float)):
                continue
            cur[str(sym)] = (
                float(vol),
                float(amt) if isinstance(amt, (int, float)) else 0.0,
            )

        prev = self._prev_stock_volume
        prev_ts = self._prev_volume_fetched_at
        if (
            prev is not None
            and prev_ts is not None
            and self._is_continuous_trading()
            and prev_ts >= self._continuous_session_start_ms()
        ):
            delta = {
                sym: (v - prev[sym][0], a - prev[sym][1])
                for sym, (v, a) in cur.items()
                if sym in prev and v >= prev[sym][0] and a >= prev[sym][1] and v - prev[sym][0] > 0
            }
            self._volume_delta = delta
            self._volume_delta_span_s = max((fetched_at_ms - prev_ts) / 1000.0, 0.001)
        else:
            self._volume_delta = {}

        self._prev_stock_volume = cur
        self._prev_volume_fetched_at = fetched_at_ms

    def _inject_volume_delta(self, enriched_today: pl.DataFrame) -> pl.DataFrame:
        """把最近一轮快照差值作为临时列注入 enriched 副本。

        _volume_delta (手) / _volume_delta_amount (元) / _volume_delta_span (秒, 快照间隔)。
        无有效差值 (首轮/开盘保护/暂停后恢复) 时返回原 df, 规则安全降级不触发。
        """
        try:
            delta = self._volume_delta
            if not delta:
                return enriched_today
            span = self._volume_delta_span_s
            delta_df = pl.DataFrame({
                "symbol": list(delta.keys()),
                "_volume_delta": [v for v, _ in delta.values()],
                "_volume_delta_amount": [a for _, a in delta.values()],
                "_volume_delta_span": [span] * len(delta),
            })
            drop_cols = [
                c for c in ("_volume_delta", "_volume_delta_amount", "_volume_delta_span")
                if c in enriched_today.columns
            ]
            df = enriched_today.drop(drop_cols) if drop_cols else enriched_today
            return df.join(delta_df, on="symbol", how="left")
        except Exception as e:  # noqa: BLE001
            logger.debug("快照差值注入失败 (volume_delta 规则将不触发): %s", e)
            return enriched_today

    def _inject_sealed_vol(self, enriched_today: pl.DataFrame, enriched_date) -> pl.DataFrame:
        """从 depth_service 取封单量, 作为临时列 _sealed_vol 注入 enriched 副本。

        涨停封单(买一量) + 跌停封单(卖一量)合并, 供 ladder 规则评估。
        depth 未就绪时返回原 df (不注入, ladder 规则安全降级不触发)。
        """
        try:
            depth_svc = getattr(self._app_state, "depth_service", None)
            if not depth_svc:
                return enriched_today
            # enriched_date 可能是 date 或字符串, 统一为 date
            from datetime import date as date_cls
            target_date = enriched_date if isinstance(enriched_date, date_cls) else date_cls.fromisoformat(str(enriched_date))
            # 取涨停 + 跌停封单, 合并 {symbol: vol}
            up_map = depth_svc.get_sealed_map(target_date, is_down=False)
            down_map = depth_svc.get_sealed_map(target_date, is_down=True)
            sealed: dict[str, int] = {}
            for m in (up_map, down_map):
                for sym, info in m.items():
                    vol = (info or {}).get("vol")
                    if vol and vol > 0:
                        sealed[sym] = vol  # 后者覆盖前者 (同 symbol 不可能在涨跌停都封单)
            if not sealed:
                return enriched_today
            # 构造 (symbol, _sealed_vol) DataFrame, join 到 enriched 副本
            sealed_df = pl.DataFrame({
                "symbol": list(sealed.keys()),
                "_sealed_vol": list(sealed.values()),
            })
            # 若已有残留列先移除 (避免重复 join 报错)
            df = enriched_today.drop("_sealed_vol") if "_sealed_vol" in enriched_today.columns else enriched_today
            return df.join(sealed_df, on="symbol", how="left")
        except Exception as e:  # noqa: BLE001
            logger.debug("封单注入失败 (ladder 规则将不触发): %s", e)
            return enriched_today

    def _maybe_send_webhook(self, rule_events: list[dict], engine) -> None:
        """把告警通过 Webhook 推送到外部 IM (由规则 webhook_channels 指定渠道)。

        - 飞书 / 企业微信 / 第三方 Webhook / 邮件均按规则独立选择
        - 仅推送 webhook_channels 非空的规则触发的告警, 且只投递被勾选的渠道
        - 失败静默, 不阻断主流程
        - 去重: 复用 MonitorRuleEngine 的 cooldown, 此处不重复去重

        注意: 用 rule_events (含 rule_id) 而非重建后的 all_alerts,
        以便反查引擎规则判断是否启用推送。
        """
        if not external_notifications_allowed():
            return
        try:
            from app import secrets_store
            from app.services import email_adapter, preferences, webhook_adapter

            feishu_url = preferences.get_feishu_webhook_url()
            feishu_secret = preferences.get_feishu_webhook_secret()
            wecom_url = preferences.get_wecom_webhook_url()
            custom_url = preferences.get_custom_webhook_url()
            custom_secret = secrets_store.get_custom_webhook_secret()
            email_config = preferences.get_email_smtp_config()
            email_password = secrets_store.get_email_smtp_password()
            if not any((feishu_url, wecom_url, custom_url, email_adapter.is_configured(email_config))):
                return

            # 反查规则, 过滤出启用推送的事件
            rules = engine.rules if engine is not None else {}
            enqueued = 0
            for ev in rule_events:
                rule = rules.get(ev.get("rule_id"))
                # webhook_channels 指定本规则需要投递的外部渠道。
                # 空列表 = 该规则不推送。仅推送「渠道已选 + 对应地址已配置」的组合。
                channels = rule.get("webhook_channels") if rule else None
                if not channels:
                    continue
                source = ev.get("source", "")
                source_label = SOURCE_LABELS.get(source, source or "通知")
                symbol = ev.get("symbol") or ""
                name = ev.get("name") or ""
                message = ev.get("message") or ""
                title = source_label
                body = f"{symbol} {name} {message}".strip() if symbol else (message or name)
                # 补上触发时的现价/涨跌幅, 让推送可执行 (止损到底触发在哪个价位)
                body = _body_with_quote(body, ev)
                # 提交到独立线程池, 不阻塞行情轮询线程 (webhook 慢/重试不拖累实时行情+告警)。
                # 按渠道独立投递: 只投递同时“已勾选 + 已配置”的渠道。
                # 应用内 alerts.jsonl 记录与 SSE 已在前面完成, 不依赖 webhook 成败,
                # 失败由 webhook_adapter 记 WARNING(可见)。
                if feishu_url and "feishu" in channels:
                    submit_notification(_WEBHOOK_EXECUTOR, webhook_adapter.send_feishu, feishu_url, title, body, feishu_secret)
                    enqueued += 1
                if wecom_url and "wecom" in channels:
                    submit_notification(_WEBHOOK_EXECUTOR, webhook_adapter.send_wecom, wecom_url, title, body)
                    enqueued += 1
                if custom_url and "custom" in channels:
                    submit_notification(_WEBHOOK_EXECUTOR,
                        webhook_adapter.send_custom,
                        custom_url,
                        title,
                        body,
                        "monitor_alert",
                        ev,
                        custom_secret,
                    )
                    enqueued += 1
                if email_adapter.is_configured(email_config) and "email" in channels:
                    submit_notification(_WEBHOOK_EXECUTOR,
                        email_adapter.send_email,
                        email_config,
                        email_password,
                        title,
                        body,
                    )
                    enqueued += 1
            if enqueued:
                logger.info("Webhook 已提交 %d 条 (异步投递, 按渠道独立投递, 失败记 WARNING)", enqueued)
        except Exception as e:  # noqa: BLE001
            logger.warning("Webhook 提交异常 (不影响告警主流程): %s", e)

    def _maybe_send_paper_webhook(self, events: list[dict]) -> None:
        """模拟盘成交 → 已配置的飞书/企业微信/自定义 Webhook (异步投递, 失败静默)。

        与监控规则的按规则勾选不同: 成交事件无规则载体, 渠道地址已配置即投递。
        模拟盘成交低频 (手动 + cooldown 规则), 刷屏风险低。
        """
        if not external_notifications_allowed():
            return
        try:
            from app import secrets_store
            from app.services import preferences, webhook_adapter

            feishu_url = preferences.get_feishu_webhook_url()
            feishu_secret = preferences.get_feishu_webhook_secret()
            wecom_url = preferences.get_wecom_webhook_url()
            custom_url = preferences.get_custom_webhook_url()
            custom_secret = secrets_store.get_custom_webhook_secret()
            if not any((feishu_url, wecom_url, custom_url)):
                return

            enqueued = 0
            for ev in events:
                body = f"{ev.get('symbol', '')} {ev.get('message', '')}".strip()
                if feishu_url:
                    submit_notification(_WEBHOOK_EXECUTOR,
                        webhook_adapter.send_feishu, feishu_url, "模拟盘成交", body, feishu_secret)
                    enqueued += 1
                if wecom_url:
                    submit_notification(_WEBHOOK_EXECUTOR, webhook_adapter.send_wecom, wecom_url, "模拟盘成交", body)
                    enqueued += 1
                if custom_url:
                    submit_notification(_WEBHOOK_EXECUTOR,
                        webhook_adapter.send_custom, custom_url, "模拟盘成交", body, "paper_fill", ev, custom_secret)
                    enqueued += 1
            if enqueued:
                logger.info("模拟盘 Webhook 已提交 %d 条 (异步投递, 失败记 WARNING)", enqueued)
        except Exception as e:  # noqa: BLE001
            logger.warning("模拟盘 Webhook 提交异常 (不影响主流程): %s", e)

    # ================================================================
    # enriched 增量计算
    # ================================================================

    def _get_asset_live_history(
        self,
        asset_type: str,
        table: str,
        today: date,
        cutoff: date,
        ohlcv_cols: list[str],
    ) -> pl.DataFrame:
        """为 index/etf 盘中实时 enriched 维护轻量历史滑窗缓存，避免每 30s 锁内全扫 150 天 parquet。"""
        from datetime import timedelta

        from app.tickflow.repository import _live_agg_window_start

        table_dir = self._repo.store.data_dir / table
        if not table_dir.exists():
            return pl.DataFrame()
        since_day = cutoff - timedelta(days=60)
        dated_files: list[tuple[date, str, float]] = []
        for part_dir in table_dir.iterdir():
            if not part_dir.is_dir() or not part_dir.name.startswith("date="):
                continue
            try:
                part_day = date.fromisoformat(part_dir.name[5:])
            except ValueError:
                continue
            if not (since_day <= part_day < today):
                continue
            part_file = part_dir / "part.parquet"
            try:
                mtime = part_file.stat().st_mtime
            except OSError:
                continue
            dated_files.append((part_day, str(part_file), mtime))
        if not dated_files:
            return pl.DataFrame()
        dated_files.sort(key=lambda item: item[0])
        sig = (
            str(table_dir),
            len(dated_files),
            dated_files[0][0],
            dated_files[-1][0],
            max(item[2] for item in dated_files),
        )
        with self._lock:
            cached = self._asset_hist_cache.get(asset_type)
            if cached is not None and cached[0] == today and cached[1] == sig:
                return cached[2]
        files = [item[1] for item in dated_files]
        hist_df = guarded_collect(
            scan_daily_parquet(files).sort(["symbol", "date"]),
            priority="background",
        )
        if not hist_df.is_empty():
            hist_cols = [c for c in ohlcv_cols if c in hist_df.columns]
            hist_df = hist_df.select(hist_cols).filter(pl.col("date") != today)
            window_start = _live_agg_window_start(hist_df["date"], today, cutoff)
            hist_df = hist_df.filter(pl.col("date") >= window_start)
        with self._lock:
            self._asset_hist_cache[asset_type] = (today, sig, hist_df)
        return hist_df

    def _flush_live_enriched(self, daily_df: pl.DataFrame, quote_extra: pl.DataFrame = None, asset_type: str = "stock", merge: bool = False) -> None:
        """增量计算今天的 enriched: 用昨天的递推状态 + 今天 OHLCV → 只算今天 5500 行。

        quote_extra: API 直接提供的补充字段 (prev_close, change_pct 等),
                     不写 daily, 直接传给 compute_enriched_today 避免重复计算。
        """
        try:
            from app.indicators.pipeline import load_adjustment_factors

            today = cn_today()
            t0 = time.perf_counter()
            factor_dir = {"stock": "adj_factor", "etf": "adj_factor_etf"}.get(asset_type)
            factors = (
                load_adjustment_factors(self._repo.store.data_dir / factor_dir / "all.parquet")
                if factor_dir else None
            )

            # ---- 尝试增量路径 ----
            live_agg = self._repo.get_live_agg() if asset_type == "stock" else pl.DataFrame()
            prev_enriched, prev_date = (
                self._repo.get_enriched_latest()
                if asset_type == "stock"
                else self._repo.get_enriched_latest_asset(asset_type)
            )

            use_incremental = (
                asset_type == "stock"
                and not live_agg.is_empty()
                and not prev_enriched.is_empty()
                and prev_date is not None
            )

            if use_incremental:
                from app.indicators.pipeline import compute_enriched_today
                from app.market_time import trading_minutes_elapsed, trading_minutes_elapsed_from_ts
                instruments = self._repo.get_instruments()
                # 将 API 直接提供的补充字段 JOIN 到 daily_df
                today_ohlcv = daily_df
                if quote_extra is not None and not quote_extra.is_empty():
                    today_ohlcv = daily_df.join(quote_extra, on="symbol", how="left")
                # 量比时间折算: 优先用行情 quote_ts (真实成交时间), 缺失则兜底服务端时间
                elapsed_minutes: float | None = None
                if "quote_ts" in daily_df.columns and not daily_df.is_empty():
                    valid_ts = daily_df["quote_ts"].drop_nulls()
                    if not valid_ts.is_empty():
                        elapsed_minutes = trading_minutes_elapsed_from_ts(valid_ts.median())
                if elapsed_minutes is None:
                    elapsed_minutes = trading_minutes_elapsed()
                enriched_today = compute_enriched_today(
                    live_agg=live_agg,
                    prev_enriched=prev_enriched,
                    today_ohlcv=today_ohlcv,
                    instruments=instruments,
                    elapsed_minutes=elapsed_minutes,
                    factors=factors,
                )
                if enriched_today.is_empty():
                    logger.warning("增量计算结果为空, 回退到全量计算")
                    use_incremental = False

            # ---- 全量回退路径 ----
            if not use_incremental:
                from datetime import timedelta

                from app.indicators.pipeline import compute_enriched, prepare_deviation_history
                from app.tickflow.repository import _live_agg_window_start

                logger.info("enriched 全量计算 (live_agg=%s, 上次日期=%s)",
                            "ok" if not live_agg.is_empty() else "空", prev_date)

                cutoff = today - timedelta(days=90)
                table = {"etf": "kline_etf_daily", "index": "kline_index_daily"}.get(asset_type, "kline_daily")
                ohlcv_cols = ["symbol", "date", "open", "high", "low", "close", "volume", "amount", "quote_ts"]
                if asset_type in ("index", "etf"):
                    hist_df = self._get_asset_live_history(asset_type, table, today, cutoff, ohlcv_cols)
                else:
                    daily_glob = str(self._repo.store.data_dir / table / "**" / "*.parquet")
                    hist_df = guarded_collect(
                        scan_daily_parquet(daily_glob)
                        # 多读一段自然日, 再按交易日计数确定窗口起点 (长假前后 90 个自然日不足 60 个交易日)
                        .filter(pl.col("date") >= cutoff - timedelta(days=60))
                        .sort(["symbol", "date"]),
                        priority="background",
                    )
                    if not hist_df.is_empty():
                        hist_cols = [c for c in ohlcv_cols if c in hist_df.columns]
                        hist_df = hist_df.select(hist_cols).filter(pl.col("date") != today)
                        window_start = _live_agg_window_start(hist_df["date"], today, cutoff)
                        hist_df = hist_df.filter(pl.col("date") >= window_start)
                if hist_df.is_empty() and daily_df.is_empty():
                    return

                daily_ohlcv = daily_df.select([c for c in ohlcv_cols if c in daily_df.columns])
                full_df = (
                    pl.concat([hist_df, daily_ohlcv], how="diagonal_relaxed")
                    if not hist_df.is_empty()
                    else daily_ohlcv
                )
                full_df = full_df.sort(["symbol", "date"])

                instruments = self._repo.get_instruments() if asset_type == "stock" else None

                enriched_full = compute_enriched(
                    full_df,
                    factors=factors.events if factors is not None else None,
                    instruments=instruments,
                    historical_shares=(
                        self._repo.get_historical_shares()
                        if asset_type == "stock"
                        else None
                    ),
                )
                if asset_type == "stock":
                    enriched_full = prepare_deviation_history(enriched_full)
                else:
                    enriched_full = enriched_full.sort(["symbol", "date"]).with_columns(
                        (pl.col("close") / pl.col("close").shift(3).over("symbol") - 1).alias("momentum_3d")
                    )
                enriched_today = enriched_full.filter(pl.col("date") == today)

            if enriched_today.is_empty():
                return

            # 异动偏离列: 盘中路径不经过 _refresh_enriched 冷刷新,
            # 需在此附着 (基准 = 历史帧 + 指数实时外推), 否则盘中异动列表为空
            if asset_type == "stock":
                from app.indicators.pipeline import attach_deviation_columns_today
                try:
                    index_quotes = self.get_index_quotes()
                except Exception:  # noqa: BLE001 — 可选指数偏离输入读取失败按缺失处理，保留其他 enriched 列
                    logger.debug("实时 enriched 指数行情读取失败", exc_info=True)
                    index_quotes = None
                enriched_today = attach_deviation_columns_today(
                    enriched_today, self._repo.store.data_dir, index_quotes, instruments=instruments,
                )

            # ---- 写盘 + 更新缓存 ----
            if merge:
                self._repo.merge_live_enriched_asset(asset_type, enriched_today)
            else:
                self._repo.flush_live_enriched_asset(asset_type, enriched_today)

            elapsed = time.perf_counter() - t0
            mode_label = "增量" if use_incremental else "全量"
            logger.info("enriched %s: %d 只, %s, 耗时 %.0fms",
                        mode_label, len(enriched_today), today, elapsed * 1000)
        except Exception as e:  # noqa: BLE001
            logger.warning("enriched 计算失败: %s", e)
