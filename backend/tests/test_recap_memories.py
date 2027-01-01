"""全局长期记忆库、复盘蒸馏、渠道推送与 review 缓存跳过的单元测试。"""
from __future__ import annotations

import json
import os
import re
from threading import RLock
from types import SimpleNamespace

import polars as pl
import pytest
from pydantic import ValidationError

from app.services import preferences, recap_index, recap_memories, recap_minutes
from app.services.recap_memories import (
    DATA_FACT_REGISTRY,
    STAGE_IDS,
    CardDataRequirements,
    MemoryCard,
    MemoryCardCreate,
    MemoryCardUpdate,
    MemoryStorageReadError,
    MemoryValidationError,
    RecapSchemaInvalidError,
)


def test_readonly_seeds_do_not_write_disk(tmp_path):
    path = recap_memories.memories_path(tmp_path)
    assert not path.exists()

    listing = recap_memories.list_memories(tmp_path)
    assert listing["seeded"] is True
    assert [c["id"] for c in listing["cards"]] == ["M01", "M02", "M03", "M04", "M05", "M06"]
    assert not path.exists()

    index_cards = recap_memories.get_enabled_memories_for_stage("index_style", data_dir=tmp_path)
    assert [c.id for c in index_cards] == ["M01", "M02", "M03"]
    assert not path.exists()

    filtered = recap_memories.list_memories(tmp_path, stage="branch_verdict")
    assert [c["id"] for c in filtered["cards"]] == ["M05"]
    assert not path.exists()


def test_deleting_all_seed_cards_does_not_resurrect(tmp_path, monkeypatch):
    published: list[tuple] = []
    monkeypatch.setattr(
        recap_memories,
        "publish_data_update",
        lambda data_dir, datasets, **kw: published.append((data_dir, list(datasets))),
    )

    for card_id in ("M01", "M02", "M03", "M04", "M05", "M06"):
        assert recap_memories.delete_memory(card_id, data_dir=tmp_path) is True

    path = recap_memories.memories_path(tmp_path)
    assert path.exists()
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored == {"seeded": True, "cards": []}

    assert recap_memories.list_memories(tmp_path) == {"seeded": True, "cards": []}
    for stage in STAGE_IDS:
        assert recap_memories.get_enabled_memories_for_stage(stage, data_dir=tmp_path) == []
    assert recap_memories.ensure_seeded(tmp_path) is False
    assert recap_memories.list_memories(tmp_path)["cards"] == []
    assert len(published) == 6
    assert all(datasets == ["review"] for _, datasets in published)


def test_crud_batch_snapshot_and_validation(tmp_path, monkeypatch):
    published: list[list[str]] = []
    monkeypatch.setattr(
        recap_memories,
        "publish_data_update",
        lambda _dir, datasets, **_kw: published.append(list(datasets)),
    )

    # Not-found update/delete do not write or publish
    assert recap_memories.update_memory("M_nonexistent", {"title": "x"}, data_dir=tmp_path) is None
    assert recap_memories.delete_memory("M_nonexistent", data_dir=tmp_path) is False
    assert not recap_memories.memories_path(tmp_path).exists()
    assert published == []

    # Create defaults to pending + enabled=False + revision=1
    created = recap_memories.create_memory(
        MemoryCardCreate(
            stage="branch_verdict",
            title="  放量滞涨分支防诱多  ",
            condition="分支首板激增但中位回落",
            principle="首日高潮次日缩量分歧不接中后排",
            invalidation_condition="  次日放量反包且中位晋级率回升  ",
            source_note="2026-10 复盘笔记",
        ),
        data_dir=tmp_path,
    )
    assert re.fullmatch(r"M_[0-9a-f]{8}", created.id)
    assert created.title == "放量滞涨分支防诱多"
    assert created.invalidation_condition == "次日放量反包且中位晋级率回升"
    assert created.verification_status == "pending"
    assert created.enabled is False
    assert created.revision == 1
    assert published == [["review"]]

    # Enable manually, then freeze snapshot before modifying/disabling
    enabled_card = recap_memories.update_memory(created.id, {"enabled": True}, data_dir=tmp_path)
    assert enabled_card is not None and enabled_card.enabled is True and enabled_card.revision == 1

    snap_before = recap_memories.freeze_stage_snapshot("branch_verdict", data_dir=tmp_path)
    assert [c["id"] for c in snap_before] == ["M05", created.id]

    updated = recap_memories.update_memory(
        created.id,
        MemoryCardUpdate(title="修订后的标题", enabled=False),
        data_dir=tmp_path,
    )
    assert updated is not None
    assert updated.title == "修订后的标题"
    assert updated.enabled is False
    assert updated.revision == 1
    # Snapshot remains unchanged
    assert snap_before[1]["title"] == "放量滞涨分支防诱多"
    assert snap_before[1]["enabled"] is True
    # Disabled card excluded from enabled list
    enabled_after = recap_memories.get_enabled_memories_for_stage("branch_verdict", data_dir=tmp_path)
    assert [c.id for c in enabled_after] == ["M05"]

    # Batch create (one atomic write + one publish; defaults pending + disabled)
    batch = recap_memories.batch_create_memories(
        [
            {
                "stage": "core_expectation",
                "title": "批量卡 1",
                "condition": "条件 1",
                "principle": "准则 1",
            },
            {
                "stage": "abnormal_ecology",
                "title": "批量卡 2",
                "condition": "条件 2",
                "principle": "准则 2",
            },
        ],
        data_dir=tmp_path,
    )
    assert len(batch) == 2
    assert all(
        re.fullmatch(r"M_[0-9a-f]{8}", c.id)
        and c.verification_status == "pending"
        and c.enabled is False
        and c.revision == 1
        for c in batch
    )
    assert len(published) == 4

    # Schema boundary validation
    with pytest.raises(ValidationError):
        MemoryCardCreate(stage="invalid_stage", title="t", condition="c", principle="p")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        MemoryCardCreate(stage="index_style", title="x" * 61, condition="c", principle="p")
    with pytest.raises(ValidationError):
        MemoryCardCreate(stage="index_style", title="t", condition="x" * 301, principle="p")
    with pytest.raises(ValidationError):
        MemoryCardCreate(stage="index_style", title="t", condition="c", principle="x" * 501)
    with pytest.raises(ValidationError):
        MemoryCardCreate(stage="index_style", title="t", condition="c", principle="p", invalidation_condition="x" * 301)
    with pytest.raises(ValidationError):
        MemoryCardCreate(stage="index_style", title="t", condition="c", principle="p", source_note="x" * 121)
    with pytest.raises(ValidationError):
        MemoryCardCreate(stage="index_style", title="   ", condition="c", principle="p")


def test_corrupted_file_degrades_to_empty_without_crash(tmp_path):
    path = recap_memories.memories_path(tmp_path)
    path.write_text("{broken json", encoding="utf-8")
    assert recap_memories.list_memories(tmp_path) == {"seeded": True, "cards": []}


