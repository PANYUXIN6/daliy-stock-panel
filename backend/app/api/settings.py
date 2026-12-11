"""设置 API — Key 配置 / 模式切换。

TickFlow / AI 密钥只由后端管理，网页仅查询状态及修改非密钥选项。
"""
from __future__ import annotations

import logging
import time
from contextlib import suppress
from typing import Literal

from apscheduler.jobstores.base import JobLookupError
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app import secrets_store
from app.data_providers.custom.config import MAX_TIMEOUT
from app.tickflow import client as tf_client
from app.tickflow.policy import (
    detect_capabilities,
    extras_caps,
    missing_caps,
    probe_log,
    tier_label,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/settings", tags=["settings"])

def _sync_financial_scheduler_caps(app_state, capset) -> None:
    """把重新探测出的能力同步给财务调度器。

    app.state.capabilities 在此已更新, 但 FinancialScheduler 在启动时捕获的是旧引用,
    需显式刷新, 否则用户升级到 Expert 后点「全部同步」仍会因调度器读旧 capset 而被拒。
    """
    fs = getattr(app_state, "financial_scheduler", None)
    if fs is None:
        return
    try:
        fs.update_capabilities(capset)
    except Exception as e:  # noqa: BLE001
        logging.getLogger(__name__).warning("update financial_scheduler capabilities failed: %s", e)


def _refresh_data_source_runtime(request: Request) -> None:
    """数据源变更在 collector 同步生效，包括启动时尚不可用的日历。"""
    from app.services import trading_day

    state = request.app.state
    capset = detect_capabilities()
    state.capabilities = capset
    _sync_financial_scheduler_caps(state, capset)
    try:
        result = trading_day.sync_calendar(state.datastore.data_dir)
        if not result.get("updated"):
            logger.warning("交易日历未更新: %s", result.get("reason"))
    except Exception:
        logger.exception("数据源更新后交易日历同步失败")


class TickflowKeyIn(BaseModel):
    api_key: str


@router.get("")
def get_settings() -> dict:
    """返回当前配置概况，不返回密钥或其片段。"""
    from app.config import settings
    from app.services.ai_provider import (
        DEEPSEEK_MODELS,
        ai_configured,
        current_ai_base_url,
        current_ai_context_window,
        current_ai_max_output_tokens,
        current_ai_model,
        current_ai_provider,
        current_ai_round_checkpoint,
        current_openai_model,
        current_openai_reasoning_effort,
    )
    from app.services.user_context import current_user

    user = current_user(required=False)
    is_personal = user is not None and user.role != "admin"
    ai_provider = current_ai_provider()
    has_ai_key = bool(secrets_store.get_effective_ai_key())

    if is_personal:
        return {
            "mode": tf_client.current_mode(),
            "tier_label": tier_label(),
            "ai_provider": ai_provider,
            "ai_base_url": current_ai_base_url(),
            "ai_api_key_masked": "",
            "has_ai_key": has_ai_key,
            "ai_configured": ai_configured(ai_provider),
            "ai_model": current_ai_model(),
            "ai_key_scope": "personal",
            "deepseek_models": list(DEEPSEEK_MODELS),
            "ai_max_output_tokens": current_ai_max_output_tokens(),
            "ai_context_window": current_ai_context_window(),
            "ai_round_checkpoint": current_ai_round_checkpoint(),
        }

    key = secrets_store.get_tickflow_key()
    return {
        "mode": tf_client.current_mode(),
        "tickflow_api_key_masked": "",
        "has_tickflow_key": bool(key),
        "tier_label": tier_label(),
        "current_endpoint": tf_client.current_endpoint(),
        "probe_log": probe_log(),
        "missing_caps": missing_caps(),
        "extras_caps": extras_caps(),
        # AI 配置
        "ai_provider": ai_provider,
        "ai_base_url": current_ai_base_url(),
        "ai_api_key_masked": "",
        "has_ai_key": has_ai_key,
        "ai_configured": ai_configured(ai_provider),
        "ai_model": current_ai_model(),
        "ai_openai_model": current_openai_model(),
        "ai_reasoning_effort": current_openai_reasoning_effort(),
        "ai_key_scope": "builtin",
        "deepseek_models": list(DEEPSEEK_MODELS),
        "ai_user_agent": secrets_store.get_ai_config("ai_user_agent", settings.ai_user_agent),
        "ai_max_output_tokens": current_ai_max_output_tokens(),
        "ai_context_window": current_ai_context_window(),
        "ai_round_checkpoint": current_ai_round_checkpoint(),
    }


class SwitchEndpointIn(BaseModel):
    url: str


@router.post("/switch_endpoint")
def switch_endpoint(req: SwitchEndpointIn, request: Request) -> dict:
    """切换 TickFlow 端点并立即生效。

    端点切换仅对付费档(starter+,走 api.tickflow.org)有意义;
    none/free 档运行在 free-api 服务器,无付费端点权限,禁止切换。
    """
    # none/free 档没有付费端点权限,禁止切换
    if tf_client.current_mode() != "api_key":
        return {"ok": False, "error": "当前档位无法切换端点,仅付费套餐(Starter+)支持"}

    url = req.url.strip().rstrip("/")
    if not url.startswith("https://"):
        return {"ok": False, "error": "仅支持 HTTPS 端点"}

    # 持久化到 secrets.json
    secrets_store.save({"tickflow_base_url": url})
    # 重置客户端，下次调用自动用新端点
    tf_client.reset_clients()

    return {
        "ok": True,
        "current_endpoint": tf_client.current_endpoint(),
    }


@router.post("/tickflow-key")
def save_tickflow_key(req: TickflowKeyIn, request: Request) -> dict:
    """旧客户端的密钥写入入口明确拒绝，避免改写后端凭据。"""
    raise HTTPException(status_code=403, detail="TickFlow API Key 由后端配置，请修改后端 .env 后重启服务")


@router.delete("/tickflow-key")
def clear_tickflow_key(request: Request) -> dict:
    """网页不能清除后端管理的密钥。"""
    raise HTTPException(status_code=403, detail="TickFlow API Key 由后端配置，不能在网页清除")


class AiSettingsIn(BaseModel):
    provider: str = "openai_compat"
    base_url: str = ""
    api_key: str | None = None
    model: str = ""
    reasoning_effort: str = Field(default="high", max_length=64)
    user_agent: str = ""
    max_output_tokens: int | None = None   # 输出上限, 钳制所有任务的 max_tokens
    context_window: int | None = None      # 输入上下文窗口上限 (约 token)
    round_checkpoint: int | None = None    # 助手工具轮次检查点; 0=不检查


@router.post("/ai")
def save_ai_settings(req: AiSettingsIn) -> dict:
    """保存 AI 非密钥选项；密钥由后端环境配置提供。"""
    if req.provider not in {"openai", "openai_compat"}:
        raise HTTPException(status_code=403, detail="仅支持模型 API，本地 Codex CLI 模式已停用")
    if req.api_key is not None:
        raise HTTPException(status_code=403, detail="AI API Key 由后端配置，请修改后端 .env 后重启服务")
    from app.config import settings
    from app.services.ai_provider import (
        OPENAI_PROVIDER,
        ai_configured,
        current_ai_context_window,
        current_ai_max_output_tokens,
        current_ai_model,
        current_ai_provider,
        current_ai_round_checkpoint,
        current_openai_model,
        current_openai_reasoning_effort,
    )

    updates: dict = {}
    if req.provider:
        updates["ai_provider"] = req.provider
        settings.ai_provider = req.provider
    if req.base_url:
        updates["ai_base_url"] = req.base_url
        settings.ai_base_url = req.base_url
    if req.model:
        updates["ai_model"] = req.model
        settings.ai_model = req.model
    if req.provider == OPENAI_PROVIDER:
        updates["ai_reasoning_effort"] = req.reasoning_effort.strip()
    # user_agent 允许清空(回到默认浏览器 UA),故无条件持久化
    updates["ai_user_agent"] = req.user_agent
    settings.ai_user_agent = req.user_agent

    # 输出上限 / 输入上下文窗口 (数值配置, 缺省保持原值)
    if req.max_output_tokens is not None:
        if req.max_output_tokens <= 0:
            raise HTTPException(status_code=400, detail="输出上限必须为正整数")
        updates["ai_max_output_tokens"] = req.max_output_tokens
        settings.ai_max_output_tokens = req.max_output_tokens
    if req.context_window is not None:
        if req.context_window <= 0:
            raise HTTPException(status_code=400, detail="上下文窗口必须为正整数")
        updates["ai_context_window"] = req.context_window
        settings.ai_context_window = req.context_window
    if req.round_checkpoint is not None:
        # 0=关闭检查点(不询问), 正值须 ≥5 防误填 1/2 造成每轮都弹卡
        if req.round_checkpoint != 0 and req.round_checkpoint < 5:
            raise HTTPException(status_code=400, detail="轮次检查点须为 0(不检查)或不小于 5 的整数")
        updates["ai_round_checkpoint"] = req.round_checkpoint
        settings.ai_round_checkpoint = req.round_checkpoint

    if updates:
        secrets_store.save(updates)

    provider = current_ai_provider()
    return {
        "ok": True,
        "ai_provider": provider,
        "ai_model": current_ai_model(),
        "ai_openai_model": current_openai_model(),
        "ai_reasoning_effort": current_openai_reasoning_effort(),
        "ai_configured": ai_configured(provider),
        "ai_max_output_tokens": current_ai_max_output_tokens(),
        "ai_context_window": current_ai_context_window(),
        "ai_round_checkpoint": current_ai_round_checkpoint(),
    }


@router.delete("/ai")
def clear_ai_settings() -> dict:
    """保留旧路由并拒绝清除，防止网页破坏后端 AI 凭据。"""
    raise HTTPException(status_code=403, detail="AI 密钥由后端配置，不能在网页清空；请修改后端配置")


class PersonalAiSettingsIn(BaseModel):
    model: str | None = None
    api_key: str | None = None


def _require_personal_ai_account() -> None:
    from app.services.user_context import current_user

    user = current_user(required=False)
    if user is None or user.role == "admin":
        raise HTTPException(
            status_code=403,
            detail="管理员账号使用后端内置 AI 配置，请在后端 .env 管理 API Key",
        )


@router.put("/personal-ai")
def save_personal_ai_settings(req: PersonalAiSettingsIn) -> dict:
    """保存非管理员账号的个人 DeepSeek 模型与 API Key。"""
    _require_personal_ai_account()
    from app.services.ai_provider import (
        DEEPSEEK_BASE_URL,
        DEEPSEEK_MODELS,
        OPENAI_COMPAT_PROVIDER,
        ai_configured,
        current_ai_model,
    )

    model: str | None = None
    if req.model is not None:
        model = req.model.strip()
        if model not in DEEPSEEK_MODELS:
            raise HTTPException(
                status_code=400,
                detail=f"不支持的 DeepSeek 模型，可选: {', '.join(DEEPSEEK_MODELS)}",
            )

    api_key: str | None = None
    if req.api_key is not None:
        api_key = req.api_key.strip()
        if not api_key:
            raise HTTPException(status_code=400, detail="请输入有效的 DeepSeek API Key")
        if (
            len(api_key) > 512
            or not api_key.isascii()
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in api_key)
        ):
            raise HTTPException(
                status_code=400,
                detail="DeepSeek API Key 格式无效，仅支持无空白的 ASCII 字符",
            )

    if model is not None or api_key is not None:
        secrets_store.save_personal_ai(api_key=api_key, model=model)

    has_key = bool(secrets_store.get_personal_ai_key())
    return {
        "ok": True,
        "ai_provider": OPENAI_COMPAT_PROVIDER,
        "ai_base_url": DEEPSEEK_BASE_URL,
        "ai_model": current_ai_model(),
        "has_ai_key": has_key,
        "ai_configured": ai_configured(),
        "ai_key_scope": "personal",
        "deepseek_models": list(DEEPSEEK_MODELS),
    }


