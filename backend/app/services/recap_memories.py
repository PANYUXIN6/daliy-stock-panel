"""全局长期复盘记忆库（data/recap_memories.json）与复盘思路蒸馏。

职责边界：
- 全局共享只读、管理员独占写入（权限门控由路由层与中间件负责）；
- 读接口（list_memories / get_enabled_memories_for_stage / freeze_stage_snapshot）严格只读，
  文件不存在时直接在内存返回 6 张默认种子卡且绝不写盘；
- 首次写操作持久化种子卡并置 seeded=True，删光全部卡片后保留 seeded=True, cards=[] 防止复活；
- 所有写盘经 path_lock + atomic_write_text 原子执行，落盘后发布 ["review"] 数据更新事件。
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator

from app.config import settings
from app.market_time import cn_now
from app.services import ai_provider
from app.services.fs_utils import atomic_write_text
from app.services.path_locks import path_lock
from app.services.shared_runtime import publish_data_update

logger = logging.getLogger(__name__)

StageId = Literal[
    "index_style",
    "abnormal_ecology",
    "branch_verdict",
    "core_expectation",
]

STAGE_IDS: tuple[StageId, ...] = (
    "index_style",
    "abnormal_ecology",
    "branch_verdict",
    "core_expectation",
)

STAGE_LABELS: dict[StageId, str] = {
    "index_style": "指数与风格真伪",
    "abnormal_ecology": "投机异动生态周期",
    "branch_verdict": "分支主线与轮动证伪",
    "core_expectation": "核心股异动预期差检验",
}

MAX_SOURCE_TEXT_LENGTH = 12_000
_SEED_UPDATED_AT = "2026-01-01T00:00:00+08:00"
_FENCE_FULL_RE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```$", re.DOTALL | re.IGNORECASE)
_FENCE_SEARCH_RE = re.compile(r"```(?:json)?\s*\n(.*?)\n?```", re.DOTALL | re.IGNORECASE)


class RecapSchemaInvalidError(ValueError):
    """LLM 蒸馏或结构化输出重试后仍不符合 Schema 契约。"""

    def __init__(self, detail: str, *, code: str = "AI_SCHEMA_INVALID") -> None:
        super().__init__(detail)
        self.detail = detail
        self.code = code


class MemoryStorageReadError(RuntimeError):
    """写前严格读取长期记忆库失败，中止写入以防空列表覆盖原数据。"""

    def __init__(self, detail: str, *, code: str = "MEMORY_STORAGE_UNAVAILABLE") -> None:
        super().__init__(detail)
        self.detail = detail
        self.code = code
        self.status = 503


def _strip_required_str(value: Any) -> Any:
    return value.strip() if isinstance(value, str) else value


def _strip_optional_note(value: Any) -> Any:
    if value is None:
        return ""
    return value.strip() if isinstance(value, str) else value


class MemoryDraftCard(BaseModel):
    stage: StageId
    title: str = Field(min_length=1, max_length=60)
    condition: str = Field(min_length=1, max_length=300)
    principle: str = Field(min_length=1, max_length=500)
    source_note: str = Field(default="", max_length=120)

    @field_validator("title", "condition", "principle", mode="before")
    @classmethod
    def _clean_text(cls, value: Any) -> Any:
        return _strip_required_str(value)

    @field_validator("source_note", mode="before")
    @classmethod
    def _clean_note(cls, value: Any) -> Any:
        return _strip_optional_note(value)


class MemoryCardCreate(MemoryDraftCard):
    enabled: bool = True


class MemoryCardUpdate(BaseModel):
    stage: StageId | None = None
    title: str | None = Field(default=None, min_length=1, max_length=60)
    condition: str | None = Field(default=None, min_length=1, max_length=300)
    principle: str | None = Field(default=None, min_length=1, max_length=500)
    enabled: bool | None = None
    source_note: str | None = Field(default=None, max_length=120)

    @field_validator("title", "condition", "principle", mode="before")
    @classmethod
    def _clean_text(cls, value: Any) -> Any:
        if value is None:
            return None
        return _strip_required_str(value)

    @field_validator("source_note", mode="before")
    @classmethod
    def _clean_note(cls, value: Any) -> Any:
        if value is None:
            return None
        return value.strip() if isinstance(value, str) else value


class MemoryCard(MemoryCardCreate):
    id: str = Field(min_length=1, max_length=32)
    updated_at: str = Field(min_length=1, max_length=64)


_INITIAL_SEED_SPECS: tuple[dict[str, Any], ...] = (
    {
        "id": "M01",
        "stage": "index_style",
        "title": "护盘失真与止跌 K 次日确认",
        "condition": "上证站上 5 日线但创业板持续弱于 5 日线，或下跌通道出现单日深 V 反抽时",
        "principle": "上证失真看创业板与 5 日线；单边下跌中深 V 默认仅修正斜率，次日缩量走弱即证伪。",
        "enabled": True,
        "source_note": "内置初始记忆卡",
        "updated_at": _SEED_UPDATED_AT,
    },
    {
        "id": "M02",
        "stage": "index_style",
        "title": "红利平推的存量失血镜像",
        "condition": "银行、煤炭、公用事业、石油石化、交通运输等防御权重走高，伴随缩量或大容量成长趋势池走弱时",
        "principle": "防御权重走高若伴随缩量及大容量成长趋势池负反馈，定性为被动避险对冲而非风险偏好回暖。",
        "enabled": True,
        "source_note": "内置初始记忆卡",
        "updated_at": _SEED_UPDATED_AT,
    },
    {
        "id": "M03",
        "stage": "index_style",
        "title": "推仓三要素缺一不重仓",
        "condition": "评估市场周期基准、进攻节奏与仓位上限时",
        "principle": "仅在节点 × 主线 × 核心共振时推仓；无节点无主线期只围绕高地位独立核心局部交易。",
        "enabled": True,
        "source_note": "内置初始记忆卡",
        "updated_at": _SEED_UPDATED_AT,
    },
    {
        "id": "M04",
        "stage": "abnormal_ecology",
        "title": "异动标杆试错与模仿切换",
        "condition": "对比近窗口进异动组反馈与绕异动标杆表现、研判投机风格时",
        "principle": "观察进异动组死亡率与首只绕异动赚钱标杆；抱团风格成型后会弱化板块后排效应，核心间呈半独立运行。",
        "enabled": True,
        "source_note": "内置初始记忆卡",
        "updated_at": _SEED_UPDATED_AT,
    },
    {
        "id": "M05",
        "stage": "branch_verdict",
        "title": "中位股亏钱效应证伪主线",
        "condition": "按主线观察的热门分支出现中位股高大面率、明显负反馈或中位崩塌降级时",
        "principle": "按主线观察的新题材若出现中位股巨大亏钱效应，立即降级为轮动一波流做法，砍中后排只留最高地位核心。",
        "enabled": True,
        "source_note": "内置初始记忆卡",
        "updated_at": _SEED_UPDATED_AT,
    },
    {
        "id": "M06",
        "stage": "core_expectation",
        "title": "三核异动不对称约束交叉证伪",
        "condition": "同方向核心股横向比较剩余异动空间、前日绕异动次日表现与顺逆风强弱时",
        "principle": "同方向核心股中，无异动者不卡位反走弱 + 绕过异动者不加速反分歧 + 受异动者跟跌不跟涨，即判定板块进攻合力瓦解。",
        "enabled": True,
        "source_note": "内置初始记忆卡",
        "updated_at": _SEED_UPDATED_AT,
    },
)


def _base_dir(data_dir: Path | None = None) -> Path:
    return Path(data_dir) if data_dir is not None else Path(settings.data_dir)


def memories_path(data_dir: Path | None = None) -> Path:
    return _base_dir(data_dir) / "recap_memories.json"


def default_seed_cards() -> list[MemoryCard]:
    return [MemoryCard.model_validate(spec) for spec in _INITIAL_SEED_SPECS]


def _now_iso() -> str:
    return cn_now().isoformat(timespec="seconds")


def _new_card_id(existing_ids: set[str]) -> str:
    while True:
        candidate = f"M_{uuid.uuid4().hex[:8]}"
        if candidate not in existing_ids:
            return candidate


def _read_state_readonly(path: Path) -> tuple[bool, list[MemoryCard]]:
    """纯只读读取记忆库；文件不存在时直接返回内存默认种子卡且绝不写盘。"""
    if not path.exists():
        return True, default_seed_cards()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        logger.warning("recap_memories.json 损坏，按空记忆库降级读取: %s", path, exc_info=True)
        return True, []
    if not isinstance(raw, dict):
        logger.warning("recap_memories.json 顶层非对象，按空记忆库降级读取: %s", path)
        return True, []
    seeded = bool(raw.get("seeded", True))
    raw_cards = raw.get("cards")
    if not seeded and not raw_cards:
        return False, default_seed_cards()
    if not isinstance(raw_cards, list):
        logger.warning("recap_memories.json cards 字段无效，按空列表降级读取: %s", path)
        return seeded, []
    cards: list[MemoryCard] = []
    for item in raw_cards:
        try:
            cards.append(MemoryCard.model_validate(item))
        except ValidationError:
            logger.warning("跳过格式无效的记忆卡记录: %r", item)
    return seeded, cards


def _read_state_strict(path: Path) -> tuple[bool, list[MemoryCard], bool]:
    """写前严格读取记忆库：仅 FileNotFoundError 按种子卡初始化，任何读取/解析/结构异常均中止写入。"""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return True, default_seed_cards(), False
    except (OSError, UnicodeError) as exc:
        logger.warning("写前读取 recap_memories.json 失败，已中止写入: %s", path, exc_info=True)
        raise MemoryStorageReadError(
            f"无法读取长期记忆库文件，已中止写入以保护原有数据: {exc}"
        ) from exc

    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        logger.warning("写前解析 recap_memories.json 失败，已中止写入: %s", path, exc_info=True)
        raise MemoryStorageReadError(
            f"长期记忆库文件 JSON 损坏，已中止写入以保护原有数据: {exc}"
        ) from exc

    if not isinstance(raw, dict):
        raise MemoryStorageReadError("长期记忆库文件顶层结构无效，已中止写入以保护原有数据")

    seeded = bool(raw.get("seeded", True))
    raw_cards = raw.get("cards")
    if not seeded and (raw_cards is None or raw_cards == []):
        return False, default_seed_cards(), True
    if not isinstance(raw_cards, list):
        raise MemoryStorageReadError("长期记忆库文件 cards 字段结构无效，已中止写入以保护原有数据")

    cards: list[MemoryCard] = []
    for idx, item in enumerate(raw_cards):
        try:
            cards.append(MemoryCard.model_validate(item))
        except ValidationError as exc:
            raise MemoryStorageReadError(
                f"长期记忆库文件第 {idx + 1} 条记录格式无效，已中止写入以保护原有数据"
            ) from exc
    return seeded, cards, True


def _write_cards_locked(path: Path, cards: Sequence[MemoryCard]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "seeded": True,
        "cards": [card.model_dump() for card in cards],
    }
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))


def list_memories(
    data_dir: Path | None = None,
    *,
    stage: StageId | None = None,
) -> dict[str, Any]:
    """纯只读列出记忆卡；可选按 stage 过滤。文件不存在时内存返回 6 张种子卡不写盘。"""
    seeded, cards = _read_state_readonly(memories_path(data_dir))
    if stage is not None:
        cards = [card for card in cards if card.stage == stage]
    return {
        "seeded": seeded,
        "cards": [card.model_dump() for card in cards],
    }


def get_enabled_memories_for_stage(
    stage: StageId,
    data_dir: Path | None = None,
) -> list[MemoryCard]:
    """纯只读返回指定环节当前已启用的记忆卡列表。"""
    _, cards = _read_state_readonly(memories_path(data_dir))
    return [card for card in cards if card.stage == stage and card.enabled]


def freeze_stage_snapshot(
    stage: StageId,
    data_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """冻结指定环节当前已启用记忆卡的不可变字典快照（用于写入当日流水线归档）。"""
    return [
        card.model_dump()
        for card in get_enabled_memories_for_stage(stage, data_dir=data_dir)
    ]


def ensure_seeded(data_dir: Path | None = None) -> bool:
    """在 collector 首次写盘或流水线运行时将 6 张初始种子卡原子落盘。"""
    base = _base_dir(data_dir)
    path = memories_path(base)
    wrote = False
    with path_lock(path):
        seeded, cards, existed = _read_state_strict(path)
        if not existed or not seeded:
            _write_cards_locked(path, cards)
            wrote = True
    if wrote:
        publish_data_update(base, ["review"])
    return wrote


def create_memory(
    payload: MemoryCardCreate | dict[str, Any],
    data_dir: Path | None = None,
) -> MemoryCard:
    """新增一张记忆卡（ID 为 M_<8位hex>），首次写盘同步持久化种子卡。"""
    data = (
        payload
        if isinstance(payload, MemoryCardCreate)
        else MemoryCardCreate.model_validate(payload)
    )
    base = _base_dir(data_dir)
    path = memories_path(base)
    with path_lock(path):
        _, cards, _ = _read_state_strict(path)
        existing_ids = {card.id for card in cards}
        created = MemoryCard(
            id=_new_card_id(existing_ids),
            updated_at=_now_iso(),
            **data.model_dump(),
        )
        cards.append(created)
        _write_cards_locked(path, cards)
    publish_data_update(base, ["review"])
    return created


def update_memory(
    card_id: str,
    payload: MemoryCardUpdate | dict[str, Any],
    data_dir: Path | None = None,
) -> MemoryCard | None:
    """按 card_id 局部更新记忆卡；不存在返回 None 且不写盘。"""
    patch = (
        payload
        if isinstance(payload, MemoryCardUpdate)
        else MemoryCardUpdate.model_validate(payload)
    )
    updates = {
        key: value
        for key, value in patch.model_dump(exclude_unset=True).items()
        if value is not None
    }
    base = _base_dir(data_dir)
    path = memories_path(base)
    updated_card: MemoryCard | None = None
    with path_lock(path):
        _, cards, _ = _read_state_strict(path)
        for idx, card in enumerate(cards):
            if card.id == card_id:
                merged = card.model_dump()
                merged.update(updates)
                merged["updated_at"] = _now_iso()
                updated_card = MemoryCard.model_validate(merged)
                cards[idx] = updated_card
                _write_cards_locked(path, cards)
                break
    if updated_card is not None:
        publish_data_update(base, ["review"])
    return updated_card


def delete_memory(
    card_id: str,
    data_dir: Path | None = None,
) -> bool:
    """按 card_id 删除记忆卡；删光后保留 seeded=True, cards=[] 防止复活。"""
    base = _base_dir(data_dir)
    path = memories_path(base)
    removed = False
    with path_lock(path):
        _, cards, _ = _read_state_strict(path)
        remaining = [card for card in cards if card.id != card_id]
        if len(remaining) != len(cards):
            _write_cards_locked(path, remaining)
            removed = True
    if removed:
        publish_data_update(base, ["review"])
    return removed


def batch_create_memories(
    items: Sequence[MemoryCardCreate | dict[str, Any]],
    data_dir: Path | None = None,
) -> list[MemoryCard]:
    """原子批量新增记忆卡（全量先校验，一次落盘与事件发布）。"""
    validated = [
        item
        if isinstance(item, MemoryCardCreate)
        else MemoryCardCreate.model_validate(item)
        for item in items
    ]
    if not validated:
        return []
    base = _base_dir(data_dir)
    path = memories_path(base)
    now = _now_iso()
    created_cards: list[MemoryCard] = []
    with path_lock(path):
        _, cards, _ = _read_state_strict(path)
        existing_ids = {card.id for card in cards}
        for item in validated:
            card_id = _new_card_id(existing_ids)
            existing_ids.add(card_id)
            card = MemoryCard(id=card_id, updated_at=now, **item.model_dump())
            cards.append(card)
            created_cards.append(card)
        _write_cards_locked(path, cards)
    publish_data_update(base, ["review"])
    return created_cards


_DISTILL_SYSTEM_PROMPT = """你是 A 股盘后复盘方法论提炼助手。你的任务是从用户提供的复盘文本或偏差笔记中，提炼 1 到 6 条结构化、可复用的长期记忆卡草稿。