def test_write_aborts_without_overwriting_when_file_unreadable_or_corrupted(tmp_path, monkeypatch):
    published: list[list[str]] = []
    monkeypatch.setattr(
        recap_memories,
        "publish_data_update",
        lambda _dir, datasets, **_kw: published.append(list(datasets)),
    )

    assert recap_memories.ensure_seeded(tmp_path) is True
    published.clear()
    path = recap_memories.memories_path(tmp_path)
    original_bytes = path.read_bytes()
    assert len(json.loads(original_bytes.decode("utf-8"))["cards"]) == 6

    # 1) 文件权限不可读（chmod 0o000 触发 PermissionError，父目录仍可写）：写操作必须中止且不覆盖原文件
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root 用户不受 chmod 0o000 读权限限制")
    os.chmod(path, 0o000)
    try:
        with pytest.raises(MemoryStorageReadError) as single_err:
            recap_memories.create_memory(
                MemoryCardCreate(stage="index_style", title="单卡", condition="c", principle="p"),
                data_dir=tmp_path,
            )
        assert single_err.value.code == "MEMORY_STORAGE_UNAVAILABLE"

        with pytest.raises(MemoryStorageReadError) as batch_err:
            recap_memories.batch_create_memories(
                [MemoryCardCreate(stage="branch_verdict", title="批卡", condition="c", principle="p")],
                data_dir=tmp_path,
            )
        assert batch_err.value.code == "MEMORY_STORAGE_UNAVAILABLE"

        with pytest.raises(MemoryStorageReadError):
            recap_memories.update_memory("M01", {"title": "改名"}, data_dir=tmp_path)
        with pytest.raises(MemoryStorageReadError):
            recap_memories.delete_memory("M01", data_dir=tmp_path)
        with pytest.raises(MemoryStorageReadError):
            recap_memories.ensure_seeded(tmp_path)
    finally:
        os.chmod(path, 0o644)

    assert path.read_bytes() == original_bytes
    assert [c["id"] for c in recap_memories.list_memories(tmp_path)["cards"]] == [
        "M01", "M02", "M03", "M04", "M05", "M06",
    ]
    assert published == []

    # 2) 文件内容 JSON 或结构损坏：写操作同样中止且不覆写损坏原件
    for bad_text in ("{broken json", '{"seeded": true, "cards": "not-a-list"}'):
        path.write_text(bad_text, encoding="utf-8")
        with pytest.raises(MemoryStorageReadError):
            recap_memories.create_memory(
                MemoryCardCreate(stage="index_style", title="单卡", condition="c", principle="p"),
                data_dir=tmp_path,
            )
        with pytest.raises(MemoryStorageReadError):
            recap_memories.batch_create_memories(
                [MemoryCardCreate(stage="core_expectation", title="批卡", condition="c", principle="p")],
                data_dir=tmp_path,
            )
        assert path.read_text(encoding="utf-8") == bad_text
    assert published == []


async def test_distill_memories_strips_fence_and_does_not_write_disk(tmp_path, monkeypatch):
    seen_calls: list[list[dict]] = []

    async def fake_generate(messages, **_kwargs):
        seen_calls.append(list(messages))
        return (
            "```json\n"
            + json.dumps(
                {
                    "drafts": [
                        {
                            "stage": "branch_verdict",
                            "title": "缩量反抽警惕中位补跌",
                            "condition": "两市缩量且主分支中位股连续回撤",
                            "principle": "降级为局部套利，只保留最高辨识度核心观察。",
                            "invalidation_condition": "放量反包且中位晋级率回升至50%以上",
                            "source_note": "",
                        }
                    ]
                },
                ensure_ascii=False,
            )
            + "\n```"
        )

    monkeypatch.setattr(recap_memories.ai_provider, "generate_ai_text", fake_generate)

    drafts = await recap_memories.distill_memories("今天缩量反抽，中位股大面扩散", source_note="2026-10-20 笔记")
    assert len(drafts) == 1
    assert drafts[0].stage == "branch_verdict"
    assert drafts[0].invalidation_condition == "放量反包且中位晋级率回升至50%以上"
    assert drafts[0].source_note == "2026-10-20 笔记"
    assert len(seen_calls) == 1
    assert [m["role"] for m in seen_calls[0]] == ["system", "user"]
    assert "invalidation_condition" in seen_calls[0][0]["content"]
    assert not recap_memories.memories_path(tmp_path).exists()


async def test_distill_memories_retries_once_and_raises_on_second_failure(monkeypatch):
    calls: list[list[dict]] = []
    responses = [
        '{"drafts": [{"stage": "bad_stage", "title": "t", "condition": "c", "principle": "p"}]}',
        json.dumps(
            {
                "drafts": [
                    {
                        "stage": "index_style",
                        "title": "二次修正成功",
                        "condition": "上证失真",
                        "principle": "以创业板 5 日线为准",
                        "source_note": "修正来源",
                    }
                ]
            },
            ensure_ascii=False,
        ),
    ]

    async def fake_generate(messages, **_kwargs):
        calls.append(list(messages))
        return responses.pop(0)

    monkeypatch.setattr(recap_memories.ai_provider, "generate_ai_text", fake_generate)

    drafts = await recap_memories.distill_memories("测试复盘文本")
    assert len(calls) == 2
    assert all([m["role"] for m in msgs] == ["system", "user"] for msgs in calls)
    assert "错误详情" in calls[1][1]["content"]
    assert drafts[0].title == "二次修正成功"

    # Both attempts fail -> RecapSchemaInvalidError
    fail_calls = 0

    async def always_bad(messages, **_kwargs):
        nonlocal fail_calls
        fail_calls += 1
        return "not json at all"

    monkeypatch.setattr(recap_memories.ai_provider, "generate_ai_text", always_bad)
    with pytest.raises(RecapSchemaInvalidError) as exc_info:
        await recap_memories.distill_memories("测试失败文本")
    assert exc_info.value.code == "AI_SCHEMA_INVALID"
    assert fail_calls == 2


def test_refresh_web_data_skips_review_dataset():
    from app.services.shared_runtime import refresh_web_data

    snapshot = pl.DataFrame({"symbol": ["000001.SZ"], "close": [12.5]})
    repo = SimpleNamespace(
        _lock=RLock(),
        _enriched_history_cache=snapshot,
        rebuild_views=lambda: pytest.fail("review 更新不应重建 DuckDB 视图"),
        store=SimpleNamespace(_register_views=lambda: pytest.fail("review 更新不应重载视图")),
    )
    state = SimpleNamespace(
        repo=repo,
        quote_service=SimpleNamespace(
            load_snapshot=lambda *_: pytest.fail("review 更新不应重载 quotes.zip"),
        ),
    )
    refresh_web_data(state, ["review"])
    refresh_web_data(state, ["review", "config"])
    assert repo._enriched_history_cache is snapshot