@router.delete("/personal-ai")
def clear_personal_ai_settings() -> dict:
    """清除非管理员账号的个人 DeepSeek API Key，保留已选模型。"""
    _require_personal_ai_account()
    from app.services.ai_provider import (
        DEEPSEEK_BASE_URL,
        DEEPSEEK_MODELS,
        OPENAI_COMPAT_PROVIDER,
        current_ai_model,
    )

    secrets_store.clear_personal_ai_key()
    return {
        "ok": True,
        "ai_provider": OPENAI_COMPAT_PROVIDER,
        "ai_base_url": DEEPSEEK_BASE_URL,
        "ai_model": current_ai_model(),
        "has_ai_key": False,
        "ai_configured": False,
        "ai_key_scope": "personal",
        "deepseek_models": list(DEEPSEEK_MODELS),
    }


@router.get("/ai/sponsor-models")
async def list_sponsor_models() -> dict:
    """代理获取 RunningHub 的模型列表。

    其网关按 Origin 头过滤: 浏览器跨域请求只会拿到国产模型子集,
    服务端请求无 Origin 头可取全量, 故由后端代理转发。
    """
    import httpx

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            res = await client.get("https://llm.runninghub.ai/v1/models")
            res.raise_for_status()
            data = res.json()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"获取模型列表失败: {exc}") from exc
    models = sorted({
        item.get("id") for item in data.get("data", [])
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]
    })
    return {"models": models}


# ===== 偏好设置 =====

def _realtime_allowed() -> bool:
    """当前档位是否允许实时行情(none/free 不允许)。"""
    from app.services.quote_service import QuoteService
    return QuoteService.is_realtime_allowed()


def _minute_history_days() -> int | None:
    """当前分钟源的 1 分钟历史深度(交易日); None = 深历史(tickflow 基准)。

    自定义源可通过 minute_history_days 声明可查询的交易日数。
    前端分时档位/默认值据此收窄。
    """
    from app.services import kline_sync, preferences
    provider_name = preferences.get_minute_data_provider()
    provider = kline_sync._resolve_minute_provider(provider_name)
    return getattr(provider, "minute_history_days", None)


class MinuteSyncPrefs(BaseModel):
    minute_sync_enabled: bool
    minute_sync_days: int = 5
    # 单段大小(交易日),None 表示不修改现有值。范围 [5, 30],默认 20。
    minute_sync_segment_days: int | None = None


class OrdinaryMinutePrefs(BaseModel):
    enabled: bool


class DataProvidersIn(BaseModel):
    fund_nav_provider: str | None = None
    daily_data_provider: str | None = None
    adj_factor_provider: str | None = None
    minute_data_provider: str | None = None
    full_minute_data_provider: str | None = None
    depth5_data_provider: str | None = None
    realtime_data_provider: str | None = None
    financial_data_provider: str | None = None


class PluginKeyIn(BaseModel):
    plugin: str
    api_key: str


class DataSourceJobTimeoutPrefs(BaseModel):
    data_source_job_timeout_s: int = Field(ge=60)
    data_source_long_job_timeout_s: int = Field(ge=60)


class MinuteBatchCompressPrefs(BaseModel):
    minute_batch_compress: bool


class DailyBatchCompressPrefs(BaseModel):
    daily_batch_compress: bool


class DatasetFieldMapItem(BaseModel):
    source: str
    target: str


class DatasetConfigIn(BaseModel):
    url: str
    method: str = "GET"
    batch: int | None = None
    rpm: int | None = None
    response_path: str = ""
    field_map: dict[str, str] = {}
    transforms: dict[str, str] = {}
    symbols_param: str = "symbols"
    start_param: str = "start_time"
    end_param: str = "end_time"
    asset_type_param: str | None = None
    freq_param: str | None = None
    timeout: float | None = Field(
        default=None,
        gt=0,
        le=MAX_TIMEOUT,
        allow_inf_nan=False,
    )


class AuthConfigIn(BaseModel):
    type: str = "none"
    token_env: str | None = None
    header: str = "Authorization"
    param: str = "token"


class CustomSourceIn(BaseModel):
    name: str
    display_name: str = ""
    auth: AuthConfigIn = AuthConfigIn()
    datasets: dict[str, DatasetConfigIn] = {}


class CustomSourceTestIn(BaseModel):
    provider: str
    dataset: str
    symbols: list[str] | None = None
    config: CustomSourceIn | None = None


