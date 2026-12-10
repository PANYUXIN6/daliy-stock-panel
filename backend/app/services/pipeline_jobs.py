"""异步盘后管道任务注册表 — 每个 job 独立 JSON 文件。

设计:
  - job_store/ 文件夹,每个 job 一个 {id}.json,最多保留 max_jobs 个文件
  - create()/start() 即落盘 pending/running 快照(进度只更新内存) ——
    进程意外死亡(uvicorn --reload 热重载 / 被 kill)时记录不蒸发
  - succeeded/failed 后写入终态并从内存释放
  - 实例化时扫描磁盘,把上个进程遗留的 pending/running 孤儿记录补标为
    failed(中断);finished_at 取文件 mtime(最后已知存活时刻),不用下次
    开机时间虚增时长
  - collector 列表读取活跃任务与启动时恢复的终态摘要；web 只读实例按需读取共享目录
  - 单个查询 = 内存优先,没有则读磁盘
  - 创建新 job 前检查文件数量,>= max_jobs 时删除最老的文件
"""
from __future__ import annotations

import json
import logging
import threading
import uuid
from collections.abc import Callable
from contextlib import suppress
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from time import time_ns
from typing import Any, Literal, TypeVar

from app.services.fs_utils import atomic_write_text

logger = logging.getLogger(__name__)

JobStatus = Literal["pending", "running", "succeeded", "failed"]
TaskStatus = Literal["pending", "running", "succeeded", "failed", "skipped", "cancelled"]
_TASK_TERMINAL = {"succeeded", "failed", "skipped", "cancelled"}


def _now_iso() -> str:
    return datetime.utcnow().isoformat(timespec="milliseconds") + "Z"


def _elapsed_seconds(start: str | None, end: str) -> float:
    if not start:
        return 0.0
    return round(max(0.0, (_parse_utc(end) - _parse_utc(start)).total_seconds()), 3)

# 卡死判定阈值(秒)。语义是「进度停滞」而非「总时长」:
# running 期间只要 progress() 还在上报(每个分块都会回调), 就永远不算卡死 ——
# 慢带宽/高延迟环境下的冷启动全市场拉取可能远超 20 分钟, 但只要分块在推进,
# 不应被误杀(reap 旧实现按总时长一刀切, 导致 UI 标记失败而拉取线程仍在写盘)。
#
# 阈值按任务类型区分,可在 Web 数据源设置中调整:
#   - 普通任务(日K管道/扩展/修正/重算): 1200s (20 分钟无进度)
#   - 长任务(分钟K全市场同步,数据量是日K的 ~240 倍): 1800s (30 分钟无进度)
DEFAULT_JOB_TIMEOUT_S = 1200
LONG_JOB_TIMEOUT_S = 1800
# 总时长硬上限(兜底): 进度回调持续上报但永不结束的病态循环无法靠停滞判定捕获,
# 超过该值无条件终止。取 12h(最长合法任务分钟K补齐的历史量级远小于此)。
HARD_JOB_TIMEOUT_S = 12 * 3600
# 向后兼容: 旧调用方引用 STALE_JOB_TIMEOUT_S
STALE_JOB_TIMEOUT_S = DEFAULT_JOB_TIMEOUT_S


class JobBusyError(RuntimeError):
    """已有不同的数据任务占用唯一写入槽。"""


class JobCancelledError(BaseException):
    """任务已被取消(reap 判定卡死后自动取消,手动取消,或排队等槽超时)。

    继承 BaseException 而非 Exception(对齐 asyncio.CancelledError 的设计):
    同步循环内部的分块异常隔离(``except Exception: continue``)不得吞掉取消信号,
    它必须从 executor 线程一路传播回 API 边界的 task()。API 层应有独立
    ``except JobCancelledError`` 分支(job 此时已被 reap 标记 failed,无需再写状态)。
    """

    def __init__(self, job_id: str) -> None:
        super().__init__(f"job {job_id} 已取消")
        self.job_id = job_id


# ── 取消标志注册表 ──────────────────────────────────────────────────────
# reap 终止 job 时置位; 僵尸线程随后每次 progress() 回调检查到即抛
# JobCancelledError 自行退出。flag 独立于 job 记录存活 —— fail() 会把记录从
# _active_jobs 弹出, 但僵尸线程仍需通过 flag 感知取消。
# 有界(最多 _CANCEL_FLAG_MAX 条, 淘汰最老): 真卡死的僵尸永远不会回来清 flag。
_CANCEL_FLAG_MAX = 32
_CANCEL_FLAGS: dict[str, threading.Event] = {}
_CANCEL_FLAGS_LOCK = threading.Lock()