def test_push_review_channels_returns_structured_status(monkeypatch):
    from app.jobs import daily_pipeline

    monkeypatch.setattr(preferences, "get_review_push_channels", lambda: [])
    assert daily_pipeline.push_review_channels("简报正文", {"as_of": "2026-10-20"}) == {
        "pushed": False,
        "channels": [],
    }

    monkeypatch.setattr(preferences, "get_review_push_channels", lambda: ["feishu", "wecom", "custom"])
    monkeypatch.setattr(preferences, "get_feishu_webhook_url", lambda: "https://example.invalid/feishu")
    monkeypatch.setattr(preferences, "get_feishu_webhook_secret", lambda: "")
    monkeypatch.setattr(preferences, "get_wecom_webhook_url", lambda: "")
    monkeypatch.setattr(preferences, "get_custom_webhook_url", lambda: "https://example.invalid/custom")
    monkeypatch.setattr("app.secrets_store.get_custom_webhook_secret", lambda: "")
    monkeypatch.setattr("app.services.webhook_adapter.send_feishu_card", lambda *a: True)
    monkeypatch.setattr("app.services.webhook_adapter.send_custom", lambda *a: False)

    result = daily_pipeline.push_review_channels("简报正文", {"as_of": "2026-10-20"})
    assert result == {
        "pushed": True,
        "channels": [
            {"channel": "feishu", "status": "sent"},
            {"channel": "wecom", "status": "skipped"},
            {"channel": "custom", "status": "failed"},
        ],
    }


def test_recap_pipeline_auto_run_preference_persistence(tmp_path, monkeypatch):
    from app.config import settings
    from app.services.user_context import UserContext, user_scope

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    preferences._invalidate_cache()
    assert preferences.get_recap_pipeline_auto_run() == {"enabled": False, "owner_id": None}

    admin_id = "a" * 32
    guest_id = "b" * 32
    admin = UserContext(admin_id, "admin", tmp_path)
    guest = UserContext(guest_id, "guest", tmp_path)
    with user_scope(guest), pytest.raises(PermissionError):
        preferences.set_recap_pipeline_auto_run(True)
    with user_scope(admin):
        saved = preferences.set_recap_pipeline_auto_run(True)
        assert saved == {"enabled": True, "owner_id": admin_id}
    assert preferences.get_recap_pipeline_auto_run() == {"enabled": True, "owner_id": admin_id}



def test_legacy_json_and_seed_cards_default_to_unassessed_preserving_enabled(tmp_path):
    # 内置 6 张种子卡必须为 unassessed、revision=1、具备明确中文反证与数据依赖，绝不伪标 verified
    seeds = recap_memories.list_memories(tmp_path)["cards"]
    assert len(seeds) == 6
    assert all(
        c["verification_status"] == "unassessed"
        and c["revision"] == 1
        and bool(c["invalidation_condition"].strip())
        and c["data_requirements"] is not None
        and c["enabled"] is True
        for c in seeds
    )

    # 历史旧 JSON 中 M01-M06 (revision==1, data_requirements=None) 在读接口仅内存补齐不写盘，
    # ensure_seeded() 原位幂等写盘且保留原 enabled 开关、不递增 revision；已改版 (revision>1) 卡片不被覆盖
    path = recap_memories.memories_path(tmp_path)
    legacy_payload = {
        "seeded": True,
        "cards": [
            {
                "id": "M01",
                "stage": "index_style",
                "title": "旧M01",
                "condition": "条件",
                "principle": "准则",
                "invalidation_condition": "",
                "verification_status": "unassessed",
                "revision": 1,
                "enabled": False,
                "source_note": "内置初始记忆卡",
                "data_requirements": None,
                "updated_at": "2026-06-01T15:30:00+08:00",
            },
            {
                "id": "M02",
                "stage": "index_style",
                "title": "用户已改版M02",
                "condition": "自定义条件",
                "principle": "自定义准则",
                "invalidation_condition": "",
                "verification_status": "pending",
                "revision": 2,
                "enabled": True,
                "source_note": "用户修改",
                "data_requirements": None,
                "updated_at": "2026-06-02T15:30:00+08:00",
            },
            {
                "id": "M_legacy_on",
                "stage": "index_style",
                "title": "旧启用卡",
                "condition": "条件",
                "principle": "准则",
                "enabled": True,
                "source_note": "旧数据",
                "updated_at": "2026-06-01T15:30:00+08:00",
            },
            {
                "id": "M_legacy_off",
                "stage": "branch_verdict",
                "title": "旧停用卡",
                "condition": "条件2",
                "principle": "准则2",
                "enabled": False,
                "source_note": "",
                "updated_at": "2026-06-01T15:30:00+08:00",
            },
        ],
    }
    raw_before = json.dumps(legacy_payload, ensure_ascii=False)
    path.write_text(raw_before, encoding="utf-8")

    loaded = {c["id"]: c for c in recap_memories.list_memories(tmp_path)["cards"]}
    # 读接口仅内存补齐 M01，绝不写盘
    assert path.read_text(encoding="utf-8") == raw_before
    assert loaded["M01"]["enabled"] is False
    assert loaded["M01"]["revision"] == 1
    assert bool(loaded["M01"]["invalidation_condition"].strip())
    assert loaded["M01"]["data_requirements"] is not None
    # revision > 1 的 M02 保持用户自定义不被覆盖
    assert loaded["M02"]["revision"] == 2
    assert loaded["M02"]["data_requirements"] is None
    assert loaded["M02"]["invalidation_condition"] == ""
    assert loaded["M_legacy_on"]["enabled"] is True
    assert loaded["M_legacy_on"]["verification_status"] == "unassessed"
    assert loaded["M_legacy_on"]["revision"] == 1
    assert loaded["M_legacy_on"]["invalidation_condition"] == ""
    assert loaded["M_legacy_on"]["data_requirements"] is None
    assert loaded["M_legacy_off"]["enabled"] is False
    assert loaded["M_legacy_off"]["verification_status"] == "unassessed"
    assert loaded["M_legacy_off"]["revision"] == 1

    # ensure_seeded() 原位落盘补齐，保留 M01 enabled=False 与 revision=1，再次调用幂等返回 False
    assert recap_memories.ensure_seeded(tmp_path) is True
    persisted = {c["id"]: c for c in json.loads(path.read_text(encoding="utf-8"))["cards"]}
    assert persisted["M01"]["enabled"] is False
    assert persisted["M01"]["revision"] == 1
    assert persisted["M01"]["data_requirements"] is not None
    assert bool(persisted["M01"]["invalidation_condition"].strip())
    assert persisted["M02"]["revision"] == 2
    assert persisted["M02"]["data_requirements"] is None
    assert recap_memories.ensure_seeded(tmp_path) is False


