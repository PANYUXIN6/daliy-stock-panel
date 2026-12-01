"""AI 助手工具的角色策略与共享配置；每次检查都读取当前会话和配置。"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Literal

from app.config import settings
from app.services.auth import AuthError, require_current_session
from app.services.fs_utils import atomic_write_text

from .catalog import TOOLS

Role = Literal["guest", "pro", "admin"]
_ROLE_LEVEL = {"guest": 0, "pro": 1, "admin": 2}
_lock = threading.RLock()
_CONFIGURATION_ERROR = "AI 助手工具权限配置无法读取，普通账号的工具已停用；请恢复默认设置或重新保存。"


def _path() -> Path:
    return settings.data_dir / "user_data" / "assistant_tool_permissions.json"


def _defaults() -> dict[str, str]:
    return {tool.name: tool.default_min_role for tool in TOOLS.values()}


def _validate(permissions: object, *, loading: bool = False) -> dict[str, str]:
    if not isinstance(permissions, dict) or (not loading and set(permissions) != set(TOOLS)):
        raise ValueError("工具权限必须完整包含当前工具，不能缺失或包含未知工具")
    result = {}
    for name, tool in TOOLS.items():
        role = permissions.get(name, tool.default_min_role)
        if not isinstance(role, str) or role not in _ROLE_LEVEL:
            raise ValueError("最低角色必须是 guest、pro 或 admin")
        if tool.locked:
            if role != "admin" and not loading:
                raise ValueError("回测与持仓提醒只能由管理员使用")
            role = "admin"
        result[name] = role
    return result


def _load() -> tuple[dict[str, str], str | None]:
    try:
        saved = json.loads(_path().read_text(encoding="utf-8"))
        if not isinstance(saved, dict) or set(saved) != {"permissions"}:
            raise ValueError("无效配置结构")
        return _validate(saved["permissions"], loading=True), None
    except FileNotFoundError:
        return _defaults(), None
    except (OSError, UnicodeError, ValueError, TypeError):
        # 已撤销权限的文件损坏时不能恢复默认授权；管理员保留修复入口。
        return dict.fromkeys(TOOLS, "admin"), _CONFIGURATION_ERROR


def _require_admin() -> None:
    if require_current_session()["role"] != "admin":
        raise AuthError("此操作仅限管理员", 403, "ADMIN_REQUIRED")


def _response(permissions: dict[str, str], error: str | None) -> dict:
    return {
        "tools": [
            {
                "name": tool.name,
                "label": tool.label,
                "description": tool.description,
                "group": tool.group,
                "min_role": permissions[tool.name],
                "default_min_role": tool.default_min_role,
                "locked": tool.locked,
                "requires_confirmation": tool.requires_confirmation,
            }
            for tool in TOOLS.values()
        ],
        "counts": {
            role: sum(_ROLE_LEVEL[permissions[tool.name]] <= level for tool in TOOLS.values())
            for role, level in _ROLE_LEVEL.items()
        },
        "configuration_error": error,
    }


def get_tool_permissions() -> dict:
    """管理员读取全部工具策略；坏配置提供可修复的保守视图。"""
    _require_admin()
    with _lock:
        permissions, error = _load()
        return _response(permissions, error)


def set_tool_permissions(permissions: dict[str, str]) -> dict:
    """管理员完整替换策略，锁定工具不允许降级。"""
    _require_admin()
    try:
        validated = _validate(permissions)
    except ValueError as exc:
        raise AuthError(str(exc), 422, "TOOL_PERMISSIONS_INVALID") from exc
    with _lock:
        # 等待其它配置写入后重验，避免已撤销的会话继续保存。
        _require_admin()
        path = _path()
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps({"permissions": validated}, ensure_ascii=False, indent=2))
        return _response(validated, None)


def allowed_tool_names() -> frozenset[str]:
    """读取最新会话角色与策略，无缓存；管理员始终拥有全部工具。"""
    role = require_current_session()["role"]
    if role == "admin":
        return frozenset(TOOLS)
    with _lock:
        permissions, _error = _load()
    level = _ROLE_LEVEL.get(role, -1)
    return frozenset(name for name, required in permissions.items() if level >= _ROLE_LEVEL[required])


def require_tool_access(name: str) -> None:
    """模型提出工具调用后重新授权；未知工具也拒绝。"""
    role = require_current_session()["role"]
    if name not in TOOLS:
        raise AuthError(f"未知工具: {name}", 403, "TOOL_ACCESS_DENIED")
    if role == "admin":
        return
    with _lock:
        permissions, _error = _load()
    minimum = permissions[name]
    if _ROLE_LEVEL.get(role, -1) >= _ROLE_LEVEL[minimum]:
        return
    if minimum == "admin":
        raise AuthError("此操作仅限管理员", 403, "ADMIN_REQUIRED")
    raise AuthError("此工具仅限 Pro 或管理员使用", 403, "TOOL_ACCESS_DENIED")
