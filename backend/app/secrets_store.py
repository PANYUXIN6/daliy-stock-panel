"""Key / 凭据本地存储(§14)。

存储位置:`data/user_data/secrets.json`,权限 0600。
优先级:secrets.json > .env > 空(Free 模式)。

UI 改 Key 时只动这个文件,不动 .env。
"""
from __future__ import annotations

import copy
import json
import logging
import os
import threading
from pathlib import Path

from app.services.fs_utils import atomic_write_text

logger = logging.getLogger(__name__)

# (path, mtime_ns, size) 签名缓存 + 进程内读写锁, 防止并发 RMW 丢写。
_LOCK = threading.RLock()
_cache: dict | None = None
_cache_sig: tuple[str, int, int] | None = None
_personal_ai_cache: dict[str, tuple[tuple[int, int], dict]] = {}


def _path() -> Path:
    from app.config import settings
    p = settings.data_dir / "user_data" / "secrets.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def load() -> dict:
    """读取 secrets.json (带 mtime 签名缓存)。返回深拷贝, 调用方可自由修改。"""
    global _cache, _cache_sig
    with _LOCK:
        p = _path()
        try:
            st = p.stat()
            sig = (str(p), st.st_mtime_ns, st.st_size)
        except OSError:
            return {}
        if _cache is not None and sig == _cache_sig:
            return copy.deepcopy(_cache)
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except Exception as e:  # noqa: BLE001
            logger.warning("secrets.json malformed: %s", e)
            return {}
        if not isinstance(data, dict):
            return {}
        _cache = data
        _cache_sig = sig
        return copy.deepcopy(_cache)


def save(updates: dict) -> dict:
    """合并写入(不会清掉未提及的字段)。返回新内容。"""
    global _cache, _cache_sig
    with _LOCK:
        current = load()
        current.update({k: v for k, v in updates.items() if v is not None})
        p = _path()
        atomic_write_text(
            p, json.dumps(current, indent=2, ensure_ascii=False), mode=0o600,
        )
        _cache = None
        _cache_sig = None
        return current


def clear(*keys: str) -> dict:
    """清掉指定字段(留空清全部)。"""
    global _cache, _cache_sig
    with _LOCK:
        p = _path()
        if not p.exists():
            _cache = None
            _cache_sig = None
            return {}
        if not keys:
            p.unlink(missing_ok=True)
            _cache = None
            _cache_sig = None
            return {}
        current = load()
        for k in keys:
            current.pop(k, None)
        atomic_write_text(
            p, json.dumps(current, indent=2, ensure_ascii=False), mode=0o600,
        )
        _cache = None
        _cache_sig = None
        return current


def get_tickflow_key() -> str:
    """取当前 TickFlow Key:secrets.json 优先,否则 .env。"""
    val = load().get("tickflow_api_key")
    if val:
        return val
    from app.config import settings
    return settings.tickflow_api_key or ""


def get_ai_key() -> str:
    """取内置全局 AI Key: secrets.json 优先, 否则 .env (仅限 admin 与系统任务)。"""
    val = load().get("ai_api_key")
    if val:
        return val
    from app.config import settings
    return settings.ai_api_key or ""


def is_personal_ai_user() -> bool:
    """当前请求上下文是否属于必须自配 API Key 的非管理员账号。"""
    from app.services.user_context import current_user

    user = current_user(required=False)
    return user is not None and user.role != "admin"


def _personal_ai_path() -> Path:
    from app.services.private_storage import private_path

    p = private_path(None, "user_data", "ai_secrets.json")
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def forget_user_cache(data_dir: Path, uid: str) -> None:
    """删除用户时清理该用户的个人 AI 凭据内存缓存。"""
    from app.services.user_context import user_data_dir

    key = str(user_data_dir(data_dir, uid) / "user_data" / "ai_secrets.json")
    with _LOCK:
        _personal_ai_cache.pop(key, None)


def load_personal_ai() -> dict:
    """读取当前登录账号的个人 AI 配置(api_key / model), 权限 0600。"""
    with _LOCK:
        p = _personal_ai_path()
        cache_key = str(p)
        try:
            st = p.stat()
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            _personal_ai_cache.pop(cache_key, None)
            return {}
        cached = _personal_ai_cache.get(cache_key)
        if cached is not None and cached[0] == sig:
            return copy.deepcopy(cached[1])
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except Exception as e:  # noqa: BLE001
            logger.warning("personal ai_secrets.json malformed: %s", e)
            return {}
        if not isinstance(data, dict):
            return {}
        _personal_ai_cache[cache_key] = (sig, data)
        return copy.deepcopy(data)