@router.get("/preferences")
def get_preferences() -> dict:
    """返回用户偏好设置。"""
    from app.services import preferences
    from app.services.user_context import current_user

    user = current_user(required=False)
    is_admin = user is None or user.role == "admin"

    with preferences.snapshot() as raw_prefs:
        # 普通用户与管理员共用的个人偏好 + 能力路由只读字段
        result: dict = {
            "realtime_quotes_enabled": preferences.get_realtime_quotes_enabled(),
            "realtime_allowed": _realtime_allowed(),
            "watchlist_groups_in_nav": preferences.get_watchlist_groups_in_nav(),
            "ordinary_minute_enabled": preferences.get_ordinary_minute_enabled(),
            "daily_data_provider": preferences.get_daily_data_provider(),
            "adj_factor_provider": preferences.get_adj_factor_provider(),
            "minute_data_provider": preferences.get_minute_data_provider(),
            "full_minute_data_provider": preferences.get_full_minute_data_provider(),
            "minute_history_days": _minute_history_days(),
            "depth5_data_provider": preferences.get_depth5_data_provider(),
            "realtime_data_provider": preferences.get_realtime_data_provider(),
            "financial_data_provider": preferences.get_financial_provider(),
            "fund_nav_provider": preferences.get_fund_nav_provider(),
            "watchlist_columns": preferences.get_watchlist_columns(),
            "stock_info_bar_fields": raw_prefs.get("stock_info_bar_fields"),
            "screener_result_columns": preferences.get_screener_result_columns(),
            "sse_refresh_pages": preferences.get_sse_refresh_pages(),
            "strategy_monitor_enabled": preferences.get_strategy_monitor_enabled(),
            "strategy_monitor_ids": preferences.get_strategy_monitor_ids(),
            "webhook_enabled_default": preferences.get_webhook_enabled_default(),
            "webhook_default_channels": preferences.get_webhook_default_channels(),
            "monitor_ext_fields": preferences.get_monitor_ext_fields(),
            "nav_order": preferences.get_nav_order(),
            "nav_hidden": preferences.get_nav_hidden(),
            "dashboard_layout": preferences.get_dashboard_layout(),
            "screener_auto_run": preferences.get_screener_auto_run(),
        }
        if not is_admin:
            return result

        feishu_secret = preferences.get_feishu_webhook_secret()
        wecom_bot_secret = preferences.get_wecom_bot_secret()
        result.update({
            "minute_sync_enabled": preferences.get_minute_sync_enabled(),
            "minute_sync_days": preferences.get_minute_sync_days(),
            "minute_sync_segment_days": preferences.get_minute_sync_segment_days(),
            "minute_refresh_enabled": preferences.get_minute_refresh_enabled(),
            "minute_refresh_interval": preferences.get_minute_refresh_interval(),
            "data_source_job_timeout_s": preferences.get_data_source_job_timeout_s(),
            "data_source_long_job_timeout_s": preferences.get_data_source_long_job_timeout_s(),
            "minute_batch_compress": preferences.get_minute_batch_compress(),
            "daily_batch_compress": preferences.get_daily_batch_compress(),
            **preferences.get_realtime_quote_scope(),
            "pipeline_pull_a_share": preferences.get_pipeline_pull_a_share(),
            "pipeline_pull_etf": preferences.get_pipeline_pull_etf(),
            "pipeline_pull_index": preferences.get_pipeline_pull_index(),
            "pipeline_regime_enabled": preferences.get_pipeline_regime_enabled(),
            "regime_batch_days": preferences.get_regime_batch_days(),
            "regime_warmup_days": preferences.get_regime_warmup_days(),
            "pipeline_index_symbols": preferences.get_pipeline_index_symbols(),
            "pipeline_schedule": preferences.get_pipeline_schedule(),
            "instruments_schedule": preferences.get_instruments_schedule(),
            "enriched_batch_size": preferences.get_enriched_batch_size(),
            "index_daily_batch_size": preferences.get_index_daily_batch_size(),
            "feishu_webhook_url": preferences.get_feishu_webhook_url(),
            "feishu_webhook_secret": secrets_store.mask(feishu_secret) if feishu_secret else "",
            "feishu_webhook_secret_set": bool(feishu_secret),
            "wecom_webhook_url": preferences.get_wecom_webhook_url(),
            "custom_webhook_url": preferences.get_custom_webhook_url(),
            "custom_webhook_secret_set": bool(secrets_store.get_custom_webhook_secret()),
            "email_smtp_config": preferences.get_email_smtp_config(),
            "email_smtp_password_set": bool(secrets_store.get_email_smtp_password()),
            "wecom_bot_id": preferences.get_wecom_bot_id(),
            "wecom_bot_secret": secrets_store.mask(wecom_bot_secret) if wecom_bot_secret else "",
            "wecom_bot_secret_set": bool(wecom_bot_secret),
            "wecom_bot_enabled": preferences.get_wecom_bot_enabled(),
            "minute_intraday_refresh": preferences.get_minute_intraday_refresh(),
            "minute_intraday_refresh_interval": preferences.get_minute_intraday_refresh_interval(),
            "limit_ladder_monitor_enabled": preferences.get_limit_ladder_monitor_enabled(),
            "depth_polling_interval": preferences.get_depth_polling_interval(),
            "depth_finalize_time": preferences.get_depth_finalize_time(),
            "review_schedule": preferences.get_review_schedule(),
            "review_push_channels": preferences.get_review_push_channels(),
            "review_push_mode": preferences.get_review_push_mode(),
        })
        return result


@router.get("/data-sources")
def list_data_sources() -> dict:
    """列出已加载的数据源 (内置 / 插件 / 用户自定义)。"""
    from app.data_providers import custom as custom_sources
    return {
        "builtin": [{"name": "tickflow", "display_name": "TickFlow", "datasets": ["daily", "adj_factor", "realtime", "minute"]}],
        "plugins": custom_sources.list_plugins(),
        "custom": custom_sources.list_sources(),
        "errors": custom_sources.errors(),
        "config_dir": str(custom_sources.data_sources_dir()),
    }


@router.get("/capability-matrix")
def get_capability_matrix() -> dict:
    """能力 x 源路由矩阵: 能力注册表 + 各源能力声明 + 当前路由偏好, 设置页一次拉全。

    偏好值经 preferences getters 注入 (自带合法源校验, 非法值回退默认),
    TickFlow 当前档位由 tickflow policy 注入 (候选按档位过滤),
    组装逻辑在 data_providers.capabilities, 本层保持薄。
    """
    from app.data_providers.capabilities import build_capability_matrix
    from app.services import preferences
    from app.tickflow import policy

    return build_capability_matrix(
        {
            "realtime_data_provider": preferences.get_realtime_data_provider(),
            "daily_data_provider": preferences.get_daily_data_provider(),
            "minute_data_provider": preferences.get_minute_data_provider(),
            "full_minute_data_provider": preferences.get_full_minute_data_provider(),
            "depth5_data_provider": preferences.get_depth5_data_provider(),
            "adj_factor_provider": preferences.get_adj_factor_provider(),
            "financial_data_provider": preferences.get_financial_provider(),
            "fund_nav_provider": preferences.get_fund_nav_provider(),
        },
        tickflow_tier=policy.base_tier_name(),
    )


@router.post("/plugin-key")
def save_plugin_key(req: PluginKeyIn, request: Request) -> dict:
    """保存插件 API Key(先探后存, 对齐 /tickflow-key 语义)。

    流程: probe_plugin_key 用候选 Key 实探 → 有效才写 secrets.json
    ({plugin}_api_key, 优先级高于 .env) → load_all 重扫, 插件即刻变为可切换。
    """
    from app.data_providers import custom as custom_sources

    name = req.plugin.strip().lower()
    key = req.api_key.strip()
    if not key:
        return {"ok": False, "error": "key empty"}
    ok, message = custom_sources.probe_plugin_key(name, key)
    if not ok:
        return {"ok": False, "reason": "invalid", "error": message}
    secrets_store.save({f"{name}_api_key": key})
    custom_sources.load_all()
    _refresh_data_source_runtime(request)
    status = next((p for p in custom_sources.list_plugins() if p["name"] == name), None)
    return {
        "ok": True,
        "api_key_masked": secrets_store.mask(key),
        "plugin_available": bool(status and status.get("available")),
        "plugin": status,
    }


@router.delete("/plugin-key/{name}")
def clear_plugin_key(name: str, request: Request) -> dict:
    """清除插件的界面配置 Key(secrets.json);.env 里的同名变量仍然生效。"""
    from app.data_providers import custom as custom_sources

    manifest = custom_sources.plugin_manifest(name)
    if manifest is None or not custom_sources.is_builtin(name):
        raise HTTPException(status_code=404, detail=f"插件 '{name}' 不存在")
    if not manifest.get("api_key_env"):
        raise HTTPException(status_code=400, detail=f"插件 '{name}' 不支持在界面配置 Key")
    secrets_store.clear(f"{name.lower()}_api_key")
    custom_sources.load_all()
    _refresh_data_source_runtime(request)
    status = next((p for p in custom_sources.list_plugins() if p["name"] == name), None)
    return {
        "ok": True,
        "plugin_available": bool(status and status.get("available")),
        "plugin": status,
    }


@router.post("/data-sources/reload")
def reload_data_sources(request: Request) -> dict:
    """重新加载 data_sources/*.yaml。"""
    from app.data_providers import custom as custom_sources
    custom_sources.load_all()
    _refresh_data_source_runtime(request)
    return list_data_sources()


@router.post("/plugins/{name}/install")
def install_plugin(name: str, request: Request) -> dict:
    """安装指定插件的依赖 (npm install / pip install), 完成后重新扫描。

    根据 plugin.yaml 的 runtime 字段决定安装方式。安装可能耗时较长 (网络下载),
    客户端需设较长超时。
    """
    from app.data_providers import custom as custom_sources
    if not custom_sources.is_builtin(name):
        raise HTTPException(status_code=404, detail=f"插件 '{name}' 不存在")
    ok, message = custom_sources.install_plugin(name)
    # 无论成功失败都重新扫描, 刷新插件状态 (安装可能部分成功)
    custom_sources.load_all()
    _refresh_data_source_runtime(request)
    result = list_data_sources()
    result["install_ok"] = ok
    result["install_message"] = message
    return result


_PROVIDER_ROUTE_DEFAULTS: tuple[tuple[str, str], ...] = (
    ("daily_data_provider", "tickflow"),
    ("adj_factor_provider", "tickflow"),
    ("minute_data_provider", "tickflow"),
    ("full_minute_data_provider", "tickflow"),
    ("depth5_data_provider", "tickflow"),
    ("realtime_data_provider", "tickflow"),
    ("financial_data_provider", "tickflow"),
    ("fund_nav_provider", "fuyao"),
)


def _fallback_removed_provider_routes(removed_name: str) -> None:
    """在 custom_sources.load_all() 之前检查原始持久化路由并回退被删/卸载的数据源。"""
    from app.services import preferences

    raw = preferences.load()
    updates = {
        key: default
        for key, default in _PROVIDER_ROUTE_DEFAULTS
        if raw.get(key) == removed_name
    }
    if updates:
        preferences.save(updates)


@router.delete("/plugins/{name}/install")
def uninstall_plugin(name: str, request: Request) -> dict:
    """卸载指定插件的依赖 (删除 node_modules / pip uninstall), 完成后重新扫描。

    如果该插件当前正被使用, 自动回退到默认源。
    """
    from app.data_providers import custom as custom_sources
    if not custom_sources.is_builtin(name):
        raise HTTPException(status_code=404, detail=f"插件 '{name}' 不存在")
    ok, message = custom_sources.uninstall_plugin(name)
    _fallback_removed_provider_routes(name)
    custom_sources.load_all()
    _refresh_data_source_runtime(request)
    result = list_data_sources()
    result["uninstall_ok"] = ok
    result["uninstall_message"] = message
    return result