def test_verification_status_revision_deprecated_and_stage_revalidation(tmp_path, monkeypatch):
    monkeypatch.setattr(recap_memories, "publish_data_update", lambda *_a, **_kw: None)

    card = recap_memories.create_memory(
        {
            "stage": "index_style",
            "title": "测试卡",
            "condition": "旧条件",
            "principle": "旧思路",
            "invalidation_condition": "旧反证",
            "data_requirements": {"all_of": ["sh_daily_2d"]},
        },
        data_dir=tmp_path,
    )
    assert card.verification_status == "pending"
    assert card.enabled is False
    assert card.revision == 1

    # 仅改标题、来源、启停、验证状态不递增 revision
    c1 = recap_memories.update_memory(
        card.id,
        {"title": "新标题", "source_note": "备注", "verification_status": "verified", "enabled": True},
        data_dir=tmp_path,
    )
    assert c1 is not None and c1.verification_status == "verified" and c1.enabled is True and c1.revision == 1

    # 提交未改动的逻辑字段也不递增 revision 且不回落状态
    c1_noop = recap_memories.update_memory(
        card.id,
        {"condition": "旧条件", "principle": "旧思路", "invalidation_condition": "旧反证"},
        data_dir=tmp_path,
    )
    assert c1_noop is not None and c1_noop.verification_status == "verified" and c1_noop.enabled is True and c1_noop.revision == 1

    # 实质修改 verified 卡逻辑字段 -> revision+1、回落 pending 且自动停用（即使请求带 verified/enabled=True）
    c2 = recap_memories.update_memory(
        card.id,
        {"principle": "新思路", "verification_status": "verified", "enabled": True},
        data_dir=tmp_path,
    )
    assert c2 is not None and c2.revision == 2 and c2.verification_status == "pending" and c2.enabled is False

    # 修改 unassessed/pending 卡逻辑字段保持原状态与启停并递增 revision
    recap_memories.update_memory(card.id, {"enabled": True}, data_dir=tmp_path)
    c3 = recap_memories.update_memory(card.id, {"invalidation_condition": "新反证"}, data_dir=tmp_path)
    assert c3 is not None and c3.revision == 3 and c3.verification_status == "pending" and c3.enabled is True

    # 切换 stage 时重验已有 data_requirements，不兼容则拒绝且不落盘（错误信息使用中文名称不泄漏内部键）
    with pytest.raises(MemoryValidationError) as stage_err:
        recap_memories.update_memory(card.id, {"stage": "branch_verdict"}, data_dir=tmp_path)
    assert stage_err.value.code == "INVALID_DATA_REQUIREMENTS"
    assert "上证近两日正式日线" in stage_err.value.detail
    assert "分支主线与轮动证伪" in stage_err.value.detail
    assert "sh_daily_2d" not in stage_err.value.detail
    assert "branch_verdict" not in stage_err.value.detail
    persisted = next(c for c in recap_memories.list_memories(tmp_path)["cards"] if c["id"] == card.id)
    assert persisted["stage"] == "index_style" and persisted["revision"] == 3

    # 置为 deprecated 自动停用且不递增 revision；禁止单独开启 enabled=True
    c4 = recap_memories.update_memory(card.id, {"verification_status": "deprecated"}, data_dir=tmp_path)
    assert c4 is not None and c4.verification_status == "deprecated" and c4.enabled is False and c4.revision == 3
    with pytest.raises(MemoryValidationError) as dep_err:
        recap_memories.update_memory(card.id, {"enabled": True}, data_dir=tmp_path)
    assert dep_err.value.code == "DEPRECATED_CARD_CANNOT_ENABLE"

    # 创建时 deprecated + enabled=True 或跨环节 data_requirements 或未知 fact 均被拒绝
    with pytest.raises(ValidationError):
        MemoryCardCreate(stage="index_style", title="x", condition="c", principle="p", verification_status="deprecated", enabled=True)
    with pytest.raises(ValidationError):
        MemoryCardCreate(stage="branch_verdict", title="x", condition="c", principle="p", data_requirements=CardDataRequirements(all_of=["sh_daily_2d"]))
    with pytest.raises(ValidationError):
        MemoryCardCreate(stage="index_style", title="x", condition="c", principle="p", data_requirements={"all_of": ["unknown_fact"]})  # type: ignore[arg-type]

    # verified 卡实质修改同时显式置 deprecated -> deprecated + enabled=False + revision+1
    c_ver = recap_memories.update_memory(card.id, {"verification_status": "verified", "enabled": True}, data_dir=tmp_path)
    assert c_ver is not None and c_ver.verification_status == "verified"
    c_dep = recap_memories.update_memory(card.id, {"condition": "弃用前修改", "verification_status": "deprecated"}, data_dir=tmp_path)
    assert c_dep is not None and c_dep.verification_status == "deprecated" and c_dep.enabled is False and c_dep.revision == 4


def _load_candidate_cards_enabled() -> list[MemoryCard]:
    from pathlib import Path

    payload = json.loads(
        (Path(__file__).resolve().parents[2] / "docs/recap-index-cards.json").read_text(encoding="utf-8")
    )
    cards: list[MemoryCard] = []
    for idx, item in enumerate(payload["cards"], start=1):
        assert item["enabled"] is False
        assert item["verification_status"] == "pending"
        assert item["revision"] == 1
        assert item["invalidation_condition"].strip()
        cards.append(
            MemoryCard.model_validate(
                {**item, "id": f"C0{idx}", "enabled": True, "updated_at": "2026-12-27T16:00:00+08:00"}
            )
        )
    return cards