def request_cancel(job_id: str) -> bool:
    """请求取消指定 job。返回是否存在该 job 的 flag。"""
    with _CANCEL_FLAGS_LOCK:
        ev = _CANCEL_FLAGS.get(job_id)
        if ev is None:
            return False
        ev.set()
        return True


def is_cancelled(job_id: str) -> bool:
    ev = _CANCEL_FLAGS.get(job_id)
    return ev is not None and ev.is_set()


def get_cancel_event(job_id: str) -> threading.Event | None:
    """共享现有任务的取消信号，供尚未发出的请求感知 terminate。"""
    with _CANCEL_FLAGS_LOCK:
        return _CANCEL_FLAGS.get(job_id)


def _register_cancel_flag(job_id: str) -> None:
    with _CANCEL_FLAGS_LOCK:
        if job_id not in _CANCEL_FLAGS:
            _CANCEL_FLAGS[job_id] = threading.Event()
        # 有界淘汰最老(当前活跃 job 总是最新注册, 不会被误淘汰)
        while len(_CANCEL_FLAGS) > _CANCEL_FLAG_MAX:
            oldest = next(iter(_CANCEL_FLAGS))
            _CANCEL_FLAGS.pop(oldest)


def _default_store_dir() -> Path:
    from app.config import settings
    return settings.data_dir / "job_store"


_STORE_DIR = _default_store_dir()


def _job_sort_key(job: dict[str, Any]) -> tuple[datetime, int]:
    timestamp = job.get("started_at") or job.get("last_progress_at")
    started = datetime.fromisoformat(timestamp) if timestamp else datetime.min
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    return started, job["created_at_ns"]