@router.get("/data-sources/{name}")
def get_data_source(name: str) -> dict:
    """读取一个自定义数据源的完整配置(用于前端编辑回填)。"""
    from app.data_providers import custom as custom_sources
    cfg = custom_sources.get_config_dict(name)
    if cfg is None:
        raise HTTPException(status_code=404, detail=f"数据源 '{name}' 不存在")
    return cfg


@router.post("/data-sources")
def save_data_source(req: CustomSourceIn, request: Request) -> dict:
    """创建或更新一个自定义数据源 yaml, 保存后自动 reload。

    先验后存 (对齐插件 Key 的先探后存语义): 用与加载同一套校验试建临时
    provider, 不通过直接 400 且不落盘 — 否则 YAML 写入但 load_all 校验失败,
    源从列表静默消失, 前端还弹"已保存"成功提示 (用户反馈: 全量分钟缺
    amount 映射被拒, 以为存上了)。
    """
    from app.data_providers import custom as custom_sources
    config = req.model_dump()
    config["name"] = (config.get("name") or "").lower()
    probe = None
    try:
        probe = custom_sources.create_provider(config)  # 失败自抛 ValueError(含全部校验原因)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    finally:
        if probe is not None:
            probe.close()  # 临时探针(仅校验用), 不留连接资源
    try:
        custom_sources.save_config(config["name"], config)
        custom_sources.load_all()
        _refresh_data_source_runtime(request)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return list_data_sources()


@router.delete("/data-sources/{name}")
def delete_data_source(name: str, request: Request) -> dict:
    """删除一个自定义数据源 yaml, 保存后自动 reload。

    若当前能力路由选中的就是被删的源, 先回退原始路由配置再 reload。
    """
    from app.data_providers import custom as custom_sources
    try:
        custom_sources.delete_config(name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    _fallback_removed_provider_routes(name)
    custom_sources.load_all()
    # 删除源可能触发偏好回退默认源, 同步刷新能力快照
    _refresh_data_source_runtime(request)
    return list_data_sources()


@router.post("/data-sources/test")
def test_data_source(req: CustomSourceTestIn) -> dict:
    """试拉自定义数据源，不写盘。"""
    from app.data_providers import custom as custom_sources

    temporary = req.config is not None
    provider = None
    try:
        if req.config:
            config = req.config.model_dump()
            dataset_config = config["datasets"].get(req.dataset)
            if dataset_config is None:
                raise ValueError(f"dataset '{req.dataset}' is not configured")
            config["datasets"] = {req.dataset: dataset_config}
            provider = custom_sources.create_provider(config)
        else:
            provider = custom_sources.get_provider(req.provider)
        return provider.test_dataset(req.dataset, req.symbols)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"自定义数据源测试失败: {e}") from e
    finally:
        if temporary and provider is not None:
            provider.close()


@router.put("/preferences/data-providers")
def update_data_providers(req: DataProvidersIn, request: Request) -> dict:
    """保存数据源选择。"""
    from app.services import preferences
    updates = req.model_dump(exclude_none=True)
    if updates:
        preferences.save(updates)
    # 刷新能力快照: 当前 provider 变化会改变自定义源能力增广结果 (读缓存, 无网络请求)
    _refresh_data_source_runtime(request)
    return {
        "daily_data_provider": preferences.get_daily_data_provider(),
        "adj_factor_provider": preferences.get_adj_factor_provider(),
        "minute_data_provider": preferences.get_minute_data_provider(),
        "full_minute_data_provider": preferences.get_full_minute_data_provider(),
        "depth5_data_provider": preferences.get_depth5_data_provider(),
        "realtime_data_provider": preferences.get_realtime_data_provider(),
        "financial_data_provider": preferences.get_financial_provider(),
        "fund_nav_provider": preferences.get_fund_nav_provider(),
    }


@router.put("/preferences/data-source-job-timeouts")
def update_data_source_job_timeouts(req: DataSourceJobTimeoutPrefs) -> dict:
    """保存普通与长数据后台任务的卡死判定时间。"""
    from app.services import preferences
    preferences.save(req.model_dump())
    return req.model_dump()


@router.put("/preferences/minute-batch-compress")
def update_minute_batch_compress(req: MinuteBatchCompressPrefs) -> dict:
    """保存分时详情与批量响应的 gzip 传输压缩开关。逐请求即时读取, 保存后立即生效。"""
    from app.services import preferences
    preferences.save({"minute_batch_compress": req.minute_batch_compress})
    return {"minute_batch_compress": preferences.get_minute_batch_compress()}


@router.put("/preferences/daily-batch-compress")
def update_daily_batch_compress(req: DailyBatchCompressPrefs) -> dict:
    """保存日K详情与批量响应的 gzip 传输压缩开关 (与分时独立)。逐请求即时读取。"""
    from app.services import preferences
    preferences.save({"daily_batch_compress": req.daily_batch_compress})
    return {"daily_batch_compress": preferences.get_daily_batch_compress()}


@router.get("/preferences/watchlist-columns")
def get_watchlist_columns() -> dict:
    """返回自选列表列配置。"""
    from app.services import preferences
    cols = preferences.get_watchlist_columns()
    return {"columns": cols}


class StockInfoField(BaseModel):
    id: str
    source: dict[str, str]
    label: str
    visible: bool
    align: Literal["left", "center", "right"] = "left"
    standalone: bool = False
    ext_display: dict | None = Field(None, alias="extDisplay")


class StockInfoFieldsIn(BaseModel):
    fields: list[StockInfoField]


@router.put("/preferences/stock-info-bar-fields")
def update_stock_info_fields(req: StockInfoFieldsIn) -> dict:
    from app.services import preferences

    fields = [field.model_dump(exclude_none=True, by_alias=True) for field in req.fields]
    preferences.save({"stock_info_bar_fields": fields})
    return {"stock_info_bar_fields": fields}


class NavOrderIn(BaseModel):
    nav_order: list[str]


class NavHiddenIn(BaseModel):
    nav_hidden: list[str]


@router.put("/preferences/nav-order")
def update_nav_order(req: NavOrderIn) -> dict:
    """保存左侧菜单排序（内置页面 path + 扩展分析菜单 id 的有序列表）。"""
    from app.services import preferences
    saved = preferences.set_nav_order(req.nav_order)
    return {"nav_order": saved}


@router.put("/preferences/nav-hidden")
def update_nav_hidden(req: NavHiddenIn) -> dict:
    """保存左侧菜单隐藏项。"""
    from app.services import preferences
    saved = preferences.set_nav_hidden(req.nav_hidden)
    return {"nav_hidden": saved}


class DashboardLayoutIn(BaseModel):
    """看板自定义布局; layout=null 恢复默认。"""
    layout: dict | None = None


@router.put("/preferences/dashboard-layout")
def update_dashboard_layout(req: DashboardLayoutIn) -> dict:
    """保存看板自定义布局(网格 blob); null = 清除回默认布局。"""
    from app.services import preferences
    try:
        saved = preferences.set_dashboard_layout(req.layout)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {"dashboard_layout": saved}


@router.put("/preferences/watchlist-columns")
def update_watchlist_columns(req: dict) -> dict:
    """保存自选列表列配置。"""
    from app.services import preferences
    columns = req.get("columns", [])
    saved = preferences.set_watchlist_columns(columns)
    return {"columns": saved}


@router.get("/preferences/screener-result-columns")
def get_screener_result_columns() -> dict:
    """返回策略结果列表列配置。"""
    from app.services import preferences
    cols = preferences.get_screener_result_columns()
    return {"columns": cols}


@router.put("/preferences/screener-result-columns")
def update_screener_result_columns(req: dict) -> dict:
    """保存策略结果列表列配置。"""
    from app.services import preferences
    columns = req.get("columns", [])
    saved = preferences.set_screener_result_columns(columns)
    return {"columns": saved}


@router.put("/preferences/minute-sync")
def update_minute_sync(req: MinuteSyncPrefs) -> dict:
    """保存分钟 K 同步偏好。

    minute_sync_segment_days 为可选:未传(None)时不覆盖现有值,便于开关/天数
    与段大小各自独立更新。
    """
    from app.services import preferences
    days = max(1, min(30, req.minute_sync_days))
    updates: dict = {
        "minute_sync_enabled": req.minute_sync_enabled,
        "minute_sync_days": days,
    }
    if req.minute_sync_segment_days is not None:
        updates["minute_sync_segment_days"] = max(5, min(30, req.minute_sync_segment_days))
    preferences.save(updates)
    return {
        "minute_sync_enabled": req.minute_sync_enabled,
        "minute_sync_days": days,
        "minute_sync_segment_days": preferences.get_minute_sync_segment_days(),
    }


@router.put("/preferences/ordinary-minute")
def update_ordinary_minute(req: OrdinaryMinutePrefs) -> dict:
    """保存普通分时自动采集开关，不影响手动分钟同步任务。"""
    from app.services import preferences

    preferences.save({"ordinary_minute_enabled": req.enabled})
    return {"ordinary_minute_enabled": preferences.get_ordinary_minute_enabled()}


@router.get("/minute-refresh/status")
def minute_refresh_status(request: Request) -> dict:
    """列表页可读取分钟 freshness；详细采集诊断仅向管理员返回。"""
    from app.services.user_context import current_user

    svc = getattr(request.app.state, "minute_refresh", None)
    if svc is None:
        return {"available": False}
    if current_user().role != "admin":
        return {"available": True, "healthy": svc.is_healthy()}
    return {"available": True, **svc.status()}


