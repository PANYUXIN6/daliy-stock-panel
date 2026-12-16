"""真实 SQLite 台账验证任务幂等、重启恢复、会话权威、旧表迁移与月度用量统计。"""
import json
import sqlite3
from datetime import datetime

import pytest

from app.services import auth
from app.services.ai_credits import CreditError, CreditStore
from app.services.user_context import UserContext


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    now = datetime.fromisoformat("2026-10-31T15:59:00+00:00").timestamp()
    monkeypatch.setattr(auth.time, "time", lambda: now)
    accounts = auth.AuthStore(tmp_path)
    admin = accounts.bootstrap("admin", "initial-password")
    token, _ = accounts.login("admin", "initial-password", "test", "")
    admin_owner = UserContext(admin["id"], "admin", tmp_path, session_token=token)
    guest = accounts.create_user("guest", "initial-password")
    token, _ = accounts.login("guest", "initial-password", "test", "")
    token, _ = accounts.change_password(token, "initial-password", "changed-password")
    guest_owner = UserContext(guest["id"], "guest", tmp_path, session_token=token)
    return CreditStore(tmp_path), accounts, admin_owner, guest_owner, now


def test_task_lifecycle_and_request_id_dedup(ledger):
    store, accounts, _admin, owner, _now = ledger
    task = store.begin_task(owner, "assistant", "question-1")
    permit = task.reserve_call(1000, 1000)
    task.settle_call(permit.id, 10_000, prompt_tokens=1000, completion_tokens=100)
    task.finish("success")
    task.finish("failed")
    failed = store.begin_task(owner, "financial_analysis", "question-2")
    call = failed.reserve_call(1000, 1000)
    failed.settle_call(call.id, 8_000, prompt_tokens=1000, completion_tokens=100)
    failed.finish("failed")
    usage = store.usage_for_users([accounts.get_user(owner.id)])[owner.id]
    assert usage["total_tokens"] == 2200
    assert usage["estimated_cost_cny"] == "0.018000"
    with pytest.raises(CreditError) as duplicate:
        store.begin_task(owner, "financial_analysis", "question-2")
    assert duplicate.value.code == "AI_REQUEST_ALREADY_USED"


def test_beijing_month_and_late_finish_stay_in_original_period(ledger):
    store, accounts, _admin, owner, now = ledger
    task = store.begin_task(owner, "stock_analysis", "late-finish", now=now)
    call = task.reserve_call(None, None)
    task.settle_call(call.id, 2800, prompt_tokens=1000, completion_tokens=100)
    assert task.period == "2026-10"
    new_month = now + 120
    assert store.status(owner, now=new_month)["period"] == "2026-11"
    task.finish("failed")
    user = [accounts.get_user(owner.id)]
    assert store.usage_for_users(user, now=new_month)[owner.id]["total_tokens"] == 0
    assert store.usage_for_users(user, now=now)[owner.id]["total_tokens"] == 1100


def test_recovery_marks_pending_failed_without_inventing_usage(ledger):
    store, accounts, _admin, owner, _now = ledger
    task = store.begin_task(owner, "stock_analysis")
    task.reserve_call(1000, 1000)
    assert store.recover_interrupted() == 1
    assert store.recover_interrupted() == 0
    task.finish("success")
    usage = store.usage_for_users([accounts.get_user(owner.id)])[owner.id]
    assert usage["unreported_calls"] == usage["total_calls"] == 1
    assert usage["estimated_cost_cny"] == "0.000000"


def test_current_session_is_authority_for_role_and_revocation(ledger):
    store, accounts, admin, owner, now = ledger
    assert store.status(admin, now=now)["role"] == "admin"
    assert store.status(admin, now=now)["using_personal_key"] is False
    forged_role = UserContext(owner.id, "admin", owner.data_dir, session_token=owner.session_token)
    status = store.status(forged_role, now=now)
    assert status["role"] == "guest"
    assert status["using_personal_key"] is True
    assert status["unlimited"] is True
    accounts.revoke_session(owner.session_token)
    with pytest.raises(auth.AuthError):
        store.begin_task(owner, "assistant")


def test_only_reported_and_priced_usage_counts_as_actual_cost(ledger):
    store, accounts, _admin, owner, _now = ledger
    for cost, prompt, completion in ((None, None, None), (None, 1000, 100), (2800, 1000, 100)):
        task = store.begin_task(owner, "assistant")
        call = task.reserve_call(1000, 1000)
        task.settle_call(call.id, cost, prompt_tokens=prompt, completion_tokens=completion)
        task.finish("success")
    usage = store.usage_for_users([accounts.get_user(owner.id)])[owner.id]
    assert usage["total_tokens"] == 2200
    assert usage["total_calls"] == 3
    assert usage["unreported_calls"] == usage["unpriced_calls"] == 1
    assert usage["estimated_cost_cny"] == "0.002800"


def test_legacy_schema_migration_preserves_rows_without_claiming_reserved_cost(tmp_path):
    path = tmp_path / "auth" / "ai_credits.sqlite3"
    path.parent.mkdir()
    user_id = "a" * 32
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE credit_policy (singleton INTEGER PRIMARY KEY, version INTEGER NOT NULL, rules TEXT NOT NULL);
            CREATE TABLE credit_tasks (
                id TEXT PRIMARY KEY, user_id TEXT NOT NULL, request_id TEXT NOT NULL,
                period TEXT NOT NULL, feature TEXT NOT NULL, points INTEGER NOT NULL,
                policy_version INTEGER NOT NULL, policy_json TEXT NOT NULL,
                budget_micros INTEGER NOT NULL, state TEXT NOT NULL,
                created_at REAL NOT NULL, finished_at REAL, UNIQUE(user_id,request_id)
            );
            CREATE TABLE credit_calls (
                id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES credit_tasks(id),
                input_upper INTEGER NOT NULL, output_limit INTEGER NOT NULL,
                reserved_micros INTEGER NOT NULL, cost_micros INTEGER,
                prompt_tokens INTEGER, completion_tokens INTEGER,
                settled INTEGER NOT NULL DEFAULT 0
            );
        """)
        db.execute("INSERT INTO credit_policy VALUES(1,7,?)", (json.dumps({"legacy": True}),))
        db.execute("""INSERT INTO credit_tasks VALUES(
            'legacy-task',?,'legacy-request','2026-10','assistant',3,7,'{}',60000,'success',1,2
        )""", (user_id,))
        db.execute("INSERT INTO credit_calls VALUES('legacy-tokens','legacy-task',1000,1000,60000,60000,1000,100,1)")
        db.execute("INSERT INTO credit_calls VALUES('legacy-missing','legacy-task',1000,1000,60000,60000,NULL,NULL,1)")

    migrated = CreditStore(tmp_path)
    with sqlite3.connect(path) as db:
        preserved = db.execute("""SELECT id,cost_micros,prompt_tokens,completion_tokens,usage_state
                                  FROM credit_calls ORDER BY id""").fetchall()
    assert preserved == [
        ("legacy-missing", 60000, None, None, "legacy"),
        ("legacy-tokens", 60000, 1000, 100, "legacy"),
    ]
    now = datetime.fromisoformat("2026-10-20T12:00:00+08:00").timestamp()
    users = [{"id": user_id, "role": "guest"}]
    usage = migrated.usage_for_users(users, now=now)[user_id]
    assert usage["total_tokens"] == 1100
    assert usage["total_calls"] == 2
    assert usage["unreported_calls"] == usage["unpriced_calls"] == 1
    assert usage["estimated_cost_cny"] == "0.000000"
    assert CreditStore(tmp_path).usage_for_users(users, now=now)[user_id] == usage