def _full_index_style_slice() -> dict:
    return {
        "as_of": "2026-12-24",
        "evening_report_available": True,
        "market_amount": {
            "today": 1.2e12,
            "prev": 1.35e12,
            "mean": {"20": 1.15e12},
            "percentile": {"60": 0.15},
            "ytd_low": {"date": "2026-12-24", "amount": 1.2e12},
        },
        "indices": {
            "000001.SH": {
                "continuous_days": 25,
                "daily": [
                    ["2026-12-23", 3010.0, 3020.0, 2995.0, 3000.0, -0.005, 0.2],
                    ["2026-12-24", 3002.0, 3035.0, 3000.0, 3030.0, 0.01, 0.857143],
                ],
                "ma": {"20": 3020.0},
                "levels": {"20": {"high": 3100.0, "low": 2990.0, "from_low": 0.013378}},
                "daily_nine": {"direction": "low", "count": 9, "trigger": "low", "left_censored": False},
                "structure": {
                    "pivots": [],
                    "box": None,
                    "pullback": {"rise_days": 5, "adjustment_days": 4},
                    "low_tests": [
                        {
                            "date": "2026-12-21",
                            "low": 3000.0,
                            "close": 3010.0,
                            "close_position": 0.3,
                            "amount": 1.4e12,
                            "breadth": {"down_pct": 0.68},
                        },
                        {
                            "date": "2026-12-24",
                            "low": 3030.0,
                            "close": 3032.0,
                            "close_position": 0.8,
                            "amount": 1.2e12,
                            "breadth": {"down_pct": 0.35},
                        },
                    ],
                },
            },
            "399006.SZ": {
                "continuous_days": 25,
                "daily": [
                    ["2026-12-23", 2000.0, 2010.0, 1990.0, 1995.0, -0.005, 0.25],
                    ["2026-12-24", 1998.0, 2030.0, 1996.0, 2025.0, 0.015038, 0.852941],
                ],
            },
        },
        "breadth_history": {
            "last10": [
                {"date": "2026-12-23", "values": {"down_pct": 0.62}},
                {
                    "date": "2026-12-24",
                    "values": {
                        "down_pct": 0.35,
                        "strong_down_pct": 0.012,
                        "limit_down": 3,
                        "prev_lu_big_loss_rate": 0.05,
                    },
                },
            ]
        },
        "intraday": {
            "indices": {"000001.SH": {"gaps": {}, "continuous_sessions": 5, "triggers": []}},
            "change_pct": {"am": -0.08, "pm": -0.12},
        },
        "attack": {
            "top5_by_day": {
                "2026-12-23": {"AI算力": {"rank": 1, "limit_up_count": 3, "leader_symbol": "600000.SH"}},
                "2026-12-24": {"AI算力": {"rank": 1, "limit_up_count": 6, "leader_symbol": "600000.SH"}},
            },
            "prior_leaders": {"sample": 2, "valid": 2, "mean_change": 0.04},
        },
        "previous_view": {"date": "2026-12-23", "verdict_tag": "观察止跌", "summary": "缩量观察", "invalidation": "破前低"},
    }


def test_registry_matches_real_recap_index_and_minutes_output(tmp_path):
    from datetime import date, timedelta

    assert len(DATA_FACT_REGISTRY) == 22
    days = [(date(2025, 12, 31) + timedelta(days=i)).isoformat() for i in range(62)]
    bars = {
        (code, d): {"date": date.fromisoformat(d), "open": 3000.0 + i, "high": 3010.0 + i, "low": 2990.0 + i, "close": 3005.0 + i}
        for code in recap_index.CORE_INDEX_NAMES
        for i, d in enumerate(days)
    }
    amounts = {d: 1e12 + i * 1e9 for i, d in enumerate(days)}
    regimes = {
        d: {
            "date": d,
            "is_complete_day": True,
            "method_version": "v1",
            "exclude_st": True,
            "down_pct": 45.0,
            "strong_down_pct": 2.0,
            "limit_down": 4,
            "prev_lu_big_loss_rate": 0.08,
        }
        for d in days
    }
    minute_hist = {
        (code, d): {
            "closes": [
                bars[code, d]["close"] - 3.0,
                bars[code, d]["close"] - 2.0,
                bars[code, d]["close"] - 1.0,
                bars[code, d]["close"],
            ],
            "am": 5e11,
            "pm": 5e11,
        }
        for code in recap_index.CORE_INDEX_NAMES
        for d in days[-6:]
    }
    real_slice = {
        "as_of": days[-1],
        "evening_report_available": True,
        "market_amount": recap_index.amount_facts(days, amounts, bars),
        "indices": {c: recap_index.index_facts(c, days, bars, amounts, regimes) for c in recap_index.CORE_INDEX_NAMES},
        "breadth_history": recap_index.breadth_facts(days, regimes),
        "intraday": recap_minutes.minute_facts(days, minute_hist, bars),
        "attack": {
            "top5_by_day": {
                days[-2]: {"算力": {"rank": 1, "limit_up_count": 3}},
                days[-1]: {"算力": {"rank": 1, "limit_up_count": 5}},
            },
            "prior_leaders": {"sample": 1, "valid": 1, "mean_change": 0.02},
        },
        "previous_view": {"date": days[-2], "verdict_tag": "观察", "summary": "ok", "invalidation": None},
    }
    for fid, spec in DATA_FACT_REGISTRY.items():
        if "index_style" in spec.stages:
            assert spec.check(real_slice) is True, f"Real slice should satisfy {fid}"

    # Stage 2-4 新增 DataFactId 精确核验
    assert DATA_FACT_REGISTRY["ecology_samples_ready"].check({"samples": [{"symbol": "000001.SZ"}]}) is True
    assert DATA_FACT_REGISTRY["ecology_samples_ready"].check({"samples": []}) is False
    assert DATA_FACT_REGISTRY["branch_mid_health_ready"].check(
        {"top_branches": [{"sector_id": "S1", "mid_health": {"mid_big_loss_rate": 0.1}}]}
    ) is True
    assert DATA_FACT_REGISTRY["branch_mid_health_ready"].check(
        {"top_branches": [{"sector_id": "S1", "mid_health": None}]}
    ) is False
    assert DATA_FACT_REGISTRY["branch_seal_order_ready"].check(
        {"top_branches": [{"sector_id": "S1", "seal_sequence": []}]}
    ) is True
    assert DATA_FACT_REGISTRY["branch_seal_order_ready"].check(
        {"top_branches": [{"sector_id": "S1", "seal_sequence": None}]}
    ) is False
    assert DATA_FACT_REGISTRY["branch_catalysts_ready"].check({
        "top_branches": [{"sector_id": "S1"}, {"sector_id": "S2"}],
        "news_catalyst": {
            "branches": {
                "S1": {"status": "has_items", "covered_leaders": 3, "total_leaders": 3},
                "S2": {"status": "no_recent_material_announcement", "covered_leaders": 2, "total_leaders": 2},
            }
        },
    }) is True
    assert DATA_FACT_REGISTRY["branch_catalysts_ready"].check({
        "top_branches": [{"sector_id": "S1"}],
        "news_catalyst": {
            "branches": {"S1": {"status": "has_items", "covered_leaders": 2, "total_leaders": 3}}
        },
    }) is False
    assert DATA_FACT_REGISTRY["branch_catalysts_ready"].check({
        "top_branches": [{"sector_id": "S1"}],
        "news_catalyst": {
            "branches": {"S1": {"status": "fetch_unavailable", "covered_leaders": 0, "total_leaders": 3}}
        },
    }) is False
    assert DATA_FACT_REGISTRY["core_expectation_metrics_ready"].check({
        "evening_report_available": True,
        "stocks": [{"symbol": "000001.SZ", "remaining_abnormal_headroom": {"status": "known"}, "beta_pos": 1.2, "beta_neg": 0.8}],
    }) is True
    assert DATA_FACT_REGISTRY["core_expectation_metrics_ready"].check({
        "evening_report_available": False,
        "stocks": [{"symbol": "000001.SZ", "remaining_abnormal_headroom": {"status": "known"}, "beta_pos": 1.2, "beta_neg": 0.8}],
    }) is False
    five_days = [
        ["2026-10-14", 0.02, 1e8, 0.7, 0],
        ["2026-10-15", 0.03, 1.1e8, 0.8, 0],
        ["2026-10-16", 0.05, 1.2e8, 0.9, 1],
        ["2026-10-19", 0.10, 1.3e8, 1.0, 2],
        ["2026-10-20", 0.05, 1.4e8, 0.8, 0],
    ]
    assert DATA_FACT_REGISTRY["core_5d_trajectory_ready"].check({
        "stocks": [{"symbol": "000001.SZ", "recent_5d": five_days}],
    }) is True
    assert DATA_FACT_REGISTRY["core_5d_trajectory_ready"].check({
        "stocks": [{"symbol": "000001.SZ", "recent_5d": five_days[:4]}],
    }) is False
    assert DATA_FACT_REGISTRY["core_5d_trajectory_ready"].check({
        "stocks": [{"symbol": "000001.SZ", "recent_5d": [five_days[-1]]}],
    }) is False
    assert DATA_FACT_REGISTRY["core_5d_trajectory_ready"].check({
        "stocks": [{"symbol": "000001.SZ", "recent_5d": []}],
    }) is False

    # evening_report applies to all 4 stages
    assert set(DATA_FACT_REGISTRY["evening_report"].stages) == set(STAGE_IDS)
    assert DATA_FACT_REGISTRY["evening_report"].check({"evening_report_available": False}) is False


