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

from app.services import preferences, recap_memories
from app.services.recap_memories import (
    STAGE_IDS,
    MemoryCardCreate,
    MemoryCardUpdate,
    MemoryStorageReadError,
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

    # Create
    created = recap_memories.create_memory(
        MemoryCardCreate(
            stage="branch_verdict",
            title="  放量滞涨分支防诱多  ",
            condition="分支首板激增但中位回落",
            principle="首日高潮次日缩量分歧不接中后排",
            source_note="2026-10 复盘笔记",
        ),
        data_dir=tmp_path,
    )
    assert re.fullmatch(r"M_[0-9a-f]{8}", created.id)
    assert created.title == "放量滞涨分支防诱多"
    assert published == [["review"]]

    # Freeze snapshot before modifying/disabling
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
    # Snapshot remains unchanged
    assert snap_before[1]["title"] == "放量滞涨分支防诱多"
    assert snap_before[1]["enabled"] is True
    # Disabled card excluded from enabled list
    enabled_after = recap_memories.get_enabled_memories_for_stage("branch_verdict", data_dir=tmp_path)
    assert [c.id for c in enabled_after] == ["M05"]

    # Batch create (one atomic write + one publish)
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
    assert all(re.fullmatch(r"M_[0-9a-f]{8}", c.id) for c in batch)
    assert len(published) == 3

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
    assert drafts[0].source_note == "2026-10-20 笔记"
    assert len(seen_calls) == 1
    assert [m["role"] for m in seen_calls[0]] == ["system", "user"]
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