你只能将每条记忆卡归类到以下 4 个环节（stage）之一：
- index_style：指数与风格真伪（大盘/创业板强弱、护盘失真、深 V 确认、红利/权重与成长风格、推仓共振）
- abnormal_ecology：投机异动生态周期（进异动与绕异动反馈、监管宽严、标杆股与抱团模仿）
- branch_verdict：分支主线与轮动证伪（题材持续性、中位股亏钱效应、真主线扩张 vs 轮动一波流）
- core_expectation：核心股异动预期差检验（同方向核心横向对比、卡位/分歧/只跟跌不跟涨）

严格约束：
1. 只输出一个合法 JSON 对象，不要附加解释文字；格式为：
   {"drafts": [{"stage": "index_style|abnormal_ecology|branch_verdict|core_expectation", "title": "...", "condition": "...", "principle": "...", "source_note": "..."}]}
2. 字段长度上限（严格遵守）：
   - title：1~60 字，精炼结论标题
   - condition：1~300 字，清晰的适用前提或观察触发条件
   - principle：1~500 字，可执行的判断与证伪准则
   - source_note：0~120 字，简短来源备注（如无特别来源可沿用用户备注或留空）
3. 严禁编造原文未体现的数据、新闻或个股事实；去重合并同义观点，至少输出 1 条有效草稿。"""


def strip_json_fence(raw_text: str) -> str:
    """剥离 LLM 输出首尾可选的 Markdown JSON 代码块围栏。"""
    text = (raw_text or "").strip()
    if not text:
        return ""
    full = _FENCE_FULL_RE.match(text)
    if full:
        return full.group(1).strip()
    if not text.startswith(("{", "[")):
        embedded = _FENCE_SEARCH_RE.search(text)
        if embedded:
            return embedded.group(1).strip()
    return text


def _parse_distill_drafts(
    raw_text: str,
    default_source_note: str,
) -> list[MemoryDraftCard]:
    cleaned = strip_json_fence(raw_text)
    if not cleaned:
        raise ValueError("AI 返回内容为空")
    parsed = json.loads(cleaned)
    if isinstance(parsed, dict) and isinstance(parsed.get("drafts"), list):
        raw_items = parsed["drafts"]
    elif isinstance(parsed, list):
        raw_items = parsed
    else:
        raise ValueError("JSON 顶层必须是包含 drafts 列表的对象或草稿数组")
    if not raw_items:
        raise ValueError("drafts 不能为空列表")
    drafts: list[MemoryDraftCard] = []
    for item in raw_items:
        if not isinstance(item, dict):
            raise ValueError("drafts 元素必须为 JSON 对象")
        normalized = dict(item)
        raw_note = normalized.get("source_note")
        if default_source_note and (raw_note is None or not str(raw_note).strip()):
            normalized["source_note"] = default_source_note
        drafts.append(MemoryDraftCard.model_validate(normalized))
    return drafts


def _build_distill_messages(
    source_text: str,
    default_source_note: str,
    retry_error: str | None = None,
) -> list[dict[str, str]]:
    user_parts = []
    if default_source_note:
        user_parts.append(f"来源备注：{default_source_note}")
    user_parts.append(f"待提炼复盘文本：\n{source_text}")
    if retry_error:
        user_parts.append(
            "上一次输出未通过 JSON/Schema 校验，请修正后重新仅输出合法 JSON 对象。\n"
            f"错误详情：{retry_error}"
        )
    return [
        {"role": "system", "content": _DISTILL_SYSTEM_PROMPT},
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]


async def distill_memories(
    source_text: str,
    source_note: str | None = None,
) -> list[MemoryDraftCard]:
    """从外部复盘文本蒸馏候选记忆卡草稿（不写盘，失败附带错误重试 1 次）。"""
    text = (source_text or "").strip()
    if not text:
        raise ValueError("复盘文本不能为空")
    if len(text) > MAX_SOURCE_TEXT_LENGTH:
        raise ValueError(f"复盘文本长度不能超过 {MAX_SOURCE_TEXT_LENGTH} 字")
    note = (source_note or "").strip()
    if len(note) > 120:
        raise ValueError("来源备注不能超过 120 字")

    retry_error: str | None = None
    for attempt in range(2):
        messages = _build_distill_messages(text, note, retry_error=retry_error)
        raw = await ai_provider.generate_ai_text(
            messages,
            temperature=0.2,
            max_tokens=None,
        )
        try:
            return _parse_distill_drafts(raw, note)
        except (json.JSONDecodeError, ValidationError, ValueError) as exc:
            retry_error = str(exc)
            logger.warning(
                "distill_memories 输出校验失败 (attempt %d/2): %s",
                attempt + 1,
                retry_error,
            )
            if attempt == 1:
                raise RecapSchemaInvalidError(
                    f"AI 蒸馏输出未通过 Schema 校验: {retry_error}"
                ) from exc
    raise RecapSchemaInvalidError("AI 蒸馏输出未通过 Schema 校验")