class RealtimeQuotesPrefs(BaseModel):
    realtime_quotes_enabled: bool


class RealtimeQuoteScopePrefs(BaseModel):
    realtime_pull_stock: bool | None = None
    realtime_pull_etf: bool | None = None


@router.put("/preferences/realtime-quotes")
def update_realtime_quotes(req: RealtimeQuotesPrefs, request: Request) -> dict:
    """保存全局实时行情开关。

    无实时能力的档位(TickFlow none/free)开关回弹强制关闭;
    starter+ 或自定义实时源(如 fuyao)为全市场实时。前端据此把开关置灰 / 回弹。
    """
    from app.services import preferences
    qs = getattr(request.app.state, "quote_service", None)
    depth_svc = getattr(request.app.state, "depth_service", None)

    def _sync_depth_polling(realtime_on: bool) -> None:
        """实时行情开关联动 depth 盘中轮询: 开→恢复(仍受监控开关/能力门控), 关→立即停。

        实时行情关闭时 enriched 停留在上一交易日, depth 轮询只会反复拉陈旧名单。
        """
        if not depth_svc:
            return
        if realtime_on:
            depth_svc.start_polling()
        else:
            depth_svc.stop_polling()

    allowed = qs.is_realtime_allowed() if qs else True
    if req.realtime_quotes_enabled and not allowed:
        # 当前档位不允许开启实时行情 — 强制关闭
        preferences.save({"realtime_quotes_enabled": False})
        if qs:
            qs.disable()
        _sync_depth_polling(False)
        return {"realtime_quotes_enabled": False, "realtime_allowed": False}
    if req.realtime_quotes_enabled:
        # 首用门禁: 本地完全无数据 (日K/enriched 均空, 与看板首用弹窗同口径) 时
        # 禁止开启 — 实时行情的展示 (enriched 底座 + 快照覆盖)、监控、连板梯队
        # 全部依赖本地数据, 空数据下轮询只是空转耗配额, 且无 instruments 维表。
        repo = getattr(request.app.state, "repo", None)
        if repo is not None and repo.latest_daily_date() is None and repo.latest_enriched_date() is None:
            raise HTTPException(
                status_code=409,
                detail="本地暂无行情数据，请先在「数据」页同步后再开启实时行情",
            )
    if req.realtime_quotes_enabled and qs and qs.is_paused():
        # 管道/数据修正运行期间禁止开启实时行情 — 防止写盘竞态
        raise HTTPException(status_code=409, detail="数据同步运行中，实时行情已临时暂停，请稍后再开启")
    preferences.save({"realtime_quotes_enabled": req.realtime_quotes_enabled})
    if qs:
        if req.realtime_quotes_enabled:
            qs.enable()
        else:
            qs.disable()
    _sync_depth_polling(req.realtime_quotes_enabled)

    return {"realtime_quotes_enabled": req.realtime_quotes_enabled, "realtime_allowed": allowed}


@router.put("/preferences/realtime-quote-scope")
def update_realtime_quote_scope(req: RealtimeQuoteScopePrefs) -> dict:
    """保存盘中实时行情范围；独立于盘后管道范围。"""
    from app.services import preferences
    cfg = req.model_dump(exclude_none=True)
    return preferences.set_realtime_quote_scope(cfg)


class WatchlistGroupsInNavPrefs(BaseModel):
    watchlist_groups_in_nav: bool


@router.put("/preferences/watchlist-groups-in-nav")
def update_watchlist_groups_in_nav(req: WatchlistGroupsInNavPrefs) -> dict:
    """保存自选分组是否显示在侧边栏开关。"""
    from app.services import preferences
    preferences.save({"watchlist_groups_in_nav": req.watchlist_groups_in_nav})
    return {"watchlist_groups_in_nav": req.watchlist_groups_in_nav}


class RealtimeMonitorConfigIn(BaseModel):
    sse_refresh_pages: dict[str, bool] | None = None
    strategy_monitor_enabled: bool | None = None
    strategy_monitor_ids: list[str] | None = None
    screener_auto_run: bool | None = None
    minute_intraday_refresh: bool | None = None
    minute_intraday_refresh_interval: int | None = None
    # 盘中分钟增量落盘 (Expert 专有) — 交易时段常驻服务, 归实时监控配置
    minute_refresh_enabled: bool | None = None
    minute_refresh_interval: int | None = None
    monitor_ext_fields: dict | None = None


@router.put("/preferences/realtime-monitor")
def update_realtime_monitor_config(req: RealtimeMonitorConfigIn, request: Request) -> dict:
    """更新实时监控配置。策略监控统一迁移为 MonitorRule,由监控引擎评估。"""
    from app.services import preferences

    cfg = req.model_dump(exclude_none=True)
    from app.services.user_context import current_user
    user = current_user(required=False)
    if (user is not None and user.role != 'admin'
            and cfg.keys() & {'strategy_monitor_enabled', 'strategy_monitor_ids', 'monitor_ext_fields'}):
        raise HTTPException(status_code=403, detail='监控设置仅限管理员修改')
    if user is not None and user.role != "admin" and cfg.keys() - preferences.PERSONAL_KEYS:
        raise HTTPException(status_code=403, detail="采集设置仅限管理员修改")
    result = preferences.set_realtime_monitor_config(cfg)

    # 策略监控开关/池变化 → 同步迁移为 type=strategy 规则 + reload 引擎
    if req.strategy_monitor_ids is not None or req.strategy_monitor_enabled is not None:
        try:
            from app.services.user_runtime import runtime_for
            from app.strategy import monitor_rules as mr_store
            runtime = runtime_for(request)
            monitor_engine = runtime.monitor_engine
            strategy_engine = runtime.strategy_engine
            data_dir = request.app.state.repo.store.data_dir
            previous_ids = {
                rule["strategy_id"] for rule in monitor_engine.rules.values()
                if rule.get("type") == "strategy"
            }
            if preferences.get_strategy_monitor_enabled():
                ids = preferences.get_strategy_monitor_ids()
                names = {s["id"]: s["name"] for s in strategy_engine.list_strategies()}
                mr_store.migrate_strategy_monitors(data_dir, ids, names)
            else:
                # 关闭策略监控: 停用偏好监控池迁移的规则
                mr_store.migrate_strategy_monitors(data_dir, [], {})
            # reload 规则到引擎
            monitor_engine.set_rules(mr_store.load_all(data_dir))
            active_ids = {
                rule["strategy_id"] for rule in monitor_engine.rules.values()
                if rule.get("type") == "strategy"
            }
            for strategy_id in previous_ids - active_ids:
                monitor_engine.invalidate_strategy_state(strategy_id)
        except Exception:
            logger.exception("strategy monitor reload failed")
            raise HTTPException(status_code=503, detail="策略监控配置已保存，但运行状态同步失败，请重试") from None

    return result


class PipelinePullTypesIn(BaseModel):
    """盘后管道拉取内容开关(A股 / ETF / 指数 独立控制)。"""
    pipeline_pull_a_share: bool | None = None
    pipeline_pull_etf: bool | None = None
    pipeline_pull_index: bool | None = None


@router.put("/preferences/pipeline-pull-types")
def update_pipeline_pull_types(req: PipelinePullTypesIn) -> dict:
    """更新盘后管道拉取内容开关。"""
    from app.services import preferences
    cfg = req.model_dump(exclude_none=True)
    return preferences.set_pipeline_pull_types(cfg)


class PipelineRegimeEnabledIn(BaseModel):
    """盘后管道是否自动计算市场环境(regime)。"""
    pipeline_regime_enabled: bool


@router.put("/preferences/pipeline-regime-enabled")
def update_pipeline_regime_enabled(req: PipelineRegimeEnabledIn) -> dict:
    """更新盘后管道 regime 自动计算开关。"""
    from app.services import preferences
    preferences.save({"pipeline_regime_enabled": bool(req.pipeline_regime_enabled)})
    return {"pipeline_regime_enabled": preferences.get_pipeline_regime_enabled()}


class RegimeBatchParamsIn(BaseModel):
    """regime 全量回填分批参数(控制内存峰值)。"""
    batch_days: int | None = None
    warmup_days: int | None = None


@router.put("/preferences/regime-batch-params")
def update_regime_batch_params(req: RegimeBatchParamsIn) -> dict:
    """更新 regime 分批参数。仅在传入字段时保存对应项(支持部分更新)。"""
    from app.services import preferences
    updates: dict = {}
    if req.batch_days is not None:
        updates["regime_batch_days"] = req.batch_days
    if req.warmup_days is not None:
        updates["regime_warmup_days"] = req.warmup_days
    if updates:
        preferences.save(updates)
    return {
        "regime_batch_days": preferences.get_regime_batch_days(),
        "regime_warmup_days": preferences.get_regime_warmup_days(),
    }


class PipelineIndexSymbolsIn(BaseModel):
    """指数自定义拉取代码(逗号/换行/空格分隔,空串表示全量)。"""
    symbols: str = ""


class MainlineFilterIn(BaseModel):
    """市场主线过滤配置(宽基/风格标签按成员数过滤 + 名称黑名单 + ST 剔除开关)。"""

    min_members: int | None = None
    max_members: int | None = None
    blacklist: list[str] | str | None = None
    exclude_st: bool | None = None


