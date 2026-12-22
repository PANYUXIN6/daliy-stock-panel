"""持久化 AI 任务与模型用量统计；点数限额已下线，只保留幂等去重与月度用量台账。"""
from __future__ import annotations

import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from app.services.ai_credit_policy import FEATURES, cny
from app.services.auth import AuthError, get_store
from app.services.user_context import UserContext

_BEIJING = ZoneInfo("Asia/Shanghai")
_current_task: ContextVar[CreditTask | None] = ContextVar("ai_credit_task", default=None)


class CreditError(RuntimeError):
    def __init__(self, detail: str, status: int = 429, code: str = "AI_COST_LIMIT"):
        super().__init__(detail)
        self.detail, self.status, self.code = detail, status, code


def _month(now: float | None = None) -> tuple[str, str]:
    local = datetime.fromtimestamp(time.time() if now is None else now, _BEIJING)
    year, month = local.year + (local.month == 12), local.month % 12 + 1
    return local.strftime("%Y-%m"), datetime(year, month, 1, tzinfo=_BEIJING).isoformat()


def _actor(owner: UserContext, now: float | None = None) -> dict:
    session = get_store(owner.data_dir).session(owner.session_token, now=now)
    if (not session or session["user"]["id"] != owner.id
            or session["user"]["must_change_password"]):
        raise AuthError("未登录、会话已过期或需要修改密码", 401, "SESSION_INVALID")
    return session["user"]


def _admin_owner(data_dir: Path, owner_id: str, now: float | None = None) -> dict:
    if not owner_id:
        raise AuthError("后台 AI 任务缺少有效管理员身份", 403, "ADMIN_REQUIRED")
    user = get_store(data_dir).get_user(owner_id, now=now)
    if not user or not user["is_active"] or user["role"] != "admin":
        raise AuthError("仅已启用的管理员可执行后台 AI 任务", 403, "ADMIN_REQUIRED")
    return user


@dataclass(frozen=True)
class CallReservation:
    id: str
    max_tokens: int | None
    reserved_micros: int


@dataclass(frozen=True)
class CreditTask:
    store: CreditStore
    id: str
    user_id: str
    period: str
    feature: str

    @property
    def started(self) -> bool:
        with self.store._connection() as db:
            return db.execute("SELECT 1 FROM credit_calls WHERE task_id=? LIMIT 1", (self.id,)).fetchone() is not None

    def reserve_call(self, input_tokens_upper: int | None, requested_max_tokens: int | None) -> CallReservation:
        if input_tokens_upper is not None and (type(input_tokens_upper) is not int or input_tokens_upper < 0):
            raise CreditError("无法核验 AI 输入预算", code="AI_METERING_UNAVAILABLE")
        with self.store._connection(True) as db:
            task = db.execute("SELECT state FROM credit_tasks WHERE id=?", (self.id,)).fetchone()
            if task is None or task["state"] != "pending":
                raise CreditError("本次 AI 任务已结束，请重新发起", 409, "AI_TASK_FINISHED")
            call = CallReservation(uuid.uuid4().hex, requested_max_tokens, 0)
            db.execute(
                "INSERT INTO credit_calls(id,task_id,input_upper,output_limit,reserved_micros,usage_state) VALUES(?,?,?,?,0,'pending')",
                (call.id, self.id, input_tokens_upper or 0, requested_max_tokens or 0),
            )
            return call

    def settle_call(self, call_id: str, actual_micros: int | None, *,
                    prompt_tokens: int | None = None, completion_tokens: int | None = None,
                    usage_reported: bool | None = None) -> None:
        with self.store._connection(True) as db:
            row = db.execute("SELECT * FROM credit_calls WHERE id=? AND task_id=?", (call_id, self.id)).fetchone()
            if row is None or row["settled"]:
                return
            valid_tokens = all(type(value) is int and value >= 0 for value in (prompt_tokens, completion_tokens))
            reported = valid_tokens and usage_reported is not False
            if not reported:
                prompt_tokens = completion_tokens = None
            usage_state = ("reported" if actual_micros is not None else "unpriced") if reported else "missing"
            if actual_micros is not None and (type(actual_micros) is not int or actual_micros < 0):
                raise CreditError("无效的模型用量", code="AI_METERING_UNAVAILABLE")
            db.execute(
                "UPDATE credit_calls SET cost_micros=?,prompt_tokens=?,completion_tokens=?,usage_state=?,settled=1 WHERE id=?",
                (actual_micros, prompt_tokens, completion_tokens, usage_state, call_id),
            )

    def finish(self, outcome: Literal["success", "failed", "cancelled"]) -> None:
        if outcome not in {"success", "failed", "cancelled"}:
            raise ValueError("未知任务终态")
        with self.store._connection(True) as db:
            row = db.execute("SELECT state FROM credit_tasks WHERE id=?", (self.id,)).fetchone()
            if row is None or row["state"] != "pending":
                return
            calls = db.execute("SELECT COUNT(*) FROM credit_calls WHERE task_id=?", (self.id,)).fetchone()[0]
            if outcome == "cancelled" and not calls:
                outcome = "failed"
            db.execute(
                "UPDATE credit_calls SET cost_micros=NULL,settled=1,usage_state='missing' WHERE task_id=? AND settled=0",
                (self.id,),
            )
            db.execute("UPDATE credit_tasks SET state=?,finished_at=? WHERE id=?", (outcome, time.time(), self.id))


