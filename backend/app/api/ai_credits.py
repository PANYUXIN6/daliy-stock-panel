"""根据账号权限和密钥配置返回各 AI 功能的可用状态。"""
from __future__ import annotations

from fastapi import APIRouter

from app.services.ai_credits import get_credit_store
from app.services.ai_metering import credit_configuration_reason
from app.services.user_context import current_user

router = APIRouter(prefix="/api/ai/credits", tags=["ai-credits"])


@router.get("")
def credits():
    owner = current_user()
    status = get_credit_store(owner.data_dir).status(owner)
    reason = credit_configuration_reason()
    status["key_configured"] = reason is None
    status["requires_personal_key"] = status["using_personal_key"]
    if reason:
        for feature in status["features"].values():
            if feature["available"]:
                feature.update(available=False, reason=reason)
    return status