@router.put("/preferences/mainline-filter")
def update_mainline_filter(req: MainlineFilterIn) -> dict:
    """更新市场主线过滤配置。部分更新; 修改后需重算主线(POST /api/regime/mainline/recompute)生效。

    exclude_st 同步控制市场环境(regime)统计口径 — 切换后需全量重算 regime。
    """
    from app.services import preferences

    payload = req.model_dump()
    return preferences.set_mainline_filter_config(payload)


@router.put("/preferences/pipeline-index-symbols")
def update_pipeline_index_symbols(req: PipelineIndexSymbolsIn) -> dict:
    """保存指数自定义拉取代码。"""
    from app.services import preferences
    symbols = preferences.set_pipeline_index_symbols(req.symbols)
    return {"pipeline_index_symbols": symbols}


class QuoteIntervalIn(BaseModel):
    interval: float


class FeishuWebhookPrefsIn(BaseModel):
    url: str
    secret: str = ""


@router.put("/preferences/feishu-webhook")
def update_feishu_webhook(req: FeishuWebhookPrefsIn) -> dict:
    """飞书 Webhook 地址 + 签名密钥 — 全局一处配置, 所有启用推送的监控规则共用。

    - url: 传入空串表示清空配置; 非空则需为合法的飞书自定义机器人地址。
    - secret: 机器人启用了「签名校验」时填密钥, 留空表示不验签。
    """
    from app.services import preferences, webhook_adapter

    url = (req.url or "").strip()
    if url and not webhook_adapter.is_valid_feishu_url(url):
        raise HTTPException(
            status_code=400,
            detail="Webhook 地址非法, 需为飞书自定义机器人地址 "
                   "(https://open.feishu.cn/open-apis/bot/v2/hook/...)",
        )
    saved_url = preferences.set_feishu_webhook_url(url)
    existing_secret = preferences.get_feishu_webhook_secret()
    incoming_secret = None if req.secret is None else req.secret.strip()
    if incoming_secret is not None and not (
        existing_secret and incoming_secret == secrets_store.mask(existing_secret)
    ):
        saved_secret = preferences.set_feishu_webhook_secret(incoming_secret)
    else:
        saved_secret = existing_secret
    return {
        "feishu_webhook_url": saved_url,
        "feishu_webhook_secret": secrets_store.mask(saved_secret) if saved_secret else "",
        "feishu_webhook_secret_set": bool(saved_secret),
    }


class WecomWebhookPrefsIn(BaseModel):
    url: str


@router.put("/preferences/wecom-webhook")
def update_wecom_webhook(req: WecomWebhookPrefsIn) -> dict:
    """企业微信群推送 Webhook 地址 — 与飞书并列的第二推送通道。

    - url: 传入空串表示清空配置; 非空需为合法企业微信群推送 Webhook 地址, 或纯 key。
    - 用户可只填 key (webhook/send?key=xxx 的 xxx 部分), 后端自动补全为完整 URL。
    """
    from app.services import preferences, webhook_adapter

    url = (req.url or "").strip()
    if url and not webhook_adapter.is_valid_wecom_url(url):
        raise HTTPException(
            status_code=400,
            detail="Webhook 地址非法, 需为企业微信群推送 Webhook 地址 "
                   "(https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=... 或纯 key)",
        )
    saved_url = preferences.set_wecom_webhook_url(url)
    return {"wecom_webhook_url": saved_url}


class CustomWebhookPrefsIn(BaseModel):
    url: str
    # None preserves the stored secret; an explicit empty string clears it.
    secret: str | None = None


@router.put("/preferences/custom-webhook")
def update_custom_webhook(req: CustomWebhookPrefsIn) -> dict:
    """Configure the generic third-party JSON webhook and optional HMAC secret."""
    from app.services import preferences, webhook_adapter

    url = (req.url or "").strip()
    if url and not webhook_adapter.is_valid_custom_url(url):
        raise HTTPException(status_code=400, detail="Webhook 地址必须是完整的 HTTP(S) URL")
    saved_url = preferences.set_custom_webhook_url(url)
    if not saved_url:
        secrets_store.set_custom_webhook_secret("")
    elif req.secret is not None:
        secrets_store.set_custom_webhook_secret(req.secret)
    return {
        "custom_webhook_url": saved_url,
        "custom_webhook_secret_set": bool(secrets_store.get_custom_webhook_secret()),
    }


class EmailSmtpPrefsIn(BaseModel):
    host: str
    port: int = Field(default=465, ge=1, le=65535)
    security: Literal["ssl", "starttls", "none"] = "ssl"
    username: str = ""
    # None preserves the stored password; an explicit empty string clears it.
    password: str | None = None
    from_address: str = ""
    to_addresses: list[str] = Field(default_factory=list)


@router.put("/preferences/email-smtp")
def update_email_smtp(req: EmailSmtpPrefsIn) -> dict:
    """Configure the SMTP transport shared by monitor alerts and review reports."""
    from app.services import email_adapter, preferences

    host = (req.host or "").strip()
    username = (req.username or "").strip()
    from_address = (req.from_address or username).strip()
    recipients = list(dict.fromkeys(item.strip() for item in req.to_addresses if item.strip()))
    if host:
        if not from_address or not email_adapter.is_valid_email(from_address):
            raise HTTPException(status_code=400, detail="请填写有效的发件人邮箱")
        if not recipients or any(not email_adapter.is_valid_email(item) for item in recipients):
            raise HTTPException(status_code=400, detail="请至少填写一个有效的收件人邮箱")
        effective_password = (
            secrets_store.get_email_smtp_password()
            if req.password is None
            else req.password
        )
        if username and not effective_password:
            raise HTTPException(status_code=400, detail="已填写 SMTP 登录用户名, 请同时填写密码或授权码")
    else:
        username = ""
        from_address = ""
        recipients = []

    config = preferences.set_email_smtp_config({
        "host": host,
        "port": req.port,
        "security": req.security,
        "username": username,
        "from_address": from_address,
        "to_addresses": recipients,
    })
    if not host or not username:
        secrets_store.set_email_smtp_password("")
    elif req.password is not None:
        secrets_store.set_email_smtp_password(req.password)
    return {
        "email_smtp_config": config,
        "email_smtp_password_set": bool(secrets_store.get_email_smtp_password()),
    }


class WebhookTestIn(BaseModel):
    channel: Literal["feishu", "wecom", "custom", "email"]


@router.post("/preferences/webhook-test")
def test_webhook(req: WebhookTestIn) -> dict:
    """向已保存的 Webhook 地址发送一条测试消息，验证配置是否正确。

    只测试已保存的配置（与生产推送同源），不测试未保存草稿。
    未配置 / 地址非法 / 发送失败均返回 HTTP 200 + {ok: False}，
    前端统一读 detail 渲染绿/红，不抛 400。
    """
    from app.services import preferences, webhook_adapter

    title = "小帅工作台推送测试"
    body = "如果你看到这条消息，说明推送配置正确 🎉"

    if req.channel == "feishu":
        url = preferences.get_feishu_webhook_url()
        if not url:
            return {"ok": False, "detail": "尚未配置飞书 Webhook，请先保存"}
        if not webhook_adapter.is_valid_feishu_url(url):
            return {"ok": False, "detail": "已保存的飞书 Webhook 地址非法，请重新保存"}
        secret = preferences.get_feishu_webhook_secret()
        # 诊断用途单次尝试: 失败即返回, 不等生产退避重试 (~17s)
        ok = webhook_adapter.send_feishu(url, title, body, secret, max_attempts=1)
    elif req.channel == "wecom":
        url = preferences.get_wecom_webhook_url()
        if not url:
            return {"ok": False, "detail": "尚未配置企业微信 Webhook，请先保存"}
        if not webhook_adapter.is_valid_wecom_url(url):
            return {"ok": False, "detail": "已保存的企业微信 Webhook 地址非法，请重新保存"}
        ok = webhook_adapter.send_wecom(url, title, body)
    elif req.channel == "custom":
        url = preferences.get_custom_webhook_url()
        if not url:
            return {"ok": False, "detail": "尚未配置第三方 Webhook, 请先保存"}
        if not webhook_adapter.is_valid_custom_url(url):
            return {"ok": False, "detail": "已保存的第三方 Webhook 地址非法, 请重新保存"}
        ok = webhook_adapter.send_custom(
            url,
            title,
            body,
            event_type="test",
            secret=secrets_store.get_custom_webhook_secret(),
            max_attempts=1,
        )
    else:  # email
        from app.services import email_adapter

        config = preferences.get_email_smtp_config()
        if not email_adapter.is_configured(config):
            return {"ok": False, "detail": "尚未完整配置邮件 SMTP, 请先保存"}
        ok = email_adapter.send_email(
            config,
            secrets_store.get_email_smtp_password(),
            title,
            body,
            max_attempts=1,
        )

    if ok:
        return {"ok": True, "detail": "测试消息已发送, 请检查对应接收端"}
    return {"ok": False, "detail": "推送失败：网络不可达或地址/密钥不正确，详情见后端日志"}


class WecomBotPrefsIn(BaseModel):
    bot_id: str
    secret: str
    enabled: bool = True