class CreditStore:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / "auth" / "ai_credits.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self._connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS credit_policy (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    version INTEGER NOT NULL, rules TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS credit_tasks (
                    id TEXT PRIMARY KEY, user_id TEXT NOT NULL, request_id TEXT NOT NULL,
                    period TEXT NOT NULL, feature TEXT NOT NULL, points INTEGER NOT NULL,
                    policy_version INTEGER NOT NULL, policy_json TEXT NOT NULL,
                    budget_micros INTEGER NOT NULL, state TEXT NOT NULL,
                    created_at REAL NOT NULL, finished_at REAL,
                    UNIQUE(user_id,request_id)
                );
                CREATE INDEX IF NOT EXISTS credit_month ON credit_tasks(user_id,period,state);
                CREATE TABLE IF NOT EXISTS credit_calls (
                    id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES credit_tasks(id),
                    input_upper INTEGER NOT NULL, output_limit INTEGER NOT NULL,
                    reserved_micros INTEGER NOT NULL, cost_micros INTEGER,
                    prompt_tokens INTEGER, completion_tokens INTEGER,
                    settled INTEGER NOT NULL DEFAULT 0,
                    usage_state TEXT NOT NULL DEFAULT 'legacy'
                );
                CREATE INDEX IF NOT EXISTS credit_call_task ON credit_calls(task_id);
                CREATE TABLE IF NOT EXISTS credit_incidents (
                    user_id TEXT NOT NULL, period TEXT NOT NULL, reason TEXT NOT NULL,
                    PRIMARY KEY(user_id,period)
                );
            """)
            # 加法迁移保留既有账本。历史金额可能是预算预留，不冒充实际上报费用。
            db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(credit_calls)")}
            if "usage_state" not in columns:
                db.execute("ALTER TABLE credit_calls ADD COLUMN usage_state TEXT NOT NULL DEFAULT 'legacy'")
        if os.name != "nt":
            self.path.chmod(0o600)

    @contextmanager
    def _connection(self, write: bool = False):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def delete_user_data(self, uid: str) -> None:
        with self._connection(True) as db:
            db.execute("DELETE FROM credit_calls WHERE task_id IN (SELECT id FROM credit_tasks WHERE user_id=?)", (uid,))
            db.execute("DELETE FROM credit_tasks WHERE user_id=?", (uid,))
            db.execute("DELETE FROM credit_incidents WHERE user_id=?", (uid,))

    def usage_for_users(self, users: list[dict], *, now: float | None = None) -> dict[str, dict]:
        """管理页按本页账号批量读取，不使用目标用户会话或遍历个人文件。"""
        if not users:
            return {}
        period, _resets = _month(now)
        ids = [user["id"] for user in users]
        placeholders = ",".join("?" for _ in ids)
        with self._connection() as db:
            calls = {row["user_id"]: row for row in db.execute(f"""
                SELECT t.user_id,COUNT(*) AS total_calls,
                    COALESCE(SUM(c.prompt_tokens),0) AS prompt_tokens,
                    COALESCE(SUM(c.completion_tokens),0) AS completion_tokens,
                    SUM(CASE WHEN c.prompt_tokens IS NULL OR c.completion_tokens IS NULL THEN 1 ELSE 0 END) AS unreported_calls,
                    SUM(CASE WHEN c.prompt_tokens IS NOT NULL AND c.completion_tokens IS NOT NULL
                        AND (c.cost_micros IS NULL OR c.usage_state!='reported') THEN 1 ELSE 0 END) AS unpriced_calls,
                    COALESCE(SUM(CASE WHEN c.usage_state='reported' AND c.prompt_tokens IS NOT NULL
                        AND c.completion_tokens IS NOT NULL THEN c.cost_micros ELSE 0 END),0) AS cost
                FROM credit_tasks t JOIN credit_calls c ON c.task_id=t.id
                WHERE t.period=? AND t.user_id IN ({placeholders}) GROUP BY t.user_id
            """, [period, *ids])}
        summaries = {}
        for user in users:
            uid = user["id"]
            call = calls.get(uid)
            prompt = call["prompt_tokens"] if call else 0
            completion = call["completion_tokens"] if call else 0
            summaries[uid] = {
                "period": period,
                "prompt_tokens": prompt, "completion_tokens": completion,
                "total_tokens": prompt + completion,
                "estimated_cost_cny": cny(call["cost"] if call else 0),
                "unreported_calls": call["unreported_calls"] if call else 0,
                "unpriced_calls": call["unpriced_calls"] if call else 0,
                "total_calls": call["total_calls"] if call else 0,
            }
        return summaries

    def status(self, owner: UserContext, *, now: float | None = None) -> dict:
        user = _actor(owner, now)
        role = user["role"]
        period, _resets = _month(now)
        features = {feature: {"available": True, "reason": None} for feature in FEATURES}
        if role != "admin":
            features["market_recap"] = {"available": False, "reason": "仅管理员可运行 AI 复盘"}
        return {
            "period": period,
            "role": role,
            "unlimited": True,
            "using_personal_key": role != "admin",
            "features": features,
        }

    def _create_task_row(
        self,
        db: sqlite3.Connection,
        user_id: str,
        feature: str,
        request_id: str,
        period: str,
        now: float | None,
    ) -> CreditTask:
        duplicate = db.execute(
            "SELECT 1 FROM credit_tasks WHERE user_id=? AND request_id=?",
            (user_id, request_id),
        ).fetchone()
        if duplicate:
            raise CreditError("本次 AI 请求已处理或正在处理，请勿重复发送", 409, "AI_REQUEST_ALREADY_USED")
        task_id = uuid.uuid4().hex
        db.execute("""
            INSERT INTO credit_tasks(id,user_id,request_id,period,feature,points,policy_version,
                policy_json,budget_micros,state,created_at) VALUES(?,?,?,?,?,0,1,'{}',0,'pending',?)
        """, (task_id, user_id, request_id, period, feature, time.time() if now is None else now))
        return CreditTask(self, task_id, user_id, period, feature)

    def begin_task(self, owner: UserContext, feature: str, request_id: str | None = None,
                   *, now: float | None = None) -> CreditTask:
        _actor(owner, now)
        if feature not in FEATURES:
            raise CreditError("未知 AI 入口", 400, "AI_FEATURE_INVALID")
        request_id = request_id or uuid.uuid4().hex
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", request_id):
            raise CreditError("无效 AI 请求标识", 400, "AI_REQUEST_INVALID")
        period, _reset = _month(now)
        with self._connection(True) as db:
            _actor(owner, now)  # Recheck under the ledger lock, including during account deletion.
            return self._create_task_row(db, owner.id, feature, request_id, period, now)

    def begin_admin_background_task(
        self,
        owner_id: str,
        feature: str,
        request_id: str | None = None,
        *,
        now: float | None = None,
    ) -> CreditTask:
        """为管理员后台任务创建用量记账任务；不依赖 HTTP session_token。"""
        _admin_owner(self.data_dir, owner_id, now)
        if feature not in FEATURES:
            raise CreditError("未知 AI 入口", 400, "AI_FEATURE_INVALID")
        if request_id is None:
            request_id = uuid.uuid4().hex
        if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", request_id):
            raise CreditError("无效 AI 请求标识", 400, "AI_REQUEST_INVALID")
        period, _reset = _month(now)
        with self._connection(True) as db:
            _admin_owner(self.data_dir, owner_id, now)
            return self._create_task_row(db, owner_id, feature, request_id, period, now)

    def recover_interrupted(self) -> int:
        """仅持有执行者锁的 collector 在启动时退款；未上报用量仍为未知。"""
        with self._connection(True) as db:
            db.execute("""UPDATE credit_calls SET cost_micros=CASE WHEN reserved_micros>0 THEN reserved_micros ELSE NULL END,
                          settled=1,usage_state='missing'
                          WHERE settled=0 AND task_id IN (SELECT id FROM credit_tasks WHERE state='pending')""")
            cursor = db.execute("UPDATE credit_tasks SET state='failed',finished_at=? WHERE state='pending'", (time.time(),))
            return cursor.rowcount


@lru_cache(maxsize=8)
def get_credit_store(data_dir: Path) -> CreditStore:
    return CreditStore(Path(data_dir))


def current_credit_task() -> CreditTask | None:
    return _current_task.get()


@contextmanager
def credit_task_scope(task: CreditTask | None):
    token = _current_task.set(task)
    try:
        yield task
    finally:
        _current_task.reset(token)
