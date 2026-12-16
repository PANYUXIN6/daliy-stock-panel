"""当前账号 AI 配置门控状态；点数限额已下线，只检查当前账号可用密钥。"""
from __future__ import annotations

from fastapi import APIRouter

from app.services.ai_credits import get_credit_store
from app.services.ai_metering import credit_configuration_reason
from app.services.user_context import current_user

router = APIRouter(prefix="/api/ai/credits", tags=["ai-credits"])


@router.get("")
def credits():
    owner = current_user()
    is_personal = owner.role != "admin"
    status = get_credit_store(owner.data_dir).status(owner)
    reason = credit_configuration_reason()
    status["key_configured"] = reason is None
    status["requires_personal_key"] = is_personal
    if reason:
        for feature in status["features"].values():
            feature.update(available=False, reason=reason)
    return status