@router.put("/preferences/wecom-bot")
def update_wecom_bot(req: WecomBotPrefsIn, request: Request) -> dict:
    """企业微信智能机器人(BotID + Secret)配置 — 长连接通道。

    保存凭证后立即重建连接(stop→start), 因每机器人仅允许 1 条长连接。
    - bot_id/secret 均传空串表示清空配置并断开连接。
    - enabled 控制是否启用长连接(凭证齐全时生效)。
    """
    from app.services import preferences

    bot_id = (req.bot_id or "").strip()
    existing_secret = preferences.get_wecom_bot_secret()
    incoming_secret = (req.secret or "").strip()
    if existing_secret and incoming_secret == secrets_store.mask(existing_secret):
        secret = existing_secret
    else:
        secret = preferences.set_wecom_bot_secret(incoming_secret)
    preferences.set_wecom_bot_id(bot_id)
    # 凭证不齐时强制关闭(避免 enabled=True 但连不上)
    enabled = req.enabled and bool(bot_id) and bool(secret)
    preferences.set_wecom_bot_enabled(enabled)

    # 立即应用: 重建连接
    bot_svc = getattr(request.app.state, "wecom_bot_service", None)
    status: dict = {}
    if bot_svc:
        bot_svc.apply_credential_change()
        status = bot_svc.status()
    return {
        "wecom_bot_id": preferences.get_wecom_bot_id(),
        "wecom_bot_secret": secrets_store.mask(secret) if secret else "",
        "wecom_bot_secret_set": bool(secret),
        "wecom_bot_enabled": preferences.get_wecom_bot_enabled(),
        "wecom_bot_status": status,
    }


class WecomBotToggleIn(BaseModel):
    enabled: bool


@router.put("/preferences/wecom-bot-toggle")
def toggle_wecom_bot(req: WecomBotToggleIn, request: Request) -> dict:
    """独立开关: 启用/禁用智能机器人长连接(不改动凭证)。

    凭证不齐时强制返回未启用(无法连接)。
    """
    from app.services import preferences

    bot_id = preferences.get_wecom_bot_id()
    secret = preferences.get_wecom_bot_secret()
    enabled = req.enabled and bool(bot_id) and bool(secret)
    preferences.set_wecom_bot_enabled(enabled)

    bot_svc = getattr(request.app.state, "wecom_bot_service", None)
    status: dict = {}
    if bot_svc:
        bot_svc.apply_credential_change()
        status = bot_svc.status()
    return {"wecom_bot_enabled": enabled, "wecom_bot_status": status}


class WebhookEnabledDefaultIn(BaseModel):
    enabled: bool


@router.put("/preferences/webhook-enabled-default")
def update_webhook_enabled_default(req: WebhookEnabledDefaultIn) -> dict:
    """新建监控规则时是否默认勾选推送 (老布尔接口, 兼容旧前端)。

    新数据模型为渠道数组 (webhook_default_channels); 此处转译为
    True→['feishu','wecom'], False→[]。新前端请改用 webhook-default-channels 接口。
    """
    from app.services import preferences

    saved = preferences.set_webhook_enabled_default(req.enabled)
    return {"webhook_enabled_default": saved}


class WebhookDefaultChannelsIn(BaseModel):
    channels: list[str]  # 多选: feishu / wecom / custom / email; 空数组=不推送


@router.put("/preferences/webhook-default-channels")
def update_webhook_default_channels(req: WebhookDefaultChannelsIn) -> dict:
    """新建监控规则时默认勾选的推送渠道 (多选)。

    作为新建规则的默认推送渠道预填, 单条规则仍可在规则编辑页独立修改。
    空数组=默认不推送。白名单外的渠道会被过滤掉。
    """
    from app.services import preferences

    saved = preferences.set_webhook_default_channels(req.channels)
    return {"webhook_default_channels": saved}


@router.put("/preferences/quote-interval")
def update_quote_interval(req: QuoteIntervalIn, request: Request) -> dict:
    """更新行情轮询间隔。"""
    qs = getattr(request.app.state, "quote_service", None)
    if not qs:
        return {"interval": max(30.0, req.interval), "min_interval": 30.0, "max_interval": 60.0}
    clamped = qs.set_interval(req.interval)
    return {
        "interval": clamped,
        "min_interval": qs.get_min_interval(),
        "max_interval": qs.MAX_INTERVAL,
    }


@router.get("/preferences/quote-interval")
def get_quote_interval(request: Request) -> dict:
    """获取当前行情轮询间隔及其上下限。"""
    qs = getattr(request.app.state, "quote_service", None)
    if not qs:
        return {"interval": 30.0, "min_interval": 30.0, "max_interval": 60.0}
    return {
        "interval": qs._interval,
        "min_interval": qs.get_min_interval(),
        "max_interval": qs.MAX_INTERVAL,
    }


class TestEndpointIn(BaseModel):
    url: str
    # 测试轮数;不传时取 endpoints.json 的 testRounds(默认 5)
    rounds: int | None = None


# 官方端点发现清单 —— 前端浏览器无法直接跨域拉取 tickflow.org/endpoints.json
# (无 CORS 头),因此由后端代理。缓存 5 分钟,失败时回退到内置列表。
ENDPOINTS_URL = "https://tickflow.org/endpoints.json"
ENDPOINTS_TTL = 300.0  # 秒

# 回退列表 —— 与官方 endpoints.json 的 endpoints[] 字段对齐。
# 当远程拉取失败时使用,保证 UI 永远有内容可显示。
_FALLBACK_ENDPOINTS: list[dict] = [
    {
        "id": "default",
        "url": "https://api.tickflow.org",
        "label": "默认端点",
        "region": "auto",
        "description": "默认端点",
        "premium": False,
    },
    {
        "id": "hk",
        "url": "https://hk-api.tickflow.org",
        "label": "香港端点",
        "region": "ap-east-1",
        "description": "备用端点，部分地区访问更稳定",
        "premium": False,
    },
    {
        "id": "sg",
        "url": "https://sg-api.tickflow.org",
        "label": "新加坡端点",
        "region": "ap-southeast-1",
        "description": "备用端点，亚太地区访问更稳定",
        "premium": False,
    },
    {
        "id": "us",
        "url": "https://us-api.tickflow.org",
        "label": "美国端点",
        "region": "us-east-1",
        "description": "备用端点，欧美地区访问更稳定",
        "premium": False,
    },
    {
        "id": "cn",
        "url": "https://139.196.55.234:50443",
        "label": "中国大陆端点（Beta）",
        "region": "cn-east-1",
        "description": "备用端点，中国大陆地区访问更稳定，目前处于测试阶段，谨慎使用",
        "premium": False,
    },
    {
        "id": "cn-premium",
        "url": "https://106.15.238.72:50443",
        "label": "中国大陆专线端点",
        "region": "cn-east-1",
        "description": "专线加速端点，需要专线加速权限（该权限包含在 Expert 及以上套餐中，也可通过自定义组合单独开通）",
        "premium": True,
    },
]

# 进程内缓存:{ "ts": float, "data": dict }
_endpoints_cache: dict = {"ts": 0.0, "data": None}


@router.get("/endpoints")
def list_endpoints() -> dict:
    """代理拉取 tickflow.org/endpoints.json 并返回规范化端点列表。

    前端无法跨域直连该 URL(无 CORS 头),故由本接口代理。带 8s 超时、
    5 分钟内存缓存,远程失败时回退到内置列表,保证 UI 始终有内容。
    返回结构与原始 endpoints.json 一致(透传 schema/version 等元信息)。
    """
    import httpx

    now = time.monotonic()
    cached = _endpoints_cache.get("data")
    if cached is not None and (now - _endpoints_cache["ts"]) < ENDPOINTS_TTL:
        return cached

    source = "remote"
    data: dict | None = None
    try:
        resp = httpx.get(ENDPOINTS_URL, timeout=8.0, follow_redirects=True)
        if resp.status_code == 200:
            parsed = resp.json()
            eps = parsed.get("endpoints")
            # 校验:必须是列表且每项含必要字段,否则视为无效
            if isinstance(eps, list) and all(
                isinstance(e, dict) and "url" in e for e in eps
            ):
                data = {
                    "version": parsed.get("version", 1),
                    "description": parsed.get(
                        "description", "TickFlow API 端点配置"
                    ),
                    "healthPath": parsed.get("healthPath", "/health"),
                    "testRounds": parsed.get("testRounds", 5),
                    "endpoints": eps,
                }
    except (httpx.HTTPError, ValueError):
        logger.warning("拉取 endpoints.json 失败，使用内置回退列表", exc_info=True)

    if data is None:
        source = "fallback"
        data = {
            "version": 1,
            "description": "TickFlow API 端点配置",
            "healthPath": "/health",
            "testRounds": 5,
            "endpoints": _FALLBACK_ENDPOINTS,
        }

    # 标记数据来源,便于前端提示(回退时显示"内置列表")。
    data["source"] = source
    _endpoints_cache["ts"] = now
    _endpoints_cache["data"] = data
    return data


async def _http_ping(url: str, timeout: float = 10.0) -> float | None:
    """单次异步 GET 请求并返回延迟(ms),失败返回 None。

    对齐官方 latency_test.py:用 /health 轻量端点测真实网络延迟,
    不携带 API Key(/health 公开)。异步实现,保证多端点并行测速不阻塞。
    """
    import httpx

    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            resp = await client.get(url)
            dt = (time.perf_counter() - t0) * 1000
            # 只把 <400 视为成功;4xx/5xx 也算"不可达"
            if resp.status_code < 400:
                return round(dt, 2)
            return None
    except (httpx.TimeoutException, httpx.ConnectError, httpx.HTTPError, OSError):
        return None