def test_candidate_card01_and_card02_tiered_injection_and_retest_rules():
    c1, c2, _c3, _c4 = _load_candidate_cards_enabled()

    # 卡 01：全齐 -> full
    full_slice = _full_index_style_slice()
    inj, skp = recap_memories.select_stage_memories("index_style", full_slice, [c1])
    assert len(inj) == 1 and not skp
    assert inj[0]["injection_status"] == "full" and inj[0]["missing_data"] == [] and inj[0]["runtime_constraint"] is None

    # 卡 01：缺 market_amount_ytd 与 breadth_loss_metrics -> degraded 且准确限权
    s1 = _full_index_style_slice()
    s1["market_amount"]["ytd_low"] = None
    s1["breadth_history"]["last10"][-1]["values"]["prev_lu_big_loss_rate"] = None
    inj1, skp1 = recap_memories.select_stage_memories("index_style", s1, [c1])
    assert len(inj1) == 1 and not skp1
    assert inj1[0]["injection_status"] == "degraded"
    assert inj1[0]["missing_data"] == ["年初至今成交额全覆盖", "极端亏钱效应反证指标"]
    assert "禁止宣称年内地量" in inj1[0]["runtime_constraint"]
    assert "强跌/跌停/昨涨停大亏率缺失" in inj1[0]["runtime_constraint"]

    # 卡 01：缺必备 market_amount_60d -> skipped
    s1_skip = _full_index_style_slice()
    s1_skip["market_amount"]["percentile"]["60"] = None
    inj1s, skp1s = recap_memories.select_stage_memories("index_style", s1_skip, [c1])
    assert inj1s == [] and len(skp1s) == 1
    assert skp1s[0]["id"] == c1.id and skp1s[0]["revision"] == 1 and skp1s[0]["verification_status"] == "pending"
    assert skp1s[0]["missing_data"] == ["沪深60日成交额分位"]
    assert "market_amount_60d" not in skp1s[0]["reason"]

    # 卡 02：前低在 D-3 且恰好满足 1% 距离 (3000 vs 3030)，比较数据全齐 -> full
    inj2, skp2 = recap_memories.select_stage_memories("index_style", full_slice, [c2])
    assert len(inj2) == 1 and not skp2 and inj2[0]["injection_status"] == "full"

    # 卡 02：形态成立 (<=1%) 但前低日 (D-3) 缺成交额 -> degraded 禁判承接改善
    s2_deg = _full_index_style_slice()
    s2_deg["indices"]["000001.SH"]["structure"]["low_tests"][0]["amount"] = None
    inj2d, skp2d = recap_memories.select_stage_memories("index_style", s2_deg, [c2])
    assert len(inj2d) == 1 and not skp2d
    assert inj2d[0]["injection_status"] == "degraded"
    assert inj2d[0]["missing_data"] == ["二次探底对比数据"]
    assert "禁止确认承接改善" in inj2d[0]["runtime_constraint"]

    # 卡 02：两低点相距超 1% (3000 vs 3060 = 2%)，即使前低日缺成交额与广度也不报缺数 -> full
    s2_far = _full_index_style_slice()
    lt = s2_far["indices"]["000001.SH"]["structure"]["low_tests"]
    lt[0]["amount"] = None
    lt[0]["breadth"] = None
    lt[1]["low"] = 3060.0
    inj2f, skp2f = recap_memories.select_stage_memories("index_style", s2_far, [c2])
    assert len(inj2f) == 1 and not skp2f and inj2f[0]["injection_status"] == "full"

    # 卡 02：无回调/未形成双低点 (low_tests=[]) -> 数据完整未触发形态，仍为 full
    s2_none = _full_index_style_slice()
    s2_none["indices"]["000001.SH"]["structure"]["low_tests"] = []
    inj2n, skp2n = recap_memories.select_stage_memories("index_style", s2_none, [c2])
    assert len(inj2n) == 1 and not skp2n and inj2n[0]["injection_status"] == "full"

    # 卡 02：缺 structure -> skipped
    s2_skip = _full_index_style_slice()
    s2_skip["indices"]["000001.SH"]["structure"] = None
    inj2s, skp2s = recap_memories.select_stage_memories("index_style", s2_skip, [c2])
    assert inj2s == [] and len(skp2s) == 1 and skp2s[0]["missing_data"] == ["上证波段结构输入"]


