"""Owner-bound domain instances over one shared market repository."""
from __future__ import annotations

import os
import threading
import time
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

from app.services.path_locks import path_lock
from app.services.user_context import UserContext, current_user, user_data_dir, user_scope

_BG_ACTIVE_EPOCH_LOCK = threading.Lock()
_BG_ACTIVE_EPOCH = 0
_BG_ACTIVE_TTL_S = 5.0


def invalidate_background_active_cache() -> None:
    """账号/规则/模拟盘变更时递增全局版本，立即失效 background_active() 缓存。"""
    global _BG_ACTIVE_EPOCH
    with _BG_ACTIVE_EPOCH_LOCK:
        _BG_ACTIVE_EPOCH += 1


def _safe_stat_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _dir_files_sig(directory: Path, suffix: str = '.json') -> tuple | None:
    """轻量扫描单层目录及其指定后缀文件 stat，不读文件内容。"""
    dir_sig = _safe_stat_sig(directory)
    if dir_sig is None:
        return None
    entries: list[tuple[str, tuple[int, int]]] = []
    try:
        with os.scandir(directory) as it:
            for entry in it:
                if not entry.name.endswith(suffix):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                entries.append((entry.name, (st.st_mtime_ns, st.st_size)))
    except OSError:
        return None
    entries.sort()
    return (dir_sig, tuple(entries))


def _paper_accounts_sig(accounts_dir: Path) -> tuple | None:
    """轻量扫描 paper/accounts 目录及其各子目录下的 account.json stat。"""
    dir_sig = _safe_stat_sig(accounts_dir)
    if dir_sig is None:
        return None
    entries: list[tuple[str, tuple[int, int] | None]] = []
    try:
        with os.scandir(accounts_dir) as it:
            for entry in it:
                try:
                    if not entry.is_dir():
                        continue
                except OSError:
                    continue
                entries.append((entry.name, _safe_stat_sig(Path(entry.path) / 'account.json')))
    except OSError:
        return None
    entries.sort()
    return (dir_sig, tuple(entries))