def save_personal_ai(*, api_key: str | None = None, model: str | None = None) -> dict:
    """合并保存当前账号的个人 AI 配置(不会回写全局 secrets.json)。"""
    with _LOCK:
        current = load_personal_ai()
        if api_key is not None:
            current["api_key"] = api_key
        if model is not None:
            current["model"] = model
        p = _personal_ai_path()
        atomic_write_text(
            p, json.dumps(current, indent=2, ensure_ascii=False), mode=0o600,
        )
        _personal_ai_cache.pop(str(p), None)
        return copy.deepcopy(current)


def clear_personal_ai_key() -> dict:
    """清除当前账号的个人 API Key, 保留已选模型偏好。"""
    with _LOCK:
        current = load_personal_ai()
        current.pop("api_key", None)
        p = _personal_ai_path()
        atomic_write_text(
            p, json.dumps(current, indent=2, ensure_ascii=False), mode=0o600,
        )
        _personal_ai_cache.pop(str(p), None)
        return copy.deepcopy(current)


def get_personal_ai_key() -> str:
    """取当前账号个人配置的 API Key, 绝不回退到全局内置 Key。"""
    return str(load_personal_ai().get("api_key") or "").strip()


def get_personal_ai_model(default: str = "deepseek-chat") -> str:
    """取当前账号个人选择的模型, 未配置时返回默认模型。"""
    return str(load_personal_ai().get("model") or "").strip() or default


def get_effective_ai_key() -> str:
    """按当前身份解析生效 AI Key: admin/系统任务用内置 Key, 其他账号仅用个人 Key。"""
    if is_personal_ai_user():
        return get_personal_ai_key()
    return get_ai_key()


def get_ai_config(key: str, default: str = "") -> str:
    """取 AI 配置项:secrets.json 优先,否则 config。"""
    val = load().get(key)
    if val:
        return val
    from app.config import settings
    return getattr(settings, key, default) or default


def get_ai_config_int(key: str, default: int) -> int:
    """取 AI 数值配置项 (如 ai_max_output_tokens): secrets.json 优先,否则 config。"""
    val = load().get(key)
    if val is not None:
        try:
            return int(val)
        except (TypeError, ValueError):
            logger.warning("ai config %s is not an int: %r", key, val)
    from app.config import settings
    return int(getattr(settings, key, default) or default)


def get_feishu_webhook_secret() -> str:
    """Return the Feishu custom webhook signing secret stored in secrets.json."""
    return str(load().get("feishu_webhook_secret") or "")


def set_feishu_webhook_secret(secret: str) -> str:
    """Persist or clear the Feishu custom webhook signing secret in secrets.json (0600)."""
    value = str(secret or "").strip()
    if value:
        save({"feishu_webhook_secret": value})
    else:
        clear("feishu_webhook_secret")
    return value


def get_wecom_bot_secret() -> str:
    """Return the WeCom smart bot secret stored in secrets.json."""
    return str(load().get("wecom_bot_secret") or "")


def set_wecom_bot_secret(secret: str) -> str:
    """Persist or clear the WeCom smart bot secret in secrets.json (0600)."""
    value = str(secret or "").strip()
    if value:
        save({"wecom_bot_secret": value})
    else:
        clear("wecom_bot_secret")
    return value


def get_custom_webhook_secret() -> str:
    """Return the optional HMAC secret for the generic outbound webhook."""
    return str(load().get("custom_webhook_secret") or "")


def set_custom_webhook_secret(secret: str) -> str:
    """Persist or clear the generic outbound webhook HMAC secret."""
    value = (secret or "").strip()
    if value:
        save({"custom_webhook_secret": value})
    else:
        clear("custom_webhook_secret")
    return value


def get_email_smtp_password() -> str:
    """Return the SMTP password used by the email notification channel."""
    return str(load().get("email_smtp_password") or "")


def set_email_smtp_password(password: str) -> str:
    """Persist or clear the SMTP password used by email notifications."""
    value = password or ""
    if value:
        save({"email_smtp_password": value})
    else:
        clear("email_smtp_password")
    return value


def get_env_backed_secret(field: str, env_name: str) -> str:
    """取环境变量后备的密钥(插件 API Key 等):secrets.json 优先,否则环境变量。

    与 get_tickflow_key 同优先级语义:UI 写入 secrets.json 后即覆盖 .env。
    """
    val = load().get(field)
    if val:
        return str(val).strip()
    return os.environ.get(env_name, "").strip()


def mask(key: str, prefix: int = 4, suffix: int = 4) -> str:
    """脱敏显示。"""
    if not key:
        return ""
    if len(key) <= prefix + suffix:
        return "•" * len(key)
    return f"{key[:prefix]}{'•' * 6}{key[-suffix:]}"