def test_candidate_card03_four_quadrants_and_13_14_20_day_boundaries():
    _c1, _c2, c3, _c4 = _load_candidate_cards_enabled()

    # 20 日全齐且 triggers=[]（未触发但数据完整）-> full
    full_slice = _full_index_style_slice()
    inj, skp = recap_memories.select_stage_memories("index_style", full_slice, [c3])
    assert len(inj) == 1 and not skp and inj[0]["injection_status"] == "full"

    # 13 日 -> sh_daily_nine 不可用；若小时线也缺 -> 双缺 skipped
    s13_both_miss = _full_index_style_slice()
    s13_both_miss["indices"]["000001.SH"]["continuous_days"] = 13
    s13_both_miss["indices"]["000001.SH"]["levels"] = {}
    s13_both_miss["indices"]["000001.SH"]["ma"]["20"] = None
    s13_both_miss["intraday"]["indices"]["000001.SH"] = {"gaps": {"2026-12-24": "分钟不完整"}, "triggers": None}
    inj_skip, skp_both = recap_memories.select_stage_memories("index_style", s13_both_miss, [c3])
    assert inj_skip == [] and len(skp_both) == 1
    assert skp_both[0]["missing_data"] == ["上证日线低九序列", "上证近5日60分钟线"]
    assert "2026-12-24 分钟不完整" in skp_both[0]["reason"]

    # 13 日但小时线齐 -> degraded（缺日线低九与 20 日位置）
    s13_intra_ok = _full_index_style_slice()
    s13_intra_ok["indices"]["000001.SH"]["continuous_days"] = 13
    s13_intra_ok["indices"]["000001.SH"]["levels"] = {}
    s13_intra_ok["indices"]["000001.SH"]["ma"]["20"] = None
    inj_d1, skp_d1 = recap_memories.select_stage_memories("index_style", s13_intra_ok, [c3])
    assert len(inj_d1) == 1 and not skp_d1 and inj_d1[0]["injection_status"] == "degraded"
    assert inj_d1[0]["missing_data"] == ["上证日线低九序列", "上证20日区间与MA20"]
    assert "日线低九不可用" in inj_d1[0]["runtime_constraint"]
    assert "禁止确认处于 20 日低点支撑区域" in inj_d1[0]["runtime_constraint"]

    # 14 日无论 left_censored 真假均满足 sh_daily_nine，仅缺 20 日位置（禁判支撑区）
    for left_censored in (True, False):
        s14 = _full_index_style_slice()
        s14["indices"]["000001.SH"]["continuous_days"] = 14
        s14["indices"]["000001.SH"]["daily_nine"]["left_censored"] = left_censored
        s14["indices"]["000001.SH"]["levels"] = {}
        s14["indices"]["000001.SH"]["ma"]["20"] = None
        inj14, skp14 = recap_memories.select_stage_memories("index_style", s14, [c3])
        assert len(inj14) == 1 and not skp14 and inj14[0]["injection_status"] == "degraded"
        assert inj14[0]["missing_data"] == ["上证20日区间与MA20"]
        assert "禁止确认处于 20 日低点支撑区域" in inj14[0]["runtime_constraint"]

    # 日线齐但小时线缺 -> degraded 并携带 gaps 日期与原因
    s_no_intra = _full_index_style_slice()
    s_no_intra["intraday"]["indices"]["000001.SH"] = {
        "gaps": {"2026-12-22": "分钟不完整", "2026-12-23": "日线与分钟收盘不符"},
        "triggers": None,
    }
    inj_ni, skp_ni = recap_memories.select_stage_memories("index_style", s_no_intra, [c3])
    assert len(inj_ni) == 1 and not skp_ni and inj_ni[0]["injection_status"] == "degraded"
    assert inj_ni[0]["missing_data"] == ["上证近5日60分钟线"]
    assert "2026-12-22 分钟不完整；2026-12-23 日线与分钟收盘不符" in inj_ni[0]["runtime_constraint"]
    assert "禁止判断小时线低九或双周期共振" in inj_ni[0]["runtime_constraint"]


def test_candidate_card04_four_tier_ceilings_and_seed_cards_full(tmp_path):
    _c1, _c2, _c3, c4 = _load_candidate_cards_enabled()

    # 缺必备 sh_daily_2d -> skipped
    s_skip = _full_index_style_slice()
    s_skip["indices"]["000001.SH"]["continuous_days"] = 1
    inj_s, skp_s = recap_memories.select_stage_memories("index_style", s_skip, [c4])
    assert inj_s == [] and len(skp_s) == 1 and skp_s[0]["missing_data"] == ["上证近两日正式日线"]

    # 一级：仅具 sh_daily_2d -> 最高止跌观察
    s_t1 = {
        "as_of": "2026-12-24",
        "indices": {"000001.SH": _full_index_style_slice()["indices"]["000001.SH"] | {"continuous_days": 5, "levels": {}, "ma": {"20": None}}},
    }
    inj_t1, _ = recap_memories.select_stage_memories("index_style", s_t1, [c4])
    assert inj_t1[0]["injection_status"] == "degraded"
    assert "最高允许止跌观察" in inj_t1[0]["runtime_constraint"]
    assert "禁止确认启动或行情升级" in inj_t1[0]["runtime_constraint"]

    # 二级：sh_daily_2d + cyb_daily_2d + breadth_2d（缺 sh_position_20d）-> 最高短期反弹/指数共振观察
    s_t2 = _full_index_style_slice()
    s_t2["indices"]["000001.SH"]["continuous_days"] = 10
    s_t2["indices"]["000001.SH"]["levels"] = {}
    s_t2["indices"]["000001.SH"]["ma"]["20"] = None
    inj_t2, _ = recap_memories.select_stage_memories("index_style", s_t2, [c4])
    assert inj_t2[0]["injection_status"] == "degraded"
    assert "最高允许短期反弹/指数共振观察" in inj_t2[0]["runtime_constraint"]
    assert "禁止确认启动或行情升级" in inj_t2[0]["runtime_constraint"]

    # 三级：叠加 sh_position_20d，但昨日标杆 valid < sample / 重叠概念 limit_up_count 缺失 / 缺 20 日均额 -> 最高启动确认，禁止升级
    s_t3 = _full_index_style_slice()
    s_t3["attack"]["prior_leaders"] = {"sample": 3, "valid": 2, "mean_change": 0.05}
    inj_t3, _ = recap_memories.select_stage_memories("index_style", s_t3, [c4])
    assert inj_t3[0]["injection_status"] == "degraded"
    assert inj_t3[0]["missing_data"] == ["连续两日主线扩散与昨日标杆反馈"]
    assert "最高允许启动确认" in inj_t3[0]["runtime_constraint"]
    assert "禁止确认行情升级" in inj_t3[0]["runtime_constraint"]

    s_t3_amt = _full_index_style_slice()
    s_t3_amt["market_amount"]["mean"]["20"] = None
    inj_t3_amt, _ = recap_memories.select_stage_memories("index_style", s_t3_amt, [c4])
    assert inj_t3_amt[0]["injection_status"] == "degraded"
    assert inj_t3_amt[0]["missing_data"] == ["沪深20日成交额均值"]
    assert "最高允许启动确认" in inj_t3_amt[0]["runtime_constraint"]
    assert "禁止确认行情升级" in inj_t3_amt[0]["runtime_constraint"]

    s_t3_lu = _full_index_style_slice()
    s_t3_lu["attack"]["top5_by_day"]["2026-12-24"]["AI算力"]["limit_up_count"] = None
    inj_t3_lu, _ = recap_memories.select_stage_memories("index_style", s_t3_lu, [c4])
    assert inj_t3_lu[0]["injection_status"] == "degraded"
    assert inj_t3_lu[0]["missing_data"] == ["连续两日主线扩散与昨日标杆反馈"]

    # 四级：全齐（valid == sample > 0）-> full；仅缺 previous_view 不降低升级上限
    inj_t4, skp_t4 = recap_memories.select_stage_memories("index_style", _full_index_style_slice(), [c4])
    assert len(inj_t4) == 1 and not skp_t4 and inj_t4[0]["injection_status"] == "full"
    s_no_prev = _full_index_style_slice()
    s_no_prev["previous_view"] = None
    inj_np, _ = recap_memories.select_stage_memories("index_style", s_no_prev, [c4])
    assert inj_np[0]["injection_status"] == "degraded"
    assert inj_np[0]["missing_data"] == ["上一交易日复盘观点"]
    assert "禁止确认行情升级" not in inj_np[0]["runtime_constraint"]

    # 内置种子卡 M01-M06 均已配置 Stage 1-4 数据依赖门槛：空切片下按必备数据不足跳过，全齐切片下完整参与
    for stage in STAGE_IDS:
        inj_seed, skp_seed = recap_memories.select_stage_memories(stage, {}, data_dir=tmp_path)
        assert inj_seed == [] and skp_seed
    inj_s1, skp_s1 = recap_memories.select_stage_memories("index_style", _full_index_style_slice(), data_dir=tmp_path)
    assert skp_s1 == [] and [c["id"] for c in inj_s1] == ["M01", "M02", "M03"]
    assert all(c["injection_status"] == "full" and c["verification_status"] == "unassessed" for c in inj_s1)


