"""SQLite account authority. No legacy shared-password credentials are imported.

Connections are short-lived: session revocation and account changes are visible to
all web/collector processes without an in-memory credential cache.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

SESSION_TTL = 7 * 24 * 3600
_ITERATIONS = 600_000
# Used only when seeding an empty account database, never as a login fallback.
_DEFAULT_ADMIN_USERNAME = "pyxadmin"
_DEFAULT_ADMIN_PASSWORD_HASH = (
    "600000$500df268429d7b07161b214768f184c1$"
    "8336ee09a45f471138b81e630e03952841fea51b7285f4df8da7391db225491b"
)


class AuthError(ValueError):
    def __init__(self, detail: str, status: int = 400, code: str = "AUTH_ERROR"):
        super().__init__(detail)
        self.detail, self.status, self.code = detail, status, code


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat()


def _password_hash(password: str) -> str:
    if not 8 <= len(password) <= 128:
        raise AuthError("密码须为 8 至 128 位")
    salt = secrets.token_bytes(16)
    hashed = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _ITERATIONS)
    return f"{_ITERATIONS}${salt.hex()}${hashed.hex()}"


def _verify(password: str, encoded: str) -> bool:
    iterations, salt, expected = encoded.split("$")
    hashed = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iterations))
    return hmac.compare_digest(hashed.hex(), expected)


def _username(value: str) -> str:
    value = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9_\-.]{3,64}", value):
        raise AuthError("用户名须为 3 至 64 位字母、数字、下划线、点或短横线")
    return value


def _role(role: str) -> str:
    if role == "admin":
        raise AuthError("管理员账号唯一，不可新增或授予管理员权限", 409)
    if role != "guest":
        raise AuthError("无效角色")
    return role


def _public(row, now: float | None = None) -> dict:
    user = {
        key: row[key]
        for key in (
            "id",
            "username",
            "role",
            "is_active",
            "is_initial_admin",
            "must_change_password",
            "created_at",
            "last_login_at",
            "last_login_ip",
            "login_count",
            "deletion_pending",
            "is_shared",
        )
    }
    user["is_active"] = bool(user["is_active"])
    user["is_initial_admin"] = bool(user["is_initial_admin"])
    user["must_change_password"] = bool(user["must_change_password"])
    user["deletion_pending"] = bool(user["deletion_pending"])
    user["is_shared"] = bool(user["is_shared"])
    return user


class AuthStore:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / "auth" / "auth.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self._connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY, username TEXT UNIQUE COLLATE NOCASE NOT NULL,
                    password_hash TEXT NOT NULL, role TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    is_initial_admin INTEGER NOT NULL DEFAULT 0,
                    must_change_password INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL,
                    last_login_at TEXT, last_login_ip TEXT, login_count INTEGER NOT NULL DEFAULT 0,
                    is_shared INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    digest TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id),
                    expires REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS sessions_user_id ON sessions(user_id);
                CREATE TABLE IF NOT EXISTS login_events (
                    id INTEGER PRIMARY KEY, user_id TEXT, username TEXT NOT NULL,
                    occurred REAL NOT NULL, ip TEXT NOT NULL, user_agent TEXT NOT NULL,
                    success INTEGER NOT NULL, reason TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS event_time ON login_events(occurred);
                CREATE TABLE IF NOT EXISTS login_limits (
                    ip TEXT PRIMARY KEY, failures INTEGER NOT NULL, until REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)
            db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(users)")}
            if "deletion_pending" not in columns:
                db.execute("ALTER TABLE users ADD COLUMN deletion_pending INTEGER NOT NULL DEFAULT 0")
            if "is_shared" not in columns:
                db.execute("ALTER TABLE users ADD COLUMN is_shared INTEGER NOT NULL DEFAULT 0")
            db.execute("UPDATE users SET role='guest' WHERE role='pro'")
            if "pro_expires_on" in columns:
                db.execute("ALTER TABLE users DROP COLUMN pro_expires_on")
            session_info = {row["name"]: row["pk"] for row in db.execute("PRAGMA table_info(sessions)")}
            if session_info.get("digest", 0) != 1:
                db.execute(
                    """
                    CREATE TABLE sessions_new (
                        digest TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL REFERENCES users(id),
                        expires REAL NOT NULL
                    )
                    """
                )
                db.execute(
                    "INSERT INTO sessions_new(digest, user_id, expires) SELECT digest, user_id, expires FROM sessions"
                )
                db.execute("DROP TABLE sessions")
                db.execute("ALTER TABLE sessions_new RENAME TO sessions")
            db.execute("CREATE INDEX IF NOT EXISTS sessions_user_id ON sessions(user_id)")
        if os.name != "nt":
            self.path.chmod(0o600)

    @contextmanager
    def _connection(self, write=False):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=30000")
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

    @staticmethod
    def _admin(db, actor_id):
        if actor_id is None:  # server-owned maintenance calls have no browser actor
            return
        actor = db.execute("SELECT * FROM users WHERE id=?", (actor_id,)).fetchone()
        if (
            not actor
            or not actor["is_active"]
            or actor["role"] != "admin"
            or actor["must_change_password"]
        ):
            raise AuthError("仅管理员可管理账号", 403)

    @staticmethod
    def _managed_user(db, uid, *, allow_deleting=False):
        row = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if not row:
            raise AuthError("账号不存在", 404)
        if row["role"] == "admin":
            raise AuthError("管理员账号受保护，不可修改权限、禁用、删除、重置密码或强制下线", 409)
        if row["deletion_pending"] and not allow_deleting:
            raise AuthError("账号正在删除，请重试彻底删除以完成清理", 409)
        return row

    def prepare_user_deletion(self, uid: str, *, actor_id: str) -> dict:
        """Persist intent before draining writers; failed cleanup remains retryable."""
        from app.services.user_context import user_data_dir
        from app.services.user_runtime import invalidate_background_active_cache

        with self._connection(True) as db:
            self._admin(db, actor_id)
            row = self._managed_user(db, uid, allow_deleting=True)
            user_data_dir(self.data_dir, uid)  # Validate the deletion boundary before changing state.
            db.execute("UPDATE users SET is_active=0,deletion_pending=1 WHERE id=?", (uid,))
            db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
            result = _public(row)
        invalidate_background_active_cache()
        return result

    def finish_user_deletion(self, uid: str, *, actor_id: str) -> None:
        """Called only after personal files and the AI ledger have been removed."""
        with self._connection(True) as db:
            self._admin(db, actor_id)
            row = self._managed_user(db, uid, allow_deleting=True)
            if not row["deletion_pending"]:
                raise AuthError("账号尚未进入删除流程", 409)
            db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
            db.execute(
                "DELETE FROM login_events WHERE user_id=? OR (user_id IS NULL AND trim(username)=? COLLATE NOCASE)",
                (uid, row["username"]),
            )
            db.execute("DELETE FROM users WHERE id=?", (uid,))

    def bootstrap(self, username: str, password: str) -> dict | None:
        with self._connection() as db:
            if db.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                return None
        username, hashed = _username(username), _password_hash(password)
        return self._bootstrap_hashed(username, hashed)

    def bootstrap_default(self) -> dict | None:
        return self._bootstrap_hashed(_DEFAULT_ADMIN_USERNAME, _DEFAULT_ADMIN_PASSWORD_HASH)

    def _bootstrap_hashed(self, username: str, hashed: str) -> dict | None:
        with self._connection(True) as db:
            if db.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                return None
            uid = uuid.uuid4().hex
            db.execute(
                "INSERT INTO users(id,username,password_hash,role,must_change_password,is_initial_admin,created_at) VALUES(?,?,?,?,0,1,?)",
                (uid, username, hashed, "admin", _iso(time.time())),
            )
            db.execute("INSERT INTO metadata(key,value) VALUES('first_admin_id',?)", (uid,))
            return _public(db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone())

    def configured(self) -> bool:
        with self._connection() as db:
            return db.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None

    def first_admin_id(self) -> str | None:
        with self._connection() as db:
            row = db.execute("SELECT value FROM metadata WHERE key='first_admin_id'").fetchone()
            return row[0] if row else None

    def get_user(self, user_id: str, *, now: float | None = None) -> dict | None:
        with self._connection() as db:
            row = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
            return _public(row, now) if row else None

    def list_active_users(self) -> list[dict]:
        with self._connection() as db:
            return [_public(row) for row in db.execute("SELECT * FROM users WHERE is_active=1")]

    def list_users(self, search="", limit=50, offset=0) -> dict:
        with self._connection() as db:
            pattern = "%" + search + "%"
            total = db.execute(
                "SELECT COUNT(*) FROM users WHERE username LIKE ?", (pattern,)
            ).fetchone()[0]
            rows = db.execute(
                "SELECT * FROM users WHERE username LIKE ? ORDER BY created_at,id LIMIT ? OFFSET ?",
                (pattern, limit, offset),
            )
            return {"users": [_public(r) for r in rows], "total": total}

    def create_user(
        self, username, password, role="guest", *, is_shared=False, actor_id=None
    ):
        from app.services.user_runtime import invalidate_background_active_cache

        username, hashed = _username(username), _password_hash(password)
        role = _role(role)
        shared = bool(is_shared)
        must_change = 0 if shared else 1
        with self._connection(True) as db:
            self._admin(db, actor_id)
            uid = uuid.uuid4().hex
            try:
                db.execute(
                    "INSERT INTO users(id,username,password_hash,role,must_change_password,is_shared,created_at) VALUES(?,?,?,?,?,?,?)",
                    (uid, username, hashed, role, must_change, int(shared), _iso(time.time())),
                )
            except sqlite3.IntegrityError:
                raise AuthError("用户名已存在", 409) from None
            result = _public(db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone())
        invalidate_background_active_cache()
        return result

    def update_user(self, uid, changes, *, actor_id=None):
        from app.services.user_runtime import invalidate_background_active_cache

        with self._connection(True) as db:
            self._admin(db, actor_id)
            row = self._managed_user(db, uid)
            role = _role(changes.get("role", row["role"]))
            active = changes.get("is_active", bool(row["is_active"]))
            was_shared = bool(row["is_shared"])
            is_shared = changes.get("is_shared", was_shared)
            must_change = 0 if is_shared else row["must_change_password"]
            db.execute(
                "UPDATE users SET role=?,is_active=?,is_shared=?,must_change_password=? WHERE id=?",
                (role, int(bool(active)), int(bool(is_shared)), must_change, uid),
            )
            if not active or (was_shared and not is_shared):
                db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
            result = _public(db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone())
        invalidate_background_active_cache()
        return result

    def reset_password(self, uid, password, *, actor_id=None):
        hashed = _password_hash(password)
        with self._connection(True) as db:
            self._admin(db, actor_id)
            row = self._managed_user(db, uid)
            must_change = 0 if row["is_shared"] else 1
            db.execute(
                "UPDATE users SET password_hash=?,must_change_password=? WHERE id=?",
                (hashed, must_change, uid),
            )
            db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))

    @staticmethod
    def _issue(db, uid, now, *, is_shared: bool = False):
        token = secrets.token_urlsafe(32)
        if is_shared:
            db.execute("DELETE FROM sessions WHERE user_id=? AND expires<=?", (uid, now))
        else:
            db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
        db.execute(
            "INSERT INTO sessions(digest,user_id,expires) VALUES(?,?,?)",
            (hashlib.sha256(token.encode()).hexdigest(), uid, now + SESSION_TTL),
        )
        return token

    def login(self, username, password, ip, user_agent):
        now = time.time()
        clean_username = username.strip()
        # 1. 无写锁读取限流与目标用户密码哈希，将高耗时 PBKDF2 移出 BEGIN IMMEDIATE 写事务。
        with self._connection() as db:
            pre_limit = db.execute("SELECT * FROM login_limits WHERE ip=?", (ip,)).fetchone()
            pre_row = db.execute("SELECT * FROM users WHERE username=?", (clean_username,)).fetchone()

        pre_rate_limited = bool(
            pre_limit and pre_limit["until"] > now and pre_limit["failures"] >= 5
        )
        checked_hash: str | None = None
        verified = False
        if not pre_rate_limited:
            if pre_row is not None:
                checked_hash = pre_row["password_hash"]
                verified = _verify(password, checked_hash)
            else:
                # Unknown accounts do equivalent hash work without persisting credentials.
                hashlib.pbkdf2_hmac(
                    "sha256", password.encode(), b"unknown-account!", _ITERATIONS
                )

        error = None
        token = None
        with self._connection(True) as db:
            db.execute("DELETE FROM login_events WHERE occurred<?", (now - 90 * 86400,))
            db.execute("DELETE FROM login_limits WHERE until<?", (now,))
            limit = db.execute("SELECT * FROM login_limits WHERE ip=?", (ip,)).fetchone()
            row = db.execute("SELECT * FROM users WHERE username=?", (clean_username,)).fetchone()
            if limit and limit["until"] > now and limit["failures"] >= 5:
                error = AuthError("登录失败次数过多，请稍后重试", 429, "RATE_LIMITED")
                reason = "rate_limited"
            else:
                # 若并发期间密码哈希被改写或账号新建，保守拒绝避免持锁重跑 PBKDF2。
                credentials_ok = bool(
                    row
                    and row["is_active"]
                    and verified
                    and row["password_hash"] == checked_hash
                )
                if not credentials_ok:
                    failures = (limit["failures"] if limit and limit["until"] > now else 0) + 1
                    db.execute(
                        "INSERT OR REPLACE INTO login_limits VALUES(?,?,?)", (ip, failures, now + 300)
                    )
                    error = AuthError("用户名或密码错误，或账号已禁用", 401, "INVALID_CREDENTIALS")
                    reason = "invalid_credentials"
                else:
                    token = self._issue(db, row["id"], now, is_shared=bool(row["is_shared"]))
                    db.execute("DELETE FROM login_limits WHERE ip=?", (ip,))
                    db.execute(
                        "UPDATE users SET login_count=login_count+1,last_login_at=?,last_login_ip=? WHERE id=?",
                        (_iso(now), ip, row["id"]),
                    )
                    reason = "success"
            db.execute(
                "INSERT INTO login_events(user_id,username,occurred,ip,user_agent,success,reason) VALUES(?,?,?,?,?,?,?)",
                (
                    row["id"] if row else None,
                    username[:64],
                    now,
                    ip[:128],
                    user_agent[:512],
                    int(error is None),
                    reason,
                ),
            )
        if error:
            raise error
        return token, self.status(token)

    def session(self, token: str | None, *, now=None) -> dict | None:
        if not token or len(token) > 256:
            return None
        now = time.time() if now is None else now
        with self._connection() as db:
            row = db.execute(
                "SELECT u.*,s.expires FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.digest=? AND s.expires>? AND u.is_active=1",
                (hashlib.sha256(token.encode()).hexdigest(), now),
            ).fetchone()
            return {"user": _public(row, now), "expires_at": _iso(row["expires"])} if row else None

    def status(self, token=None):
        session = self.session(token)
        return {
            "configured": self.configured(),
            "authenticated": bool(session),
            "user": session["user"] if session else None,
            "expires_at": session["expires_at"] if session else None,
        }

    def revoke_session(self, token):
        with self._connection(True) as db:
            db.execute(
                "DELETE FROM sessions WHERE digest=?", (hashlib.sha256(token.encode()).hexdigest(),)
            )

    def revoke_user_session(self, uid, *, actor_id=None):
        with self._connection(True) as db:
            self._admin(db, actor_id)
            self._managed_user(db, uid)
            db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))

    def change_password(self, token, old_password, new_password):
        now = time.time()
        digest = hashlib.sha256(token.encode()).hexdigest()
        # 1. 无写锁读取当前用户哈希，并在锁外完成旧密码校验与新密码 PBKDF2 派生。
        with self._connection() as db:
            pre_row = db.execute(
                "SELECT u.* FROM users u JOIN sessions s ON s.user_id=u.id WHERE s.digest=? AND s.expires>? AND u.is_active=1",
                (digest, now),
            ).fetchone()
        if not pre_row:
            raise AuthError("未登录或会话已过期", 401)
        if pre_row["is_shared"]:
            raise AuthError("共享账号不可自行修改密码，请联系管理员重置", 403, "SHARED_ACCOUNT_PASSWORD_FORBIDDEN")
        orig_hash = pre_row["password_hash"]
        if not _verify(old_password, orig_hash):
            raise AuthError("旧密码错误", 400)
        if _verify(new_password, orig_hash):
            raise AuthError("新密码不能与旧密码相同")
        hashed = _password_hash(new_password)

        # 2. 短写事务内校验会话与原哈希未并发变更后原子更新。
        with self._connection(True) as db:
            row = db.execute(
                "SELECT u.* FROM users u JOIN sessions s ON s.user_id=u.id WHERE s.digest=? AND s.expires>? AND u.is_active=1",
                (digest, time.time()),
            ).fetchone()
            if not row:
                raise AuthError("未登录或会话已过期", 401)
            if row["is_shared"]:
                raise AuthError("共享账号不可自行修改密码，请联系管理员重置", 403, "SHARED_ACCOUNT_PASSWORD_FORBIDDEN")
            if row["password_hash"] != orig_hash:
                raise AuthError("旧密码错误", 400)
            db.execute(
                "UPDATE users SET password_hash=?,must_change_password=0 WHERE id=?",
                (hashed, row["id"]),
            )
            new_token = self._issue(db, row["id"], time.time())
        return new_token, self.status(new_token)

    def login_events(self, user_id=None, limit=50, offset=0):
        with self._connection(True) as db:
            db.execute("DELETE FROM login_events WHERE occurred<?", (time.time() - 90 * 86400,))
            where, args = ("WHERE user_id=?", [user_id]) if user_id else ("", [])
            total = db.execute(f"SELECT COUNT(*) FROM login_events {where}", args).fetchone()[0]
            events = []
            for row in db.execute(
                f"SELECT * FROM login_events {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                [*args, limit, offset],
            ):
                event = dict(row)
                event["occurred_at"] = _iso(event.pop("occurred"))
                event["success"] = bool(event["success"])
                events.append(event)
            return {"events": events, "total": total}


@lru_cache(maxsize=8)
def _store_at(data_dir: Path) -> AuthStore:
    return AuthStore(data_dir)


def get_store(data_dir: Path | None = None) -> AuthStore:
    from app.config import settings

    return _store_at(Path(data_dir) if data_dir is not None else settings.data_dir)


def bootstrap_from_env() -> bool:
    from app.config import _ENV_FILE, settings

    store = get_store()
    if store.configured():
        return False
    username, password = settings.auth_admin_username, settings.auth_admin_password
    if _ENV_FILE.is_file():
        from dotenv import dotenv_values

        values = {key.upper(): value for key, value in dotenv_values(_ENV_FILE, interpolate=False).items()}
        # Match Settings' case-insensitive environment priority, including explicit
        # empty values, while preserving literal ${...} passwords from .env.
        environment = {key.upper(): value for key, value in os.environ.items()}
        username = environment.get("AUTH_ADMIN_USERNAME", values.get("AUTH_ADMIN_USERNAME") or username)
        password = environment.get("AUTH_ADMIN_PASSWORD", values.get("AUTH_ADMIN_PASSWORD") or password)
    if not username and not password:
        return store.bootstrap_default() is not None
    if not username or not password:
        raise AuthError("自定义初始管理员须同时配置 AUTH_ADMIN_USERNAME 和 AUTH_ADMIN_PASSWORD")
    return store.bootstrap(username, password) is not None


def is_configured() -> bool:
    return get_store().configured()


def is_valid_session(token: str) -> bool:
    return get_store().session(token) is not None


def require_current_session() -> dict:
    """Recheck identity before delayed user actions; captured contexts aren't credentials."""
    from app.services.user_context import current_user
    owner = current_user(required=False)
    if owner is None or not owner.session_token:
        raise AuthError("未登录或会话已过期", 401, "SESSION_INVALID")
    session = get_store(owner.data_dir).session(owner.session_token)
    if session is None or session["user"]["id"] != owner.id:
        raise AuthError("未登录或会话已过期", 401, "SESSION_INVALID")
    if session["user"]["must_change_password"]:
        raise AuthError("请先修改临时密码", 403, "PASSWORD_CHANGE_REQUIRED")
    return session["user"]