@router.post("/test_endpoint")
async def test_endpoint(req: TestEndpointIn) -> dict:
    """测试端点网络延迟:对 /health 多轮探测取中位数。

    参考 TickFlow 官方 latency_test.py:
    - 路径用 /health(公开、轻量),反映真实网络延迟而非业务接口耗时
    - 多轮探测(默认 5 轮,取自 endpoints.json 的 testRounds),间隔 0.3s
    - 返回 median/min/max/success,前端显示中位数
    - 异步实现,保证"全部测速"时多端点真正并行
    """
    import asyncio
    import statistics

    base = req.url.rstrip("/")
    # 缓存初值的 "data" 是 None(键存在, get 的默认值不生效), 端点清单未预热时要兜底
    manifest = _endpoints_cache.get("data") or {}
    rounds = max(1, min(10, req.rounds or manifest.get("testRounds", 5)))
    health_url = base + "/health"

    latencies: list[float] = []
    for _ in range(rounds):
        ms = await _http_ping(health_url)
        if ms is not None:
            latencies.append(ms)
        # 官方脚本间隔 0.3s;末轮无需等待
        await asyncio.sleep(0.3)

    success = len(latencies)
    if success == 0:
        return {
            "ok": False,
            "error": "不可达",
            "url": req.url,
            "rounds": rounds,
            "success": 0,
            "median_ms": None,
            "min_ms": None,
            "max_ms": None,
        }

    median = round(statistics.median(latencies), 2)
    return {
        "ok": True,
        "url": req.url,
        "rounds": rounds,
        "success": success,
        "median_ms": median,
        "min_ms": round(min(latencies), 2),
        "max_ms": round(max(latencies), 2),
        # 兼容旧字段:取中位数作为代表延迟
        "latency_ms": median,
    }


class PipelineScheduleIn(BaseModel):
    hour: int
    minute: int


@router.put("/preferences/pipeline-schedule")
def update_pipeline_schedule(req: PipelineScheduleIn, request: Request) -> dict:
    """保存盘后自动同步时间并立即更新调度；不早于北京时间 16:00。"""
    from app.services import preferences
    sched = preferences.set_pipeline_schedule(req.hour, req.minute)
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler:
        from apscheduler.triggers.cron import CronTrigger

        from app.services.postmarket import JOB_ID
        scheduler.reschedule_job(JOB_ID, trigger=CronTrigger(
            hour=sched["hour"], minute=sched["minute"], timezone="Asia/Shanghai",
        ))
    return sched


@router.put("/preferences/instruments-schedule")
def update_instruments_schedule(req: PipelineScheduleIn, request: Request) -> dict:
    """保存盘前标的维表调度时间并立即 reschedule。"""
    from app.services import preferences
    sched = preferences.set_instruments_schedule(req.hour, req.minute)

    from apscheduler.triggers.cron import CronTrigger
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler:
        scheduler.reschedule_job(
            "pre_market_instruments",
            trigger=CronTrigger(
                day_of_week="mon-fri",
                hour=sched["hour"],
                minute=sched["minute"],
                timezone="Asia/Shanghai",
            ),
        )
    return sched


class EnrichedBatchSizeIn(BaseModel):
    size: int


@router.put("/preferences/enriched-batch-size")
def update_enriched_batch_size(req: EnrichedBatchSizeIn) -> dict:
    """保存 enriched 全量计算批次大小。"""
    from app.services import preferences
    size = preferences.set_enriched_batch_size(req.size)
    return {"enriched_batch_size": size}


class IndexDailyBatchSizeIn(BaseModel):
    size: int


@router.put("/preferences/index-daily-batch-size")
def update_index_daily_batch_size(req: IndexDailyBatchSizeIn) -> dict:
    """保存指数日 K 同步批次大小。"""
    from app.services import preferences
    size = preferences.set_index_daily_batch_size(req.size)
    return {"index_daily_batch_size": size}


# ── 五档盘口 sealed 配置 ──────────────────────────────

class LimitLadderMonitorIn(BaseModel):
    enabled: bool


@router.put("/preferences/limit-ladder-monitor")
def update_limit_ladder_monitor(req: LimitLadderMonitorIn, request: Request) -> dict:
    """连板梯队 5 档监控开关。开启→启动 depth 轮询, 关闭→停止。"""
    from app.services import preferences
    preferences.save({"limit_ladder_monitor_enabled": req.enabled})

    # 立即应用: 启停 depth 轮询线程
    depth_svc = getattr(request.app.state, "depth_service", None)
    if depth_svc:
        depth_svc.apply_monitor_toggle(req.enabled)

    return {"limit_ladder_monitor_enabled": req.enabled}


@router.post("/preferences/limit-ladder-monitor/run")
def run_limit_ladder_fix(request: Request) -> dict:
    """立即手动修正一次真假板(拉取五档盘口 + 更新缓存)。需 Pro+。"""
    from app.tickflow.capabilities import Cap
    capset = request.app.state.capabilities
    capset.require(Cap.DEPTH5_BATCH)  # 无能力抛 CapabilityDenied(403)

    depth_svc = getattr(request.app.state, "depth_service", None)
    if not depth_svc:
        raise HTTPException(status_code=503, detail="depth 服务未初始化")
    result = depth_svc.run_once()
    # sealed 数据变了, 清看板总览缓存, 否则看板在 TTL 窗口内仍返回旧的 limit_up/fake 等
    if result.get("ok"):
        from app.api.overview import invalidate_overview_cache
        invalidate_overview_cache()
    return result


class DepthPollingIntervalIn(BaseModel):
    interval: float


@router.put("/preferences/depth-polling-interval")
def update_depth_polling_interval(req: DepthPollingIntervalIn, request: Request) -> dict:
    """保存五档盘口盘中轮询间隔(秒)。需 Pro+。"""
    from app.tickflow.capabilities import Cap
    request.app.state.capabilities.require(Cap.DEPTH5_BATCH)

    from app.services import preferences
    interval = preferences.set_depth_polling_interval(req.interval)
    return {"depth_polling_interval": interval}


class DepthFinalizeTimeIn(BaseModel):
    hour: int
    minute: int


@router.put("/preferences/depth-finalize-time")
def update_depth_finalize_time(req: DepthFinalizeTimeIn, request: Request) -> dict:
    """保留盘口时间偏好接口; 盘后定版改为手动更新。需 Pro+。"""
    from app.tickflow.capabilities import Cap
    request.app.state.capabilities.require(Cap.DEPTH5_BATCH)

    from app.services import preferences
    return preferences.set_depth_finalize_time(req.hour, req.minute)


class ReviewScheduleIn(BaseModel):
    enabled: bool
    hour: int
    minute: int


@router.put("/preferences/review-schedule")
def update_review_schedule(req: ReviewScheduleIn, request: Request) -> dict:
    """保存定时复盘调度并立即更新 APScheduler job。

    - enabled=True: 注册/更新 job(工作日定时生成复盘报告)
    - enabled=False: 移除 job(停止定时复盘)
    - 校验: 开启时若 AI Key 未配置则拒绝(复盘依赖 AI), 提示用户先配置。
    - 时间下限 15:00(A股收盘), 由 preferences 层强制。
    """
    from app.services import preferences

    if req.enabled:
        # 复盘必须有 AI Key, 否则每日报错刷日志
        from app import secrets_store
        if not secrets_store.get_ai_key():
            raise HTTPException(
                status_code=400,
                detail="复盘依赖 AI,请先在「设置 → AI」配置 API Key 后再开启定时复盘",
            )

    sched = preferences.set_review_schedule(req.enabled, req.hour, req.minute)

    # 动态操作 APScheduler job
    from app.jobs.daily_pipeline import REVIEW_JOB_ID, _register_review_job
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler:
        if sched["enabled"]:
            _register_review_job(scheduler, request.app.state.repo, sched["hour"], sched["minute"])
            logger.info("scheduled_review enabled @%02d:%02d mon-fri", sched["hour"], sched["minute"])
        else:
            with suppress(JobLookupError):
                scheduler.remove_job(REVIEW_JOB_ID)
                logger.info("scheduled_review disabled (job removed)")

    return sched


class ReviewPushIn(BaseModel):
    channels: list[str]  # 多选: feishu / wecom / custom / email; 空数组=不推送
    mode: str | None = None  # 可选: auto=归档即推 / manual=仅显式 push; 不传则不变


@router.put("/preferences/review-push")
def update_review_push(req: ReviewPushIn) -> dict:
    """复盘推送设置(渠道多选 + 触发方式)。

    纯偏好, 与定时复盘 / 实时行情完全独立, 常驻可单独设置。空数组=不推送。
    实际推送由归档端点(POST /api/market-recap/reports)与定时任务(_run_scheduled_review)
    在归档后读取渠道列表, 并按 review_push_mode 决定是否外发:
      - manual: 定时复盘只归档不推送, 手动保存需显式 push=true
      - auto: 归档即推(行为与旧逻辑一致)
    白名单外的渠道会被过滤掉, 白名单外的 mode 值回退 manual。
    """
    from app.services import preferences
    saved = preferences.set_review_push_channels(req.channels)
    mode = preferences.get_review_push_mode()
    if req.mode is not None:
        mode = preferences.set_review_push_mode(req.mode)
    return {"review_push_channels": saved, "review_push_mode": mode}