def test_custom_card_low_tests_comparable_without_structure_does_not_claim_double_bottom(tmp_path, monkeypatch):
    from app.services import recap_pipeline

    monkeypatch.setattr(recap_memories, "publish_data_update", lambda *_a, **_kw: None)
    custom = recap_memories.create_memory(
        {
            "stage": "index_style",
            "title": "自定义二次探底对比卡",
            "condition": "出现回撤测试前低时观察承接",
            "principle": "对比两次探底的成交额与广度",
            "data_requirements": {"optional": ["sh_low_tests_comparable"]},
        },
        data_dir=tmp_path,
    )
    enabled_card = recap_memories.update_memory(custom.id, {"enabled": True}, data_dir=tmp_path)
    assert enabled_card is not None

    # 12 个连续交易日 -> structure=None，不得误宣称“二次探底形态已成立”
    slice_12d = _full_index_style_slice()
    slice_12d["indices"]["000001.SH"]["continuous_days"] = 12
    slice_12d["indices"]["000001.SH"]["structure"] = None
    inj, skp = recap_memories.select_stage_memories("index_style", slice_12d, [enabled_card])
    assert len(inj) == 1 and not skp
    assert inj[0]["injection_status"] == "degraded"
    assert "二次探底形态已成立" not in inj[0]["runtime_constraint"]
    assert "缺少上证连续日线波段结构输入" in inj[0]["runtime_constraint"]

    msgs = recap_pipeline.build_stage_messages("index_style", slice_12d, [], inj)
    sys_prompt = msgs[0]["content"]
    assert "二次探底形态已成立" not in sys_prompt
    assert "缺少上证连续日线波段结构输入" in sys_prompt

    # 形态成立 (<=1%) 但缺实际探底日指标 -> 保留“二次探底形态已成立”+“禁止确认承接改善”
    slice_missing_metrics = _full_index_style_slice()
    slice_missing_metrics["indices"]["000001.SH"]["structure"]["low_tests"][0]["amount"] = None
    inj_m, _ = recap_memories.select_stage_memories("index_style", slice_missing_metrics, [enabled_card])
    assert inj_m[0]["injection_status"] == "degraded"
    assert "二次探底形态已成立" in inj_m[0]["runtime_constraint"]
    assert "禁止确认承接改善" in inj_m[0]["runtime_constraint"]

    # structure 存在但未满足双低点 <=1% 条件 -> 不适用，仍为 full
    slice_far = _full_index_style_slice()
    slice_far["indices"]["000001.SH"]["structure"]["low_tests"][1]["low"] = 3060.0
    slice_far["indices"]["000001.SH"]["structure"]["low_tests"][0]["amount"] = None
    inj_f, _ = recap_memories.select_stage_memories("index_style", slice_far, [enabled_card])
    assert inj_f[0]["injection_status"] == "full" and inj_f[0]["runtime_constraint"] is None


def test_core_5d_trajectory_requires_five_trading_days_and_degrades_m06(tmp_path):
    """P2 #11 回归：核心股近 5 日停牌 1 日（仅 4 行）不得通过 core_5d_trajectory_ready，M06 必须降级。"""
    full_5d = [
        ["2026-10-14", 0.01, 1e8, 0.6, 0],
        ["2026-10-15", 0.02, 1.1e8, 0.7, 0],
        ["2026-10-16", 0.04, 1.2e8, 0.8, 0],
        ["2026-10-19", 0.10, 1.5e8, 1.0, 1],
        ["2026-10-20", 0.05, 1.6e8, 0.9, 1],
    ]
    halted_4d = [*full_5d[:3], full_5d[4]]  # 10-19 停牌缺失

    base_stock = {
        "symbol": "000001.SZ",
        "remaining_abnormal_headroom": {"status": "known"},
        "beta_pos": 1.3,
        "beta_neg": 0.7,
    }
    slice_halted = {
        "evening_report_available": True,
        "degraded_without_evening_report": False,
        "stocks": [
            {**base_stock, "recent_5d": full_5d},
            {**base_stock, "symbol": "000002.SZ", "recent_5d": halted_4d},
        ],
    }
    assert DATA_FACT_REGISTRY["core_5d_trajectory_ready"].check(slice_halted) is False
    inj_deg, skp_deg = recap_memories.select_stage_memories("core_expectation", slice_halted, data_dir=tmp_path)
    assert skp_deg == []
    m06_deg = next(c for c in inj_deg if c["id"] == "M06")
    assert m06_deg["injection_status"] == "degraded"
    assert "核心股近5日量价轨迹" in m06_deg["missing_data"]
    assert m06_deg["runtime_constraint"] and "近 5 日量价轨迹" in m06_deg["runtime_constraint"]

    slice_complete = {
        "evening_report_available": True,
        "degraded_without_evening_report": False,
        "stocks": [
            {**base_stock, "recent_5d": full_5d},
            {**base_stock, "symbol": "000002.SZ", "recent_5d": full_5d},
        ],
    }
    assert DATA_FACT_REGISTRY["core_5d_trajectory_ready"].check(slice_complete) is True
    inj_full, skp_full = recap_memories.select_stage_memories("core_expectation", slice_complete, data_dir=tmp_path)
    assert skp_full == []
    m06_full = next(c for c in inj_full if c["id"] == "M06")
    assert m06_full["injection_status"] == "full"
    assert m06_full["missing_data"] == []