class UserRuntimeRegistry:
    def __init__(self, app_state):
        self.state = app_state
        self._lock = threading.RLock()
        self._runtimes: dict[str, SimpleNamespace] = {}
        self._bg_cache_epoch: int = -1
        self._bg_cache_sig: tuple | None = None
        self._bg_cache_at: float = 0.0
        self._bg_cache_user_ids: tuple[str, ...] = ()
        self._bg_cache_result: list[SimpleNamespace] | None = None

    def invalidate_background_active(self) -> None:
        with self._lock:
            self._bg_cache_result = None
            self._bg_cache_sig = None
            self._bg_cache_at = 0.0

    def get(self, user: UserContext):
        root = self.state.repo.store.data_dir
        with path_lock(user_data_dir(root, user.id) / '.runtime'):
            with self._lock:
                existing = self._runtimes.get(user.id)
            if existing is not None:
                role_changed = existing.user.role != user.role
                existing.user = user
                if role_changed:
                    from app.strategy import monitor_rules
                    with user_scope(user):
                        existing.monitor_engine.set_rules(monitor_rules.load_all(self.state.repo.store.data_dir))
                        existing.monitor_engine.invalidate_strategy_state()
                    self.invalidate_background_active()
                return existing
            from app.services.screener import ScreenerService
            from app.services.sector_monitor import SectorMonitorService
            from app.strategy import config, monitor_rules
            from app.strategy.engine import StrategyEngine
            from app.strategy.monitor import MonitorRuleEngine
            root = self.state.repo.store.data_dir
            with user_scope(user):
                engine = StrategyEngine(
                    strategy_dirs=strategy_directories(root),
                    declarative_dirs=[user_data_dir(root) / 'strategies' / 'composite'],
                    override_loader=lambda sid: config.load_override(root, sid),
                )
                runtime = SimpleNamespace(user=user)
                monitor = MonitorRuleEngine(rule_filter=lambda rule: monitor_rules.runtime_rule_allowed(rule, runtime.user.role))
                paper_monitor = MonitorRuleEngine()
                sector = SectorMonitorService(self.state.repo)
                for rule_engine in (monitor, paper_monitor):
                    rule_engine.set_strategy_engine(engine)
                    rule_engine.set_data_dir(root)
                    rule_engine.set_history_loader(ScreenerService(self.state.repo)._load_enriched_history)
                    rule_engine.set_history_loader_etf(ScreenerService(self.state.repo, asset_type='etf')._load_enriched_history)
                monitor.set_sector_monitor_service(sector)
                from app.services import preferences
                monitor_rules.migrate_strategy_monitors(
                    root,
                    preferences.get_strategy_monitor_ids() if preferences.get_strategy_monitor_enabled() else [],
                    {item['id']: item['name'] for item in engine.list_strategies()},
                )
                monitor.set_rules(monitor_rules.load_all(root))
                runtime.strategy_engine = engine
                runtime.monitor_engine = monitor
                runtime.paper_monitor_engine = paper_monitor
                runtime.sector_monitor_service = sector
                with self._lock:
                    self._runtimes[user.id] = runtime
                    self._bg_cache_result = None
                    self._bg_cache_sig = None
                return runtime

    def invalidate_shared_strategy_state(self):
        with self._lock:
            runtimes = list(self._runtimes.values())
            self._bg_cache_result = None
            self._bg_cache_sig = None
        for runtime in runtimes:
            runtime.strategy_engine.clear_realtime_matrices()
            runtime.monitor_engine.invalidate_strategy_state()
            runtime.paper_monitor_engine.invalidate_strategy_state()

    def stop_user(self, uid: str):
        with self._lock:
            self._runtimes.get(uid)
            self._bg_cache_result = None
            self._bg_cache_sig = None

    def forget_user(self, uid: str):
        with self._lock:
            self._runtimes.pop(uid, None)
            self._bg_cache_result = None
            self._bg_cache_sig = None

    def _background_active_sig(
        self, root: Path, user_ids: tuple[str, ...], hooks: tuple,
    ) -> tuple:
        per_user = tuple(
            (
                uid,
                _paper_accounts_sig(root / 'users' / uid / 'paper' / 'accounts'),
                _dir_files_sig(root / 'users' / uid / 'user_data' / 'monitor_rules'),
                _safe_stat_sig(root / 'users' / uid / 'user_data' / 'preferences.json'),
            )
            for uid in user_ids
        )
        return (
            _safe_stat_sig(root / 'auth' / 'auth.sqlite3'),
            _safe_stat_sig(root / 'auth' / 'auth.sqlite3-wal'),
            _safe_stat_sig(root / 'users'),
            per_user,
            hooks,
        )

    def background_active(self):
        """Keep offline tasks running without constructing idle users' engines.

        使用轻量文件 stat 签名 + 短 TTL + 全局失效版本缓存活跃列表, 避免实时行情每轮重复
        查询 SQLite、加 user_scope 文件锁与全目录 JSON 解析。
        """
        from app.services import auth, preferences
        from app.services.auth import AuthError
        from app.strategy import monitor_rules, paper

        root = self.state.repo.store.data_dir
        hooks = (
            auth.get_store,
            monitor_rules.load_all,
            preferences.get_strategy_monitor_enabled,
            preferences.get_strategy_monitor_ids,
        )
        now = time.monotonic()
        with _BG_ACTIVE_EPOCH_LOCK:
            epoch = _BG_ACTIVE_EPOCH
        with self._lock:
            cached_result = self._bg_cache_result
            cached_epoch = self._bg_cache_epoch
            cached_sig = self._bg_cache_sig
            cached_user_ids = self._bg_cache_user_ids
            cached_at = self._bg_cache_at
        if (
            cached_result is not None
            and cached_epoch == epoch
            and (now - cached_at) < _BG_ACTIVE_TTL_S
            and self._background_active_sig(root, cached_user_ids, hooks) == cached_sig
        ):
            return list(cached_result)

        result = []
        active_rows = auth.get_store(root).list_active_users()
        user_ids = tuple(row['id'] for row in active_rows)
        for row in active_rows:
            user = UserContext(row['id'], row['role'], root)
            with suppress(AuthError), user_scope(user):
                with self._lock:
                    existing = self._runtimes.get(user.id)
                has_paper = any(paper.accounts_base(root).glob('*/account.json'))
                if existing is not None:
                    runtime = self.get(user)  # Reconcile role changes before evaluating rules.
                    if any(rule.get('enabled', True) for rule in runtime.monitor_engine.rules.values()) or has_paper:
                        result.append(runtime)
                elif has_paper or (user.role == 'admin' and (
                    any(rule.get('enabled', True) for rule in monitor_rules.load_all(root))
                    or (preferences.get_strategy_monitor_enabled() and preferences.get_strategy_monitor_ids())
                )):
                    result.append(self.get(user))
        sig = self._background_active_sig(root, user_ids, hooks)
        with self._lock:
            self._bg_cache_epoch = epoch
            self._bg_cache_user_ids = user_ids
            self._bg_cache_sig = sig
            self._bg_cache_at = time.monotonic()
            self._bg_cache_result = list(result)
        return result

    def shutdown(self):
        with self._lock:
            self._runtimes.clear()
            self._bg_cache_result = None
            self._bg_cache_sig = None

    def active(self):
        from app.services.auth import AuthError, get_store
        root = self.state.repo.store.data_dir
        users = get_store(root).list_active_users()
        result = []
        for row in users:
            with suppress(AuthError):
                result.append(self.get(UserContext(row['id'], row['role'], root)))
        return result


def runtime_for(request):
    return request.app.state.user_runtimes.get(current_user())


def strategy_directories(root: Path) -> list[Path]:
    private = user_data_dir(root)
    return [Path(__file__).resolve().parents[1] / 'strategy' / 'builtin',
            root / 'strategies' / 'templates',
            private / 'strategies' / 'composite']


def settle_user_accounts(root: Path, day: str) -> dict:
    from app.services import alert_store
    from app.services.auth import AuthError, get_store
    from app.strategy import paper
    settled = 0
    for user in get_store(root).list_active_users():
        with suppress(AuthError), user_scope(UserContext(user['id'], user['role'], root)):
            for account in paper.list_account_ids(root):
                result = paper.settle_day(root, day, account_id=account)
                if result.get('filled'):
                    alert_store.append_many(root, paper.day_fill_events(root, day, account_id=account))
            settled += 1
    return {'settled_users': settled}


def active_watchlist_symbols(root: Path) -> set[str]:
    from app.services import watchlist
    from app.services.auth import AuthError, get_store
    symbols = set()
    for user in get_store(root).list_active_users():
        with suppress(AuthError), user_scope(UserContext(user['id'], user['role'], root)):
            symbols.update(row['symbol'] for row in watchlist.list_symbols())
    return symbols