class JobStore:
    def __init__(self, max_jobs: int = 200, store_dir: Path = _STORE_DIR, *, recover: bool = True) -> None:
        self._max_jobs = max_jobs
        self._store_dir = store_dir
        self._active_jobs: dict[str, dict[str, Any]] = {}   # running/pending
        self._active_id: str | None = None
        self._stage_started_at: dict[str, str] = {}
        self._pending_writes: dict[str, tuple[int, dict[str, Any]]] = {}
        self._write_seq: int = 0
        self._flushed_seq: dict[str, int] = {}
        self._lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._history: dict[str, tuple[tuple[datetime, int], dict]] | None = None
        self._store_dir.mkdir(parents=True, exist_ok=True)
        if recover:
            self.recover_interrupted()

    # ===== persistence =====

    def _write_file(self, job: dict[str, Any], *, seq: int | None = None) -> None:
        """将 job 快照写入独立 JSON 文件(在锁外执行, 经 _io_lock 保序)。"""
        job_id = job["id"]
        path = self._store_dir / f"{job_id}.json"
        payload = json.dumps(job, ensure_ascii=False, indent=None)
        with self._io_lock:
            if seq is not None and seq <= self._flushed_seq.get(job_id, 0):
                return
            try:
                atomic_write_text(path, payload)
                if seq is not None:
                    self._flushed_seq[job_id] = seq
            except (OSError, UnicodeError, TypeError, ValueError):
                logger.warning("failed to write job file %s", path, exc_info=True)

    def _flush_snapshot(self, job_id: str, seq: int, snapshot: dict[str, Any]) -> None:
        try:
            self._write_file(snapshot, seq=seq)
        finally:
            with self._lock:
                pending = self._pending_writes.get(job_id)
                if pending is not None and pending[0] == seq:
                    self._pending_writes.pop(job_id, None)

    def _read_file(self, job_id: str) -> dict[str, Any] | None:
        """从磁盘读取单个 job 文件。"""
        path = self._store_dir / f"{job_id}.json"
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text("utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            logger.warning("failed to read job file %s", path, exc_info=True)
            return None

    def _delete_oldest(self) -> None:
        """按 created_at_ns 优先淘汰非当日最老 job 文件，必要时再淘汰当日最老非活跃记录以维持 max_jobs 上限。"""
        from app.market_time import CN_TZ, cn_today

        today = cn_today()
        with self._lock:
            active_ids = set(self._active_jobs)
        with self._io_lock:
            try:
                paths = list(self._store_dir.glob("*.json"))
            except OSError:
                return
            if len(paths) < self._max_jobs:
                return
            entries: list[tuple[bool, int, Path]] = []
            for path in paths:
                if path.stem in active_ids:
                    continue
                try:
                    stat = path.stat()
                    created_ns = stat.st_mtime_ns
                    is_today = datetime.fromtimestamp(stat.st_mtime, tz=CN_TZ).date() == today
                    with suppress(OSError, UnicodeError, json.JSONDecodeError, ValueError, TypeError):
                        raw = json.loads(path.read_text("utf-8"))
                        if isinstance(raw, dict):
                            if isinstance(raw.get("created_at_ns"), int):
                                created_ns = raw["created_at_ns"]
                            ts_text = raw.get("started_at") or raw.get("last_progress_at") or raw.get("finished_at")
                            if isinstance(ts_text, str) and ts_text:
                                is_today = _parse_utc(ts_text).astimezone(CN_TZ).date() == today
                            else:
                                is_today = datetime.fromtimestamp(created_ns / 1e9, tz=CN_TZ).date() == today
                    entries.append((is_today, created_ns, path))
                except OSError:
                    continue
            entries.sort(key=lambda item: (item[0], item[1]))
            to_remove = len(paths) - self._max_jobs + 1
            removed_ids: list[str] = []
            for _, _, oldest in entries[:max(0, to_remove)]:
                try:
                    oldest.unlink()
                    self._flushed_seq.pop(oldest.stem, None)
                    removed_ids.append(oldest.stem)
                except OSError:
                    logger.warning("failed to delete old job file %s", oldest, exc_info=True)
        if removed_ids:
            with self._lock:
                if self._history is not None:
                    for jid in removed_ids:
                        self._history.pop(jid, None)

    def _job_files_sorted(self) -> list[dict[str, Any]]:
        """按开始/创建时间排序，同秒旧记录使用原文件时间，不改写旧文件。"""
        jobs: list[dict[str, Any]] = []
        for f in self._store_dir.glob("*.json"):
            try:
                job = json.loads(f.read_text("utf-8"))
                if "created_at_ns" not in job:
                    job["created_at_ns"] = f.stat().st_mtime_ns
                jobs.append(job)
            except (OSError, UnicodeError, ValueError, TypeError, KeyError, AttributeError):
                logger.debug("failed to inspect job file %s", f, exc_info=True)
                continue
        jobs.sort(key=_job_sort_key, reverse=True)
        return jobs

    def recover_interrupted(self) -> None:
        """启动补录: 把上个进程遗留的 pending/running 记录标为中断。

        单例在进程启动时实例化,此时磁盘上的 pending/running 必然来自已死
        亡的进程(uvicorn --reload 热重载 / 被 kill)—— 不补录则这些记录
        永远停留在「运行中」, 同步历史里既看不到结果也看不到失败, 即
        「数据在、记录丢」。finished_at 取文件 mtime(最后一次落盘 = 最后
        已知存活时刻), 避免拿下次开机时间虚增 duration。
        """
        for f in self._store_dir.glob("*.json"):
            try:
                j = json.loads(f.read_text("utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                continue
            orig_status = j.get("status")
            if not j.get("id") or orig_status not in ("pending", "running"):
                continue
            j["status"] = "failed"
            j["outcome"] = "failed"
            j["error"] = "后端重启,任务中断(启动时补录)"
            try:
                stat = f.stat()
                # 补录会更新mtime；先保留旧记录的同秒排序依据。
                if "created_at_ns" not in j:
                    j["created_at_ns"] = stat.st_mtime_ns
                mtime = datetime.fromtimestamp(stat.st_mtime, tz=UTC)
                end = mtime.isoformat(timespec="milliseconds").replace("+00:00", "Z")
            except (OSError, OverflowError, ValueError):
                end = _now_iso()
            # mtime 早于 started_at(时钟回拨等)时夹住, 避免 duration 为负
            if j.get("started_at") and _parse_utc(end) < _parse_utc(j["started_at"]):
                end = j["started_at"]
            j["finished_at"] = end
            j["duration_s"] = _duration_s(j)
            self._finish_tasks(j, "failed", end)
            logger.warning(
                "job_store: 补录中断任务 %s (上个进程遗留 %s 记录)",
                j["id"],
                orig_status,
            )
            self._write_file(j)

        # 只有负责恢复的采集进程持有内存索引；磁盘扫描在锁外执行。
        recovered_history = {
            job["id"]: (_job_sort_key(job), _summary(job))
            for job in self._job_files_sorted()
        }
        with self._lock:
            self._history = recovered_history

    # ===== lifecycle =====

    def create(
        self,
        timeout_s: int | None = None,
        *,
        long_running: bool = False,
        request_key: str | None = None,
    ) -> tuple[str, bool]:
        """单飞创建任务。返回 (job_id, is_new)。

        去重条件为 **pending ∨ running**(而非仅 running):`/run` 先 create() 再在
        后台任务里 start() 置 running,两者之间存在 pending 窗口。旧实现只在 running 时
        复用,两次快速点击时首个 job 仍是 pending → 第二次绕过去重、另起并发任务、覆盖
        _active_id,导致两条全市场拉取同时读改写同一 parquet。纳入 pending 后该窗口关闭。

        is_new=False 表示复用了已有活跃任务,调用方**不得**再调度新的后台任务。

        timeout_s: reap_stale 判定「进度停滞卡死」的阈值。None 时读取用户配置。
        long_running: timeout_s 为 None 时,是否读取长任务配置;普通任务默认
            1200s,分钟K全市场同步等长任务默认 1800s。
        """
        if timeout_s is None:
            from app.services import preferences
            if long_running:
                timeout_s = preferences.get_data_source_long_job_timeout_s()
            else:
                timeout_s = preferences.get_data_source_job_timeout_s()

        with self._lock:
            if self._active_id:
                active = self._active_jobs.get(self._active_id)
                if active and active.get("status") in ("pending", "running"):
                    if request_key is not None and active.get('request_key') != request_key:
                        raise JobBusyError('已有其他数据任务运行，请完成或取消后重试')
                    return self._active_id, False

            job_id = uuid.uuid4().hex[:10]
            # 必须在释放 self._lock 暴露 _active_id 之前注册取消标志，避免并发 terminate 丢失取消信号
            _register_cancel_flag(job_id)
            # last_progress_at 锚定创建时刻: pending 阶段(executor 排队/等重任务槽)
            # 也要有「已知存活」基准, 否则从未上报进度的排队任务永远不进 reap 视野。
            created_at = _now_iso()
            job = {
                "id": job_id,
                "created_at_ns": time_ns(),
                "request_key": request_key,
                "status": "pending",
                "stage": "init",
                "progress": 0,
                "stage_pct": 0,
                "tasks": {},
                "stage_timings": {},
                "outcome": None,
                "log": [],
                "started_at": None,
                "last_progress_at": created_at,
                "finished_at": None,
                "duration_s": None,
                "result": None,
                "error": None,
                "timeout_s": timeout_s,
            }
            self._active_jobs[job_id] = job
            self._stage_started_at[job_id] = created_at
            self._active_id = job_id
            self._write_seq += 1
            seq = self._write_seq
            snapshot = deepcopy(job)
            self._pending_writes[job_id] = (seq, snapshot)
        # 清理旧文件与 pending 落盘均在 self._lock 外执行
        self._delete_oldest()
        self._flush_snapshot(job_id, seq, snapshot)
        return job_id, True

    def start(self, job_id: str) -> None:
        with self._lock:
            j = self._active_jobs.get(job_id)
            if not j:
                return
            j["status"] = "running"
            j["started_at"] = _now_iso()
            self._stage_started_at[job_id] = j["started_at"]
            # 心跳基准初始化为启动时刻: start() 到首次 progress() 之间的
            # 初始化阶段(解析标的池等)同样计入停滞计时。
            j["last_progress_at"] = j["started_at"]
            self._write_seq += 1
            seq = self._write_seq
            snapshot = deepcopy(j)
            self._pending_writes[job_id] = (seq, snapshot)
        # running 快照落盘在锁外执行: 进程死亡后由下次启动的 recover_interrupted 补录
        self._flush_snapshot(job_id, seq, snapshot)

    def succeed(self, job_id: str, result: Any) -> None:
        with self._lock:
            j = self._active_jobs.pop(job_id, None)
            if not j:
                return
            j["status"] = "succeeded"
            j["outcome"] = "succeeded"
            j["finished_at"] = _now_iso()
            self._finish_stage(j, j["finished_at"])
            self._finish_tasks(j, "succeeded", j["finished_at"])
            j["progress"] = 100
            j["result"] = result
            j["duration_s"] = _duration_s(j)
            if self._active_id == job_id:
                self._active_id = None
            if self._history is not None:
                self._history[job_id] = (_job_sort_key(j), _summary(j))
            self._write_seq += 1
            seq = self._write_seq
            snapshot = deepcopy(j)
            self._pending_writes[job_id] = (seq, snapshot)
        self._flush_snapshot(job_id, seq, snapshot)

    def fail(self, job_id: str, error: str, *, cancelled: bool | None = None) -> None:
        with self._lock:
            j = self._active_jobs.pop(job_id, None)
            if not j:
                return
            j["status"] = "failed"
            if cancelled is True:
                j["outcome"] = "cancelled"
            elif cancelled is False:
                j["outcome"] = "failed"
            else:
                j["outcome"] = "cancelled" if error == "用户手动取消" else "failed"
            j["finished_at"] = _now_iso()
            self._finish_stage(j, j["finished_at"])
            self._finish_tasks(j, j["outcome"], j["finished_at"])
            j["error"] = error
            j["duration_s"] = _duration_s(j)
            if self._active_id == job_id:
                self._active_id = None
            if self._history is not None:
                self._history[job_id] = (_job_sort_key(j), _summary(j))
            self._write_seq += 1
            seq = self._write_seq
            snapshot = deepcopy(j)
            self._pending_writes[job_id] = (seq, snapshot)
        self._flush_snapshot(job_id, seq, snapshot)

    # ===== progress =====

    def progress(self, job_id: str, stage: str, pct: int, msg: str,
                 stage_pct: int | None = None, skip_log: bool = False, *,
                 task_id: str | None = None, task_status: TaskStatus | None = None,
                 task_progress: int | None = None, task_label: str | None = None,
                 task_error: str | None = None) -> None:
        """Update primary progress or a concurrent task without replacing the primary stage.

        Explicit task updates use their own lifecycle; stage switches never infer that
        a concurrent task completed. ``skip_log`` suppresses their duplicate log entry.
        """
        with self._lock:
            j = self._active_jobs.get(job_id)
            if not j:
                # 记录已不在(通常是被 reap 终止后 fail() 弹出)。
                # 僵尸线程仍需感知取消 —— flag 检查不能依赖记录存在。
                cancelled = _CANCEL_FLAGS.get(job_id)
                if cancelled is not None and cancelled.is_set():
                    raise JobCancelledError(job_id)
                return
            now = _now_iso()
            j["progress"] = max(j["progress"], max(0, min(100, int(pct))))
            j["last_progress_at"] = now
            if task_id is None:
                if j["stage"] != stage:
                    self._finish_stage(j, now)
                    self._stage_started_at[job_id] = now
                    j["stage_pct"] = 0
                j["stage"] = stage
                if stage_pct is not None:
                    j["stage_pct"] = max(0, min(100, int(stage_pct)))
            else:
                self._update_task(j, task_id, now, status=task_status,
                                  progress=task_progress if task_progress is not None else stage_pct,
                                  label=task_label, message=msg, error=task_error)
            entry = {
                "ts": now,
                "stage": stage,
                "msg": msg,
            }
            if task_id is not None:
                entry["task_id"] = task_id
            if skip_log:
                entry["_skip"] = True
            if task_id is not None and skip_log:
                pass
            elif skip_log and j["log"] and j["log"][-1].get("stage") == stage and j["log"][-1].get("_skip"):
                j["log"][-1] = entry
            else:
                j["log"].append(entry)
                if len(j["log"]) > 200:
                    j["log"] = j["log"][-200:]
        # 锁外检查取消: reap 可能在本次更新刚结束后置位,下一次回调必然命中;
        # 在这里立即检查可以把终止延迟压缩到当次回调。
        ev = _CANCEL_FLAGS.get(job_id)
        if ev is not None and ev.is_set():
            raise JobCancelledError(job_id)

    def _finish_stage(self, job: dict[str, Any], now: str) -> None:
        started = self._stage_started_at.pop(job["id"], None)
        if started is not None:
            timings = job.setdefault("stage_timings", {})
            stage = job["stage"]
            timings[stage] = round(timings.get(stage, 0.0) + _elapsed_seconds(started, now), 3)

    @staticmethod
    def _update_task(job: dict[str, Any], task_id: str, now: str, *,
                     status: TaskStatus | None, progress: int | None, label: str | None,
                     message: str, error: str | None) -> None:
        tasks = job.setdefault("tasks", {})
        task = tasks.setdefault(task_id, {
            "id": task_id, "label": label or task_id, "status": "pending", "progress": 0,
            "started_at": None, "finished_at": None, "last_progress_at": now,
            "duration_s": None, "message": "", "error": None,
        })
        # A late worker callback must not resurrect an already terminal task.
        if task["status"] in _TASK_TERMINAL:
            return
        state = status or "running"
        if label is not None:
            task["label"] = label
        task.update(status=state, last_progress_at=now, message=message)
        if error is not None:
            task["error"] = error
        if task["started_at"] is None and state not in {"pending", "skipped"}:
            task["started_at"] = now
        if progress is not None:
            task["progress"] = max(task["progress"], max(0, min(100, int(progress))))
        if state == "succeeded":
            task["progress"] = 100
        if state in _TASK_TERMINAL:
            task["finished_at"] = now
            task["duration_s"] = _elapsed_seconds(task["started_at"], now)

    @staticmethod
    def _finish_tasks(job: dict[str, Any], outcome: str, now: str) -> None:
        for task in job.get("tasks", {}).values():
            if task["status"] in _TASK_TERMINAL:
                continue
            if outcome == "succeeded":
                state = "skipped" if task["status"] == "pending" else "succeeded"
            else:
                state = "skipped" if task["status"] == "pending" and outcome != "cancelled" else "cancelled"
            task.update(status=state, finished_at=now, last_progress_at=now,
                        duration_s=_elapsed_seconds(task["started_at"], now))
            if state == "succeeded":
                task["progress"] = 100

    def _snapshot(self, job: dict[str, Any]) -> dict[str, Any]:
        snapshot = deepcopy(job)
        now = _now_iso()
        for task in snapshot.get("tasks", {}).values():
            if task["status"] == "running":
                task["duration_s"] = _elapsed_seconds(task["started_at"], now)
        started = self._stage_started_at.get(job["id"])
        if started:
            timings = snapshot.setdefault("stage_timings", {})
            stage = job["stage"]
            timings[stage] = round(timings.get(stage, 0.0) + _elapsed_seconds(started, now), 3)
        return snapshot

    # ===== query =====

    def get(self, job_id: str) -> dict[str, Any] | None:
        # 优先读内存中的活跃 job 或尚在落盘的终态快照；磁盘读取在锁外执行。
        with self._lock:
            j = self._active_jobs.get(job_id)
            if j:
                return self._snapshot(j)
            pending = self._pending_writes.get(job_id)
            if pending is not None:
                return deepcopy(pending[1])
        return self._read_file(job_id)

    def list_recent(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            has_history = self._history is not None
            if has_history:
                rows = dict(self._history)
                for jid, job in self._active_jobs.items():
                    rows[jid] = (_job_sort_key(job), _summary(self._snapshot(job)))
        if not has_history:
            disk_rows = {
                job["id"]: (_job_sort_key(job), _summary(job))
                for job in self._job_files_sorted()
            }
            with self._lock:
                rows = disk_rows
                for jid, (_, snap) in self._pending_writes.items():
                    rows[jid] = (_job_sort_key(snap), _summary(snap))
                for jid, job in self._active_jobs.items():
                    rows[jid] = (_job_sort_key(job), _summary(self._snapshot(job)))
        ordered = sorted(rows.values(), key=lambda row: row[0], reverse=True)
        return [deepcopy(summary) for _, summary in ordered[:limit]]

    def active_id(self) -> str | None:
        with self._lock:
            return self._active_id

    def reap_stale(self, timeout_s: int | None = None) -> None:
        """回收卡死的 running job, 以及排队超时的 pending job。判定:

        1. 进度停滞(主判定): 距上次 progress() 上报超过阈值秒数。
           慢带宽环境下任务只要仍在分块推进就不会被误杀 —— 这正是旧的
           总时长判定的问题(冷启动全市场拉取 >20min 就被标死,线程却还在写盘)。
        2. 总时长硬上限(兜底): 进度回调持续但永不结束的病态循环。
        3. pending 排队停滞: 任务卡在「等待其他计算任务完成…」(重任务槽被
           僵尸线程/长回测占住)超过阈值。旧实现只回收 running, 排队任务
           无限空转且无任何兜底(用户侧「卡死空转」体感)。排队任务尚未开跑,
           无数据写入, 取消零代价; 总时长硬上限对 pending 不适用(无 started_at)。

        在 /run 和 /jobs/{id} 轮询端点都会调用 — 保证卡死后任意轮询都能自愈,
        无需用户再次手动触发同步。reload 后的孤儿 task(内存里已无 job 记录)
        不在此处理:它们没有 active_id,只能靠 executor 线程自然结束或进程重启。

        终止是**协作式**的: 置 cancel flag → 僵尸线程在下一个分块进度回调处
        抛 JobCancelledError 自行退出(BaseException,不会被分块异常隔离吞掉);
        排队中的线程则在 limiter 的 cancel_event 轮询处立即退出。
        线程真正退出前,由所有权 token 保证它误释放不了新任务的执行槽。

        timeout_s: 显式覆盖停滞阈值。None 时用 job 自身 create() 时存的 timeout_s,
        缺失则回退 DEFAULT_JOB_TIMEOUT_S。分钟K长任务在 create 时存了更大阈值,
        不被普通任务的 1200s 误杀。
        """
        with self._lock:
            jid = self._active_id
            if not jid:
                return
            j = self._active_jobs.get(jid)
            status = j.get("status") if j else None
            if status not in ("pending", "running"):
                return
            started = j.get("started_at")
            last_alive = j.get("last_progress_at") or started
            if not last_alive:
                return
            # 优先用显式传入, 其次 job 自身阈值, 最后默认值
            effective_timeout = timeout_s if timeout_s is not None else j.get("timeout_s", DEFAULT_JOB_TIMEOUT_S)
            timeout_s = effective_timeout
            started_at = started
            last_alive_at = last_alive
            queued = status == "pending"
        # 时间计算放到锁外(避免 datetime 解析持锁)。
        # started_at 形如 "2026-07-04T12:00:00Z"(start() 用 datetime.utcnow 存)。
        # 两端都用 timezone-aware UTC 比较,避免 naive/aware 混用导致 TypeError。
        try:
            alive_dt = _parse_utc(last_alive_at)
            start_dt = _parse_utc(started_at) if started_at else None
            now = datetime.now(alive_dt.tzinfo)
            stalled_s = (now - alive_dt).total_seconds()
            total_s = (now - start_dt).total_seconds() if start_dt else 0.0
        except Exception:  # noqa: BLE001
            return
        if stalled_s > timeout_s:
            if queued:
                logger.warning(
                    "reap_stale: 取消排队 job %s (等待重任务槽 %.0fs > 阈值 %ss)",
                    jid, stalled_s, timeout_s)
                self.terminate(
                    jid,
                    f"超时自动取消: 排队等待重任务执行槽 {int(stalled_s)}s 超过阈值 {timeout_s}s — "
                    "槽位可能被长回测或未正常退出的残留任务占用, 请稍后重试; 若持续出现请重启后端",
                    cancelled=False,
                )
            else:
                logger.warning(
                    "reap_stale: 强制取消卡死 job %s (进度停滞 %.0fs > 阈值 %ss, 总运行 %.0fs)",
                    jid, stalled_s, timeout_s, total_s)
                self.terminate(
                    jid,
                    f"超时自动取消: 进度停滞 {int(stalled_s)}s 超过阈值 {timeout_s}s,已请求终止",
                    cancelled=False,
                )
        elif not queued and total_s > HARD_JOB_TIMEOUT_S:
            logger.warning(
                "reap_stale: 强制取消 job %s (总运行 %.0fs 超过硬上限 %ss)",
                jid, total_s, HARD_JOB_TIMEOUT_S)
            self.terminate(
                jid,
                f"超时自动取消: 总运行 {int(total_s)}s 超过硬上限,已请求终止",
                cancelled=False,
            )

    def terminate(self, job_id: str, message: str, *, cancelled: bool | None = None) -> None:
        """标记失败 + 请求协作式终止。

        执行槽统一由工作线程退出时的 finally 释放，确保在途预取/写盘/finalize
        完全退出前不会放行新写入者（遵循 docs/postmarket-pipeline.md 取消契约）。
        """
        # 先置 cancel flag 再标失败: fail() 弹出记录后,僵尸线程的 progress()
        # 依赖 flag(而非记录)感知取消。
        request_cancel(job_id)
        self.fail(job_id, message, cancelled=cancelled)

    def clear(self) -> None:
        """清空所有任务（内存 + 磁盘文件 + 取消标志）。"""
        with self._lock:
            self._active_jobs.clear()
            if self._history is not None:
                self._history.clear()
            self._stage_started_at.clear()
            self._pending_writes.clear()
            self._active_id = None
        with self._io_lock:
            self._flushed_seq.clear()
            for f in self._store_dir.glob("*.json"):
                with suppress(OSError):
                    f.unlink()
        with _CANCEL_FLAGS_LOCK:
            _CANCEL_FLAGS.clear()


def _summary(j: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": j["id"],
        "request_key": j.get("request_key"),
        "status": j["status"],
        "stage": j["stage"],
        "progress": j["progress"],
        "stage_pct": j.get("stage_pct", 0),
        "started_at": j["started_at"],
        "finished_at": j["finished_at"],
        "duration_s": j["duration_s"],
        "result": j["result"],
        "error": j["error"],
        "outcome": j.get("outcome"),
        "last_progress_at": j.get("last_progress_at"),
        "tasks": deepcopy(j.get("tasks", {})),
        "stage_timings": deepcopy(j.get("stage_timings", {})),
    }


def _duration_s(j: dict[str, Any]) -> float | None:
    if not j.get("started_at") or not j.get("finished_at"):
        return None
    try:
        s = datetime.fromisoformat(j["started_at"])
        e = datetime.fromisoformat(j["finished_at"])
        return round(max(0.0, (e - s).total_seconds()), 2)
    except Exception:  # noqa: BLE001
        return None


# 进程内单例
# 导入路由不取得任务所有权；仅 collector 生命周期在持进程锁后恢复。
job_store = JobStore(recover=False)

_Result = TypeVar("_Result")


def run_with_capacity(job_id: str, fn: Callable[[], _Result]) -> _Result:
    """Wait in the worker, keeping the reservation until its real execution ends.

    排队等待有上界(取 job 自身 timeout_s): 重任务槽被长回测或未正常退出的
    残留线程长期占住时, 有限等待后以可读错误失败, 而不是无限空转
    (「分钟K同步卡死空转」的排队侧修复; 持有侧由 kline_sync 的 SDK deadline 兜底)。
    """
    from app.services.heavy_job_limiter import (
        HeavyJobCancelledError,
        HeavyJobLimitTimeoutError,
        shared_heavy_job_limiter,
    )

    job_store.progress(job_id, "init", 0, "等待其他计算任务完成…")
    with _CANCEL_FLAGS_LOCK:
        cancel_event = _CANCEL_FLAGS.get(job_id)
    wait_s: float = DEFAULT_JOB_TIMEOUT_S
    job = job_store.get(job_id)
    if isinstance(job, dict):
        configured = job.get("timeout_s")
        if isinstance(configured, (int, float)) and configured > 0:
            wait_s = configured
    try:
        with shared_heavy_job_limiter.slot("exclusive", timeout=wait_s, cancel_event=cancel_event):
            if is_cancelled(job_id):
                raise JobCancelledError(job_id)
            job_store.start(job_id)
            return fn()
    except HeavyJobCancelledError as exc:
        raise JobCancelledError(job_id) from exc
    except HeavyJobLimitTimeoutError as exc:
        # 排队超时: fn 尚未执行, 无数据写入; 直接标记失败并按「已终止」上报,
        # API 层的 except JobCancelledError 分支无需(也无法)再改写状态。
        job_store.fail(
            job_id,
            f"排队等待重任务执行槽超时({int(wait_s)}s): 槽位可能被长回测或未正常退出的"
            "残留任务占用, 请稍后重试; 若持续出现请重启后端")
        raise JobCancelledError(job_id) from exc


# ================================================================
# 重任务互斥执行槽 — 防「僵尸并发」, 带所有权 token
# ================================================================
# create() 的单飞去重能挡住 pending/running 窗口内的重复点击, 但挡不住
# reap_stale 把卡死 job 标记 failed、清掉 _active_id 之后 —— 此时 executor
# 线程可能仍在跑(线程无法被硬中断), 下一次 /run 会视作无活跃任务而另起一条,
# 与僵尸线程并发读改写同一 parquet。
#
# 该槽绑定「实际执行体」的生命周期而非 job 状态: 每个重任务在真正开跑前
# try_acquire_run_slot(job_id), 结束(含异常)在 finally 里 release_run_slot(job_id)。
#
# 所有权 token 修复的竞态: 旧实现用裸 threading.Lock + 无参 release ——
# 僵尸线程最终结束时会在 finally 里误释放**新任务**正持有的锁(Lock 允许
# 任意线程 release), 第三次点击又能插入并发。现在 release 必须携带持有者
# job_id, 非持有者的释放一律忽略; reap 的强制释放也走同一入口。
# 代价: 真卡死且协作式终止不生效(如卡在单个无限阻塞的网络读里)时,
# 需重启进程才能再次跑重任务(优先保证数据不损坏)。
_run_slot_lock = threading.Lock()
_run_slot_owner: str | None = None


def try_acquire_run_slot(owner: str = "") -> bool:
    """尝试占用重任务执行槽(非阻塞)。成功返回 True 并记录持有者。

    owner: 持有者标识(调用方传 job_id), 供 release_run_slot 校验所有权。
    """
    global _run_slot_owner
    with _run_slot_lock:
        if _run_slot_owner is not None:
            return False
        _run_slot_owner = owner
        return True


def release_run_slot(owner: str | None = None) -> None:
    """释放重任务执行槽。

    owner=None 时无条件释放(兼容旧调用/测试);
    owner 非 None 时仅当它是当前持有者才释放 —— 僵尸线程 finally 里的
    误释放(持有者已换成新 job 或槽已被 reap 释放)会被忽略, 幂等不抛。
    """
    global _run_slot_owner
    with _run_slot_lock:
        if owner is not None and _run_slot_owner is not None and _run_slot_owner != owner:
            return
        _run_slot_owner = None


def _parse_utc(ts: str) -> datetime:
    """解析 start()/progress() 存的 "2026-07-04T12:00:00Z" 形式时间戳。"""
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))
