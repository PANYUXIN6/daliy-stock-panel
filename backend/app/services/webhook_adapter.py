"""Webhook 推送适配器 — 把告警事件推送到外部 IM / 量化软件。

职责: 把后端产生的告警事件, 通过用户配置的 Webhook 地址推送到外部。
     目前支持飞书、企业微信和通用第三方 JSON Webhook。

飞书自定义机器人接入:
  1. 飞书群 → 群设置 → 群推送 Webhook → 添加「自定义机器人」
  2. 复制生成的 Webhook 地址 (形如 https://open.feishu.cn/open-apis/bot/v2/hook/xxx)
  3. (可选) 安全设置 → 启用「签名校验」, 记录签名密钥(secret)
  4. 填入设置页「飞书 Webhook」配置

设计: 失败静默降级, 绝不因推送失败阻断告警主流程 (落盘 / SSE 推送)。
     去重不在本层做, 复用 MonitorRuleEngine 的 cooldown。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlparse

logger = logging.getLogger(__name__)

# 单次推送最长字符 (飞书单条文本消息上限 30KB, 这里保守截断避免刷屏)
_MAX_LEN = 500

# 卡片消息正文最长字符 (飞书 interactive 卡片上限 30KB, 保守留余量给标题/结构)
_CARD_MAX_LEN = 28000

# 企业微信群推送 Webhook markdown 消息上限 4096 字节 (非字符; 中文每字 3 字节),
# 留余量给标题、格式符及截断提示行。
_WECOM_MD_MAX_BYTES = 4000

# 截断提示行: 正文超长被截断时追加, 引导用户回应用内查看完整内容。
_WECOM_TRUNCATED_HINT = "\n\n…内容较长已截断，更多详情请回到 TickFlow 应用内查看。"

# 飞书自定义机器人 Webhook 前缀 (用于文档与对外兼容引用)
FEISHU_HOOK_PREFIX = "https://open.feishu.cn/open-apis/bot/v2/hook/"
_FEISHU_HOST = "open.feishu.cn"
_FEISHU_PATH_PREFIX = "/open-apis/bot/v2/hook/"

_WECOM_HOST = "qyapi.weixin.qq.com"
_WECOM_PATH = "/cgi-bin/webhook/send"

_DEFAULT_MAX_ATTEMPTS = 3
_FEISHU_MAX_ATTEMPTS = _DEFAULT_MAX_ATTEMPTS
_WECOM_MAX_ATTEMPTS = _DEFAULT_MAX_ATTEMPTS
_CUSTOM_MAX_ATTEMPTS = _DEFAULT_MAX_ATTEMPTS


def _truncate(text: str) -> str:
    """截断超长文本。"""
    text = (text or "").strip()
    return text[:_MAX_LEN] + ("…" if len(text) > _MAX_LEN else "")


def is_valid_feishu_url(url: str) -> bool:
    """校验是否为合法的飞书自定义机器人 Webhook 地址。"""
    raw = (url or "").strip()
    if not raw or any(ch.isspace() for ch in raw):
        return False
    try:
        parsed = urlparse(raw)
    except ValueError:
        return False
    if (
        parsed.scheme != "https"
        or parsed.hostname != _FEISHU_HOST
        or parsed.port is not None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        return False
    if not parsed.path.startswith(_FEISHU_PATH_PREFIX):
        return False
    hook_id = parsed.path[len(_FEISHU_PATH_PREFIX):]
    return bool(hook_id) and "/" not in hook_id and hook_id not in {".", ".."}


def _gen_sign(timestamp: str, secret: str) -> str:
    """计算飞书自定义机器人签名。

    算法 (官方): 把 `timestamp + "\\n" + secret` 作为签名字符串 (key),
    用 HmacSHA256 计算空字符串的签名结果, 再 Base64 编码。
    """
    string_to_sign = f"{timestamp}\n{secret}"
    hmac_code = hmac.new(
        string_to_sign.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).digest()
    return base64.b64encode(hmac_code).decode("utf-8")


def _truncate_card(text: str) -> str:
    """截断卡片正文 (留余量给标题与卡片结构)。"""
    text = (text or "").strip()
    return text[:_CARD_MAX_LEN] + ("…" if len(text) > _CARD_MAX_LEN else "")


def _truncate_to_bytes(text: str, max_bytes: int, suffix: str = "…") -> str:
    """按 UTF-8 字节数安全截断 (不截断在多字节字符中间, 末尾补 suffix)。

    企业微信 markdown 按**字节**计长 (上限 4096), 中文每字 3 字节,
    不能用字符数截断 (len(str) 算的是字符数, 会超字节上限)。

    Args:
        max_bytes: 含 suffix 在内的总字节上限。
        suffix:    被截断时追加的结尾 (如省略号或提示行)。
    """
    text = (text or "").strip()
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    suffix_bytes = suffix.encode("utf-8")
    # 为 suffix 留出字节, 再用 errors='ignore' 丢弃被截断的尾字节, 避免半个字符
    cut = encoded[:max_bytes - len(suffix_bytes)]
    return cut.decode("utf-8", errors="ignore") + suffix


def _post_json_with_retry(
    webhook_url: str,
    *,
    channel: str,
    prepare_request: Callable[[], dict[str, Any]],
    check_business_ok: Callable[[Any], bool] | None = None,
    accept_2xx: bool = False,
    max_attempts: int = _DEFAULT_MAX_ATTEMPTS,
    timeout: float = 5.0,
) -> bool:
    """共享 Webhook POST + 指数退避重试 + 复用 httpx.Client。

    永久失败 (HTTP 4xx 或业务错误码非 0) 直接返回 False 不重试；
    瞬时失败 (网络异常 / 超时 / HTTP 5xx) 按 1s, 2s 退避重试。
    """
    import httpx

    attempts = max(1, int(max_attempts))
    last_err = ""
    with httpx.Client(timeout=timeout) as client:
        for attempt in range(1, attempts + 1):
            try:
                req_kwargs = prepare_request()
                resp = client.post(webhook_url, **req_kwargs)
                status_ok = (200 <= resp.status_code < 300) if accept_2xx else (resp.status_code == 200)
                if status_ok:
                    if check_business_ok is None:
                        return True
                    try:
                        data = resp.json()
                    except ValueError:
                        return True
                    if isinstance(data, dict):
                        if check_business_ok(data):
                            return True
                        logger.warning("%s推送业务失败(不重试): %s", channel, data)
                        return False
                    return True
                last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
                if resp.status_code < 500:
                    logger.warning("%s推送失败(不重试, 客户端错误): %s", channel, last_err)
                    return False
            except Exception as exc:  # noqa: BLE001 — 网络/超时瞬时失败可重试，绝不阻断告警主流程
                logger.debug("%s推送尝试失败", channel, exc_info=True)
                last_err = str(exc)

            if attempt < attempts:
                time.sleep(min(2 ** (attempt - 1), 3))

    logger.warning("%s Webhook 推送最终失败(已重试 %d 次): %s", channel, attempts, last_err)
    return False


def _post_feishu(webhook_url: str, payload: dict, secret: str, max_attempts: int = _FEISHU_MAX_ATTEMPTS) -> bool:
    """发送飞书 webhook 请求并判定成败 (供 text / card 共用)。"""
    def _prepare() -> dict[str, Any]:
        body = dict(payload)
        if secret:
            timestamp = str(int(time.time()))
            body["timestamp"] = timestamp
            body["sign"] = _gen_sign(timestamp, secret)
        return {"json": body}

    return _post_json_with_retry(
        webhook_url,
        channel="飞书",
        prepare_request=_prepare,
        check_business_ok=lambda data: data.get("code", data.get("StatusCode", 0)) == 0,
        max_attempts=max_attempts,
    )


def send_feishu(webhook_url: str, title: str, body: str, secret: str = "", max_attempts: int = _FEISHU_MAX_ATTEMPTS) -> bool:
    """推送一条文本消息到飞书群推送 Webhook。

    Args:
        webhook_url: 飞书自定义机器人 Webhook 地址
        title:       消息标题 (与正文拼接为一条文本)
        body:        消息正文
        secret:      签名密钥 (机器人启用了「签名校验」时必填; 留空则不带签名)
        max_attempts: 尝试次数 (诊断用途可传 1, 默认保持生产重试语义)

    Returns:
        True=成功送达, False=失败或 URL 非法。
        失败静默, 不抛异常 (Webhook 是辅助通道, 不能阻断告警主流程)。
    """
    if not is_valid_feishu_url(webhook_url):
        return False

    text = _truncate(f"{title}\n{body}".strip())
    if not text:
        return False

    payload: dict = {"msg_type": "text", "content": {"text": text}}
    return _post_feishu(webhook_url, payload, secret, max_attempts)


def send_feishu_card(webhook_url: str, title: str, subtitle: str, body_md: str, secret: str = "") -> bool:
    """推送一条 interactive 卡片消息到飞书群推送 Webhook —— 用 lark_md 渲染完整 markdown 报告。

    飞书「自定义机器人」webhook 不支持文件附件, 但 interactive 卡片的 lark_md 元素
    可渲染 markdown, 能承载完整复盘报告(通常 2-5KB, 远小于卡片 30KB 上限)。

    Args:
        webhook_url: 飞书自定义机器人 Webhook 地址
        title:       卡片标题 (显示在蓝色 header)
        subtitle:    副标题 (加粗显示, 如日期/情绪标签; 留空则省略)
        body_md:     卡片正文 markdown (报告全文)
        secret:      签名密钥 (启用签名校验时必填)

    Returns:
        True=成功送达, False=失败或 URL 非法。
        失败静默, 不抛异常 (与 send_feishu 一致, 不阻断告警主流程)。
    """
    if not is_valid_feishu_url(webhook_url):
        return False

    body = _truncate_card(body_md)
    elements: list[dict] = []
    if subtitle.strip():
        elements.append({
            "tag": "div",
            "text": {"tag": "lark_md", "content": f"**{subtitle.strip()}**"},
        })
        elements.append({"tag": "hr"})
    elements.append({
        "tag": "div",
        "text": {"tag": "lark_md", "content": body},
    })

    payload: dict = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": "blue",
            },
            "elements": elements,
        },
    }
    return _post_feishu(webhook_url, payload, secret)


# ================================================================
# 企业微信群推送 Webhook
# ================================================================
#
# 与飞书自定义机器人几乎同构: 同样是"群推送 Webhook + POST JSON"。
# 关键差异:
#   1. Webhook 形态: https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx
#   2. 无需签名校验 (key 本身即凭证; 企业微信群推送 Webhook 可选"签名校验"但极少用)
#   3. Markdown 原生支持 (msgtype=markdown), 不必像飞书那样包进 interactive 卡片
#   4. 成功响应: {"errcode":0,"errmsg":"ok"}
#
# 限制: 每个机器人每分钟最多 20 条消息 (超出会被限流 460min 内不可用),
#      依赖 MonitorRuleEngine 的 cooldown 去重即可应对告警场景。
# 企业微信群的消息可在绑定的个人微信接收, 实现"微信推送"体验。

WECOM_HOOK_PREFIX = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send"


def _is_valid_wecom_key(key: str, *, min_len: int = 1) -> bool:
    if len(key) < min_len:
        return False
    return not any(ch.isspace() or ch in "/?@#:" for ch in key)


def _is_valid_wecom_full_url(raw: str) -> bool:
    if any(ch.isspace() for ch in raw):
        return False
    try:
        parsed = urlparse(raw)
    except ValueError:
        return False
    if (
        parsed.scheme != "https"
        or parsed.hostname != _WECOM_HOST
        or parsed.port is not None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path != _WECOM_PATH
        or parsed.fragment
    ):
        return False
    keys = parse_qs(parsed.query, keep_blank_values=True).get("key") or []
    return len(keys) == 1 and _is_valid_wecom_key(keys[0])


def is_valid_wecom_url(url: str) -> bool:
    """校验是否为合法的企业微信群推送 Webhook 地址。

    允许两种写法:
      - 完整: https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx
      - 仅 key: xxx (企业微信群推送 Webhook 的 key 为 36 位 UUID 样式, 保存时自动补全)
    """
    raw = (url or "").strip()
    if not raw:
        return False
    if "://" in raw:
        return _is_valid_wecom_full_url(raw)
    return _is_valid_wecom_key(raw, min_len=20)


def normalize_wecom_url(url: str) -> str:
    """把纯 key 补全为完整 Webhook URL。已是带协议的 URL 则原样返回。"""
    raw = (url or "").strip()
    if not raw:
        return ""
    if "://" in raw:
        return raw
    return f"{WECOM_HOOK_PREFIX}?key={raw}"


def _post_wecom(
    webhook_url: str,
    payload: dict,
    max_attempts: int = _WECOM_MAX_ATTEMPTS,
) -> bool:
    """发送企业微信 webhook 请求 (带指数退避重试) 并判定成败。

    成功响应: HTTP 200 且 errcode=0。失败静默返回 False。
    """
    return _post_json_with_retry(
        webhook_url,
        channel="企业微信",
        prepare_request=lambda: {"json": payload},
        check_business_ok=lambda data: data.get("errcode") == 0,
        max_attempts=max_attempts,
    )


def send_wecom(
    webhook_url: str,
    title: str,
    body: str,
    max_attempts: int = _WECOM_MAX_ATTEMPTS,
) -> bool:
    """推送一条文本消息到企业微信群推送 Webhook。

    Args:
        webhook_url: 企业微信群推送 Webhook 地址 (或纯 key, 会自动补全)
        title:       消息标题 (与正文拼接为一条文本)
        body:        消息正文
        max_attempts: 尝试次数 (默认 3, 与飞书/自定义通道一致)

    Returns:
        True=成功送达, False=失败或 URL 非法。
        失败静默, 不抛异常 (与 send_feishu 一致)。
    """
    webhook_url = normalize_wecom_url(webhook_url)
    if not is_valid_wecom_url(webhook_url):
        return False

    text = _truncate(f"{title}\n{body}".strip())
    if not text:
        return False

    payload: dict = {"msgtype": "text", "text": {"content": text}}
    return _post_wecom(webhook_url, payload, max_attempts=max_attempts)


def send_wecom_markdown(
    webhook_url: str,
    title: str,
    body_md: str,
    max_attempts: int = _WECOM_MAX_ATTEMPTS,
) -> bool:
    """推送一条 Markdown 消息到企业微信群推送 Webhook —— 承载完整复盘报告。"""
    webhook_url = normalize_wecom_url(webhook_url)
    if not is_valid_wecom_url(webhook_url):
        return False

    # 企业微信 markdown 上限 4096 字节 (含标题), 用按字节截断避免超限被拒。
    # 超长时追加提示行, 引导用户回应用内查看完整报告。
    raw = f"## {title}\n\n{body_md}".strip()
    content = _truncate_to_bytes(raw, _WECOM_MD_MAX_BYTES, suffix=_WECOM_TRUNCATED_HINT)
    if not content.strip():
        return False

    payload: dict = {"msgtype": "markdown", "markdown": {"content": content}}
    return _post_wecom(webhook_url, payload, max_attempts=max_attempts)


# ================================================================
# 通用第三方 JSON Webhook
# ================================================================

def is_valid_custom_url(url: str) -> bool:
    """Accept absolute HTTP(S) URLs, including LAN endpoints used by local deployments."""
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc) and not parsed.username


def send_custom(
    webhook_url: str,
    title: str,
    body: str,
    event_type: str,
    data: dict | None = None,
    secret: str = "",
    max_attempts: int = _CUSTOM_MAX_ATTEMPTS,
) -> bool:
    """POST a stable JSON envelope to a user-configured third-party system.

    When ``secret`` is configured the raw request body is signed with HMAC-SHA256.
    The receiver can validate ``X-TickFlow-Timestamp`` and
    ``X-TickFlow-Signature: sha256=<hex>`` before accepting the event.
    """
    if not is_valid_custom_url(webhook_url):
        return False

    timestamp = str(int(time.time()))
    payload = {
        "event": str(event_type or "notification"),
        "timestamp": int(timestamp),
        "title": str(title or ""),
        "body": str(body or ""),
        "data": data or {},
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=str,
    ).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": "TickFlow-Webhook/1.0"}
    if secret:
        digest = hmac.new(secret.encode("utf-8"), encoded, hashlib.sha256).hexdigest()
        headers["X-TickFlow-Timestamp"] = timestamp
        headers["X-TickFlow-Signature"] = f"sha256={digest}"

    return _post_json_with_retry(
        webhook_url,
        channel="第三方",
        prepare_request=lambda: {"content": encoded, "headers": headers},
        accept_2xx=True,
        max_attempts=max_attempts,
    )
