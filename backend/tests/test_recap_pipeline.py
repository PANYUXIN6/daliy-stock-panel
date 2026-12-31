"""四步白盒流水线（recap_pipeline.py）核心契约与状态机单元测试。"""
from __future__ import annotations

import json

import pytest

from app import secrets_store
from app.jobs import daily_pipeline
from app.services import auth, recap_memories, recap_pipeline, recap_slices
from app.services.ai_credits import CreditStore, current_credit_task
from app.services.recap_memories import STAGE_IDS
from app.services.recap_pipeline import PipelineRunningError, UpstreamStageMissingError


def _valid_stage_json(stage: str, *, suffix: str = "") -> str:
    base: dict = {
        "stage": stage,
        "verdict_tag": f"{stage[:6]}结论{suffix}"[:24],
        "summary_80c": f"{stage} 客观结论摘要{suffix}"[:80],
        "key_points": [f"{stage} 关键证据 1"],
        "cited_memory_ids": ["M01", "M04", "M05", "M06", "M_HALLUCINATED"],
    }
    if stage == "index_style":
        base["direction_bias"] = "range_structural"
        base["invalidation"] = "上证放量跌破前低"
    elif stage == "abnormal_ecology":
        base["regime_preference"] = "multi_wave"
        base["benchmark_symbols"] = ["000001.SZ"]
    elif stage == "branch_verdict":
        base["branch_verdicts"] = [
            {
                "sector_id": "S1",
                "sector_name": "AI算力",
                "tag": "真主线扩张",
                "reason": "晋级率高且中位健康",
            },
            {
                "sector_id": "S2",
                "sector_name": "机器人",
                "tag": "主线证伪降级轮动",
                "reason": "中位大面扩散",
            },
        ]
    elif stage == "core_expectation":
        base["stock_warnings"] = [
            {
                "symbol": "000001.SZ",
                "name": "算力龙",
                "polarity": "positive_karwei",
                "tag": "弱转强卡位",
                "reason": "逆势封板且无异动束缚",
            }
        ]
    return json.dumps(base, ensure_ascii=False)


def _mock_stage_slice(day: str, stage: str, *, available: bool = True) -> dict:
    if stage == "index_style":
        return {
            "as_of": day,
            "evening_report_available": available,
            "indices": {
                "000001.SH": {
                    "continuous_days": 5,
                    "daily": [
                        ["2026-10-19", 3000.0, 3010.0, 2990.0, 3005.0, 0.002],
                        [day, 3005.0, 3020.0, 3000.0, 3015.0, 0.003],
                    ],
                },
                "399006.SZ": {
                    "continuous_days": 5,
                    "daily": [
                        ["2026-10-19", 2000.0, 2010.0, 1990.0, 2005.0, 0.002],
                        [day, 2005.0, 2020.0, 2000.0, 2015.0, 0.005],
                    ],
                },
            },
        }
    if stage == "abnormal_ecology":
        return {
            "as_of": day,
            "evening_report_available": available,
            "samples": [{"symbol": "000001.SZ", "name": "算力龙", "kind": "severe"}],
        }
    if stage == "branch_verdict":
        return {
            "as_of": day,
            "evening_report_available": available,
            "top_branches": [
                {"sector_id": "S1", "sector_name": "AI算力", "mid_health": {"mid_big_loss_rate": 0.1}, "seal_sequence": []},
                {"sector_id": "S2", "sector_name": "机器人", "mid_health": {"mid_big_loss_rate": 0.5}, "seal_sequence": []},
            ],
            "news_catalyst": {
                "coverage_status": "complete",
                "ext_news_enabled": False,
                "branches": {
                    "S1": {"status": "no_recent_material_announcement", "covered_leaders": 1, "total_leaders": 1, "items": []},
                    "S2": {"status": "no_recent_material_announcement", "covered_leaders": 1, "total_leaders": 1, "items": []},
                },
            },
        }
    return {
        "as_of": day,
        "evening_report_available": available,
        "degraded_without_evening_report": not available,
        "stocks": [
            {
                "symbol": "000001.SZ",
                "name": "算力龙",
                "remaining_abnormal_headroom": {"status": "known"},
                "beta_pos": 1.3,
                "beta_neg": 0.7,
                "recent_5d": [[day, 0.1, 5e8, 1.0, 3]],
            }
        ],
    }


def _patch_slices(monkeypatch, *, available: bool = True):
    monkeypatch.setattr(
        recap_slices,
        "check_slice_availability",
        lambda _dir, _day: {
            "evening_report_available": available,
            "degraded_without_evening_report": not available,
        },
    )
    monkeypatch.setattr(
        recap_slices,
        "build_stage_slice",
        lambda _dir, day, stage: (
            _mock_stage_slice(day, stage, available=available),
            {
                "evening_report_available": available,
                "degraded_without_evening_report": not available,
            },
        ),
    )


async def test_stateless_4_stage_run_snapshots_and_cited_id_filter(tmp_path, monkeypatch):
    _patch_slices(monkeypatch)
    published: list[list[str]] = []
    monkeypatch.setattr(
        recap_pipeline,
        "publish_data_update",
        lambda _dir, datasets, **_kw: published.append(list(datasets)),
    )
    monkeypatch.setattr(
        recap_memories,
        "publish_data_update",
        lambda _dir, datasets, **_kw: None,
    )

    recorded_messages: list[list[dict]] = []

    async def fake_generate(messages, **_kwargs):
        recorded_messages.append(list(messages))
        idx = len(recorded_messages) - 1
        stage = STAGE_IDS[idx]
        # 包一层 Markdown fence 测试剥离
        return f"```json\n{_valid_stage_json(stage)}\n```"

    monkeypatch.setattr(recap_pipeline.ai_provider, "generate_ai_text", fake_generate)

    events = [
        json.loads(line)
        async for line in recap_pipeline.stream_pipeline_run(tmp_path, "2026-10-20")
    ]
    assert len(recorded_messages) == 4
    # 断言每步均严格全新 2-message 上下文，且上游只传 verdict_tag/summary_80c
    for idx, msgs in enumerate(recorded_messages):
        assert [m["role"] for m in msgs] == ["system", "user"]
        user_content = msgs[1]["content"]
        assert "关键证据" not in user_content
        if idx > 0:
            prev_stage = STAGE_IDS[idx - 1]
            assert prev_stage in user_content

    done_events = [e for e in events if e["type"] == "stage_done"]
    assert [e["stage"] for e in done_events] == list(STAGE_IDS)
    assert events[-1] == {"type": "done", "as_of": "2026-10-20", "status": "completed"}
    assert all(ds == ["review"] for ds in published)

    # 校验 cited_memory_ids 仅保留当次注入快照内合法 ID（过滤 M_HALLUCINATED 及跨环节 ID）
    archive = recap_pipeline.get_archive(tmp_path, "2026-10-20")
    assert archive is not None
    assert archive["status"] == "completed"
    assert archive["stages"]["index_style"]["output"]["cited_memory_ids"] == ["M01"]
    assert archive["stages"]["abnormal_ecology"]["output"]["cited_memory_ids"] == ["M04"]
    assert archive["stages"]["branch_verdict"]["output"]["cited_memory_ids"] == ["M05"]
    assert archive["stages"]["core_expectation"]["output"]["cited_memory_ids"] == ["M06"]

    # 修改记忆卡不影响历史归档快照
    snap_before = archive["stages"]["index_style"]["injected_memories_snapshot"]
    recap_memories.update_memory("M01", {"title": "已修改的新标题"}, data_dir=tmp_path)
    recap_memories.delete_memory("M02", data_dir=tmp_path)
    reloaded = recap_pipeline.get_archive(tmp_path, "2026-10-20")
    assert reloaded["stages"]["index_style"]["injected_memories_snapshot"] == snap_before

    # 摘要徽章
    summary = recap_pipeline.build_summary(tmp_path, "2026-10-20")
    assert summary["status"] == "ok"
    assert summary["mindset_badge"]["stage"] == "index_style"
    assert summary["branch_badges"]["S1"]["tone"] == "positive"
    assert summary["branch_badges"]["S2"]["tone"] == "danger"
    assert summary["stock_badges"]["000001.SZ"]["stage"] == "core_expectation"


async def test_rerun_requires_upstream_and_marks_downstream_stale(tmp_path, monkeypatch):
    _patch_slices(monkeypatch)
    monkeypatch.setattr(recap_pipeline, "publish_data_update", lambda *_a, **_kw: None)
    monkeypatch.setattr(recap_memories, "publish_data_update", lambda *_a, **_kw: None)

    # 尚无归档时重跑第 2 步 -> UPSTREAM_STAGE_MISSING
    with pytest.raises(UpstreamStageMissingError) as missing:
        recap_pipeline.validate_rerun_prerequisites(tmp_path, "2026-10-20", "abnormal_ecology")
    assert missing.value.code == "UPSTREAM_STAGE_MISSING"

    # 先跑完 4 步
    idx_counter = {"n": 0}

    async def run_all(_msgs, **_kw):
        s = STAGE_IDS[idx_counter["n"]]
        idx_counter["n"] += 1
        return _valid_stage_json(s)

    monkeypatch.setattr(recap_pipeline.ai_provider, "generate_ai_text", run_all)
    _ = [line async for line in recap_pipeline.stream_pipeline_run(tmp_path, "2026-10-20")]

    # 重跑第 2 步（reuse_slice=True）
    slice_calls = {"n": 0}

    def fail_if_called(*_a, **_kw):
        slice_calls["n"] += 1
        return {"rebuilt": True}, {"evening_report_available": True, "degraded_without_evening_report": False}

    monkeypatch.setattr(recap_slices, "build_stage_slice", fail_if_called)
    monkeypatch.setattr(
        recap_pipeline.ai_provider,
        "generate_ai_text",
        lambda _msgs, **_kw: _async_return(_valid_stage_json("abnormal_ecology", suffix="重跑")),
    )

    rerun_events = [
        json.loads(line)
        async for line in recap_pipeline.stream_pipeline_rerun(
            tmp_path, "2026-10-20", "abnormal_ecology", reuse_slice=True,
        )
    ]
    assert slice_calls["n"] == 0
    assert any(e["type"] == "stage_done" and e["stage"] == "abnormal_ecology" for e in rerun_events)

    archive = recap_pipeline.get_archive(tmp_path, "2026-10-20")
    assert archive["stages"]["index_style"]["stale_upstream"] is False
    assert archive["stages"]["abnormal_ecology"]["stale_upstream"] is False
    assert "重跑" in archive["stages"]["abnormal_ecology"]["output"]["verdict_tag"]
    # 下游 3/4 保留旧结果并标 stale_upstream=True
    assert archive["stages"]["branch_verdict"]["stale_upstream"] is True
    assert archive["stages"]["branch_verdict"]["output"] is not None
    assert archive["stages"]["core_expectation"]["stale_upstream"] is True
    assert archive["stages"]["core_expectation"]["output"] is not None


async def _async_return(value):
    return value


async def test_schema_retry_failure_emits_stage_schema_invalid_and_partial_status(tmp_path, monkeypatch):
    _patch_slices(monkeypatch)
    monkeypatch.setattr(recap_pipeline, "publish_data_update", lambda *_a, **_kw: None)
    monkeypatch.setattr(recap_memories, "publish_data_update", lambda *_a, **_kw: None)

    responses = [
        _valid_stage_json("index_style"),
        "broken json 1",
        "broken json 2",
    ]

    async def fake_gen(_msgs, **_kw):
        return responses.pop(0)

    monkeypatch.setattr(recap_pipeline.ai_provider, "generate_ai_text", fake_gen)

    events = [
        json.loads(line)
        async for line in recap_pipeline.stream_pipeline_run(tmp_path, "2026-10-20")
    ]
    err = next(e for e in events if e["type"] == "error")
    assert err["stage"] == "abnormal_ecology"
    assert err["code"] == "STAGE_SCHEMA_INVALID"
    assert events[-1] == {"type": "done", "as_of": "2026-10-20", "status": "partial"}

    archive = recap_pipeline.get_archive(tmp_path, "2026-10-20")
    assert archive["status"] == "partial"
    assert archive["stages"]["index_style"]["status"] == "done"
    assert archive["stages"]["abnormal_ecology"]["status"] == "error"
    # 完成 index_style 时摘要仍返回 status="ok"
    summary = recap_pipeline.build_summary(tmp_path, "2026-10-20")
    assert summary["status"] == "ok"
    assert summary["branch_badges"] == {}
    assert summary["stock_badges"] == {}


async def test_same_day_concurrency_and_background_admin_idempotency(tmp_path, monkeypatch):
    _patch_slices(monkeypatch)
    monkeypatch.setattr(recap_pipeline, "publish_data_update", lambda *_a, **_kw: None)
    monkeypatch.setattr(recap_memories, "publish_data_update", lambda *_a, **_kw: None)
    monkeypatch.setattr(secrets_store, "get_ai_key", lambda: "sk-test-admin")

    accounts = auth.AuthStore(tmp_path)
    admin = accounts.bootstrap("admin", "initial-password")
    credit_store = CreditStore(tmp_path)

    # 模拟同日并发锁已被占用
    lock_token = recap_pipeline.acquire_run("2026-10-20")
    assert lock_token is not None
    try:
        with pytest.raises(PipelineRunningError) as conflict:
            async for _ in recap_pipeline.stream_pipeline_run(tmp_path, "2026-10-20"):
                pass
        assert conflict.value.code == "PIPELINE_ALREADY_RUNNING"
        # 后台任务同日冲突静默跳过
        skipped = await recap_pipeline.run_admin_background_pipeline(tmp_path, "2026-10-20", admin["id"])
        assert skipped == {"status": "skipped", "reason": "already_running"}
    finally:
        recap_pipeline.release_run("2026-10-20", owner=lock_token)

    # 正常后台运行：通过 begin_admin_background_task 记账，不推送外部渠道
    pushed_calls: list = []
    monkeypatch.setattr(daily_pipeline, "push_review_channels", lambda *a, **kw: pushed_calls.append(a))

    llm_calls = {"n": 0}

    async def metered_llm(_msgs, **_kw):
        task = current_credit_task()
        assert task is not None
        call = task.reserve_call(800, 400)
        task.settle_call(call.id, 2000, prompt_tokens=500, completion_tokens=100)
        stage = STAGE_IDS[llm_calls["n"]]
        llm_calls["n"] += 1
        return _valid_stage_json(stage)

    monkeypatch.setattr(recap_pipeline.ai_provider, "generate_ai_text", metered_llm)

    res1 = await recap_pipeline.run_admin_background_pipeline(tmp_path, "2026-10-20", admin["id"])
    assert res1["status"] == "completed"
    assert llm_calls["n"] == 4
    assert pushed_calls == []

    usage = credit_store.usage_for_users([accounts.get_user(admin["id"])])[admin["id"]]
    assert usage["total_calls"] == 4
    assert usage["total_tokens"] == 2400

    # 同日再次后台触发幂等跳过，不再调用 LLM 或新增账单
    res2 = await recap_pipeline.run_admin_background_pipeline(tmp_path, "2026-10-20", admin["id"])
    assert res2 == {"status": "skipped", "reason": "already_completed"}
    assert llm_calls["n"] == 4


def test_push_pipeline_report_delegates_to_push_review_channels(tmp_path, monkeypatch):
    monkeypatch.setattr(recap_pipeline, "publish_data_update", lambda *_a, **_kw: None)
    assert recap_pipeline.push_pipeline_report(tmp_path, "2026-10-20") is None

    recap_pipeline._save_archive(
        tmp_path,
        "2026-10-20",
        {
            "as_of": "2026-10-20",
            "status": "completed",
            "updated_at": "2026-10-20T16:10:00+08:00",
            "evening_report_available": True,
            "degraded_without_evening_report": False,
            "stages": {
                "index_style": {
                    "status": "done",
                    "output": json.loads(_valid_stage_json("index_style")),
                    "stale_upstream": False,
                }
            },
        },
    )
    captured: list[tuple] = []
    monkeypatch.setattr(
        daily_pipeline,
        "push_review_channels",
        lambda content, meta, **kw: captured.append((content, meta, kw)) or {
            "pushed": True,
            "channels": [{"channel": "feishu", "status": "sent"}],
        },
    )
    res = recap_pipeline.push_pipeline_report(tmp_path, "2026-10-20")
    assert res == {"pushed": True, "channels": [{"channel": "feishu", "status": "sent"}]}
    assert "2026-10-20 四步白盒复盘简报" in captured[0][0]


async def test_already_acquired_generators_never_release_caller_lock_and_owner_token_isolates_handoff(
    tmp_path, monkeypatch
):
    _patch_slices(monkeypatch)
    monkeypatch.setattr(recap_pipeline, "publish_data_update", lambda *_a, **_kw: None)
    monkeypatch.setattr(recap_memories, "publish_data_update", lambda *_a, **_kw: None)

    counter = {"n": 0}

    async def fake_generate(_msgs, **_kw):
        stage = STAGE_IDS[counter["n"] % len(STAGE_IDS)]
        counter["n"] += 1
        return _valid_stage_json(stage)

    monkeypatch.setattr(recap_pipeline.ai_provider, "generate_ai_text", fake_generate)

    as_of = "2026-10-20"
    owner_a = recap_pipeline.acquire_run(as_of)
    assert owner_a is not None
    try:
        run_events = [
            json.loads(line)
            async for line in recap_pipeline.stream_pipeline_run(
                tmp_path, as_of, already_acquired=True,
            )
        ]
        assert run_events[-1]["type"] == "done"
        # already_acquired=True 时，生成器结束不得提前释放外层持有的锁
        assert recap_pipeline.acquire_run(as_of) is None

        rerun_events = [
            json.loads(line)
            async for line in recap_pipeline.stream_pipeline_rerun(
                tmp_path, as_of, "abnormal_ecology", already_acquired=True,
            )
        ]
        assert rerun_events[-1]["type"] == "done"
        assert recap_pipeline.acquire_run(as_of) is None
    finally:
        assert recap_pipeline.release_run(as_of, owner=owner_a) is True

    # A 释放后 B 拿到锁；A 延迟重复释放不得误释 B 的锁，C 必须被拒，B 释放后 C 才能进入
    owner_b = recap_pipeline.acquire_run(as_of)
    assert owner_b is not None
    try:
        assert recap_pipeline.release_run(as_of, owner=owner_a) is False
        assert recap_pipeline.acquire_run(as_of) is None
    finally:
        assert recap_pipeline.release_run(as_of, owner=owner_b) is True

    owner_c = recap_pipeline.acquire_run(as_of)
    assert owner_c is not None
    assert recap_pipeline.release_run(as_of, owner=owner_c) is True



async def test_tiered_injection_prompt_whitelist_frozen_revision_and_reuse_slice(tmp_path, monkeypatch):
    monkeypatch.setattr(recap_pipeline, "publish_data_update", lambda *_a, **_kw: None)
    monkeypatch.setattr(recap_memories, "publish_data_update", lambda *_a, **_kw: None)

    degraded_card = recap_memories.create_memory(
        {
            "stage": "index_style",
            "title": "转折窗口卡",
            "condition": "日线或小时线低九",
            "principle": "分开记录时间与位置",
            "invalidation_condition": "距20日低点超2%或破位失效",
            "data_requirements": {"any_of": ["sh_daily_nine", "sh_intraday_5d"], "optional": ["sh_position_20d"]},
        },
        data_dir=tmp_path,
    )
    skipped_card = recap_memories.create_memory(
        {
            "stage": "index_style",
            "title": "缩量衰减卡",
            "condition": "60日缩量",
            "principle": "记录卖压衰减",
            "data_requirements": {"all_of": ["market_amount_60d"]},
        },
        data_dir=tmp_path,
    )
    # 设为 verified 后启用来验证归档冻结 revision/verification_status
    recap_memories.update_memory(degraded_card.id, {"verification_status": "verified", "enabled": True}, data_dir=tmp_path)
    recap_memories.update_memory(skipped_card.id, {"enabled": True}, data_dir=tmp_path)

    old_slice = {
        "as_of": "2026-10-20",
        "evening_report_available": True,
        "market_amount": {"today": None, "prev": None, "percentile": {"60": None}},
        "indices": {
            "000001.SH": {
                "continuous_days": 14,
                "daily": [
                    ["2026-10-19", 3000.0, 3010.0, 2990.0, 3005.0, 0.002],
                    ["2026-10-20", 3005.0, 3020.0, 3000.0, 3015.0, 0.003],
                ],
                "daily_nine": {"direction": "low", "count": 9, "trigger": "low", "left_censored": False},
                "levels": {},
                "ma": {"20": None},
            },
            "399006.SZ": {
                "continuous_days": 14,
                "daily": [
                    ["2026-10-19", 2000.0, 2010.0, 1990.0, 2005.0, 0.002],
                    ["2026-10-20", 2005.0, 2020.0, 2000.0, 2015.0, 0.005],
                ],
            },
        },
        "intraday": {"indices": {"000001.SH": {"gaps": {"2026-10-20": "分钟不完整"}, "triggers": None}}},
    }
    monkeypatch.setattr(
        recap_slices,
        "check_slice_availability",
        lambda _dir, _day: {"evening_report_available": True, "degraded_without_evening_report": False},
    )
    monkeypatch.setattr(
        recap_slices,
        "build_stage_slice",
        lambda _dir, day, stage: (
            old_slice if stage == "index_style" else _mock_stage_slice(day, stage),
            {"evening_report_available": True, "degraded_without_evening_report": False},
        ),
    )

    captured_msgs: list[list[dict]] = []

    async def fake_llm(messages, **_kw):
        captured_msgs.append(list(messages))
        stage = STAGE_IDS[len(captured_msgs) - 1]
        if stage == "index_style":
            return json.dumps(
                {
                    "stage": "index_style",
                    "direction_bias": "range_structural",
                    "verdict_tag": "缩量观察",
                    "summary_80c": "日线低九但小时线与20日位置缺失",
                    "key_points": ["上证60分钟线存在缺口"],
                    "invalidation": "放量破位",
                    "cited_memory_ids": ["M01", degraded_card.id, skipped_card.id],
                },
                ensure_ascii=False,
            )
        return _valid_stage_json(stage)

    monkeypatch.setattr(recap_pipeline.ai_provider, "generate_ai_text", fake_llm)
    events = [json.loads(line) async for line in recap_pipeline.stream_pipeline_run(tmp_path, "2026-10-20")]

    # stage_slice 事件包含 skipped_memories 与降级元数据
    s1_slice_evt = next(e for e in events if e["type"] == "stage_slice" and e["stage"] == "index_style")
    assert [s["id"] for s in s1_slice_evt["skipped_memories"]] == [skipped_card.id]
    assert s1_slice_evt["skipped_memories"][0]["revision"] == 1
    assert s1_slice_evt["skipped_memories"][0]["verification_status"] == "pending"

    # LLM prompt 含 invalidation_condition、data_status="degraded"、runtime_constraint 且不含 skipped_card
    sys_prompt = captured_msgs[0][0]["content"]
    assert degraded_card.id in sys_prompt and skipped_card.id not in sys_prompt
    assert "距20日低点超2%或破位失效" in sys_prompt
    assert '"data_status": "degraded"' in sys_prompt
    assert "2026-10-20 分钟不完整" in sys_prompt
    assert "时间信号" in sys_prompt and "位置条件" in sys_prompt

    # cited_memory_ids 仅来自 injected_memories_snapshot（允许 degraded，绝不含 skipped）
    arch = recap_pipeline.get_archive(tmp_path, "2026-10-20")
    assert arch is not None
    s1 = arch["stages"]["index_style"]
    assert s1["output"]["cited_memory_ids"] == ["M01", degraded_card.id]
    deg_snap = next(c for c in s1["injected_memories_snapshot"] if c["id"] == degraded_card.id)
    assert deg_snap["revision"] == 1 and deg_snap["verification_status"] == "verified"
    assert deg_snap["injection_status"] == "degraded"

    # 事后改版卡片递增 revision 并回落 pending，不影响已归档快照
    recap_memories.update_memory(degraded_card.id, {"principle": "改版后思路"}, data_dir=tmp_path)
    reloaded = recap_pipeline.get_archive(tmp_path, "2026-10-20")
    reloaded_deg = next(c for c in reloaded["stages"]["index_style"]["injected_memories_snapshot"] if c["id"] == degraded_card.id)
    assert reloaded_deg["revision"] == 1 and reloaded_deg["verification_status"] == "verified"

    # reuse_slice=True 重跑必须按旧切片降级（不调用 build_stage_slice 借用最新行情）
    recap_memories.update_memory(degraded_card.id, {"enabled": True}, data_dir=tmp_path)
    monkeypatch.setattr(
        recap_slices,
        "build_stage_slice",
        lambda *_a, **_kw: pytest.fail("reuse_slice=True 不得重建最新切片"),
    )
    monkeypatch.setattr(
        recap_pipeline.ai_provider,
        "generate_ai_text",
        lambda _m, **_kw: _async_return(_valid_stage_json("index_style", suffix="复用")),
    )
    rerun_evts = [
        json.loads(line)
        async for line in recap_pipeline.stream_pipeline_rerun(tmp_path, "2026-10-20", "index_style", reuse_slice=True)
    ]
    rerun_slice_evt = next(e for e in rerun_evts if e["type"] == "stage_slice")
    rerun_deg = next(c for c in rerun_slice_evt["injected_memories_snapshot"] if c["id"] == degraded_card.id)
    assert rerun_deg["revision"] == 2 and rerun_deg["injection_status"] == "degraded"
    assert "2026-10-20 分钟不完整" in rerun_deg["runtime_constraint"]
    assert [s["id"] for s in rerun_slice_evt["skipped_memories"]] == [skipped_card.id]


def test_legacy_archive_loads_with_safe_defaults(tmp_path):
    legacy = {
        "as_of": "2026-10-15",
        "status": "completed",
        "updated_at": "2026-10-15T16:10:00+08:00",
        "evening_report_available": True,
        "degraded_without_evening_report": False,
        "stages": {
            "index_style": {
                "status": "done",
                "elapsed_ms": 100,
                "data_slice": {"as_of": "2026-10-15"},
                "upstream_tags": [],
                "injected_memories_snapshot": [
                    {"id": "M01", "stage": "index_style", "title": "旧卡", "condition": "c", "principle": "p", "enabled": True}
                ],
                "output": {"stage": "index_style", "verdict_tag": "观察", "summary_80c": "旧摘要", "key_points": [], "cited_memory_ids": ["M01"]},
                "stale_upstream": False,
                "error": None,
            }
        },
    }
    path = recap_pipeline.archive_path(tmp_path, "2026-10-15")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")

    loaded = recap_pipeline.get_archive(tmp_path, "2026-10-15")
    assert loaded is not None
    s1 = loaded["stages"]["index_style"]
    assert s1["skipped_memories"] == []
    snap = s1["injected_memories_snapshot"][0]
    assert snap["revision"] == 1
    assert snap["verification_status"] == "unassessed"
    assert snap["invalidation_condition"] == ""
    assert snap["injection_status"] == "full"
    assert snap["missing_data"] == []
    assert snap["runtime_constraint"] is None


async def test_v2_upstream_context_whitelists_polarity_badges_and_legacy_defaults(tmp_path, monkeypatch):
    _patch_slices(monkeypatch)
    monkeypatch.setattr(recap_pipeline, "publish_data_update", lambda *_a, **_kw: None)
    monkeypatch.setattr(recap_memories, "publish_data_update", lambda *_a, **_kw: None)

    hooks: list[tuple[str, str]] = []
    monkeypatch.setattr(
        recap_pipeline.recap_scorecard,
        "sync_scorecard",
        lambda _dir, day: hooks.append(("sync_scorecard", day)) or {},
    )
    monkeypatch.setattr(
        recap_pipeline.recap_catalysts,
        "prefetch_recap_announcements",
        lambda _dir, day, **_kw: hooks.append(("prefetch", day)) or {},
    )

    recorded_msgs: list[tuple[str, list[dict]]] = []
    # Stage 2 首轮给非法 benchmark_symbols -> 触发带错重试；
    # Stage 3 首轮遗漏 S2 -> 重试后用 sector_name "AI算力" 误填 sector_id 触发唯一归一；
    # Stage 4 首轮给非法 symbol -> 重试后输出 "弱转强卡位" + positive_karwei 验证正向色（防“弱”字误染红）
    responses = [
        _valid_stage_json("index_style"),
        json.dumps({
            "stage": "abnormal_ecology",
            "regime_preference": "multi_wave",
            "benchmark_symbols": ["999999.SZ"],
            "verdict_tag": "多波试错",
            "summary_80c": "非法标杆测试",
            "key_points": [],
            "cited_memory_ids": [],
        }, ensure_ascii=False),
        _valid_stage_json("abnormal_ecology"),
        json.dumps({
            "stage": "branch_verdict",
            "verdict_tag": "主线分化",
            "summary_80c": "遗漏分支测试",
            "key_points": [],
            "cited_memory_ids": [],
            "branch_verdicts": [{"sector_id": "S1", "sector_name": "AI算力", "tag": "真主线扩张", "reason": "强势"}],
        }, ensure_ascii=False),
        json.dumps({
            "stage": "branch_verdict",
            "verdict_tag": "主线分化",
            "summary_80c": "归一分支测试",
            "key_points": [],
            "cited_memory_ids": ["M05"],
            "branch_verdicts": [
                {"sector_id": "AI算力", "sector_name": "AI算力", "tag": "真主线扩张", "reason": "强扩张"},
                {"sector_id": "S2", "sector_name": "机器人", "tag": "主线证伪降级轮动", "reason": "中位崩塌"},
            ],
        }, ensure_ascii=False),
        json.dumps({
            "stage": "core_expectation",
            "verdict_tag": "核心检验",
            "summary_80c": "非法代码测试",
            "key_points": [],
            "cited_memory_ids": [],
            "stock_warnings": [{"symbol": "888888.SZ", "name": "编造股", "polarity": "negative_warning", "tag": "警示", "reason": "x"}],
        }, ensure_ascii=False),
        _valid_stage_json("core_expectation"),
    ]

    async def fake_llm(messages, **_kw):
        recorded_msgs.append((messages[1]["content"], list(messages)))
        return responses.pop(0)

    monkeypatch.setattr(recap_pipeline.ai_provider, "generate_ai_text", fake_llm)
    events = [json.loads(line) async for line in recap_pipeline.stream_pipeline_run(tmp_path, "2026-10-20")]
    assert events[-1] == {"type": "done", "as_of": "2026-10-20", "status": "completed"}

    # 校验前置钩子顺序：sync_scorecard 在第 1 步前，prefetch 在第 3 步前，结束后再次 sync_scorecard
    assert hooks[0] == ("sync_scorecard", "2026-10-20")
    assert ("prefetch", "2026-10-20") in hooks
    assert hooks[-1] == ("sync_scorecard", "2026-10-20")

    # 第 4 步请求必须携带第 3 步完整 branch_verdicts
    s4_user_prompt = recorded_msgs[-1][0]
    assert '"branch_verdicts"' in s4_user_prompt
    assert '"真主线扩张"' in s4_user_prompt
    assert '"主线证伪降级轮动"' in s4_user_prompt

    # 第 3 步 sector_name "AI算力" 已自动归一为 "S1"
    archive = recap_pipeline.get_archive(tmp_path, "2026-10-20")
    assert archive is not None
    assert archive["version"] == recap_pipeline.PIPELINE_VERSION
    s3_bvs = archive["stages"]["branch_verdict"]["output"]["branch_verdicts"]
    assert [bv["sector_id"] for bv in s3_bvs] == ["S1", "S2"]

    # 影子徽章：即使 tag 含“弱”字（"弱转强卡位"），polarity="positive_karwei" 确定性映射为 positive
    summary = recap_pipeline.build_summary(tmp_path, "2026-10-20")
    assert summary["stock_badges"]["000001.SZ"]["tone"] == "positive"
    assert summary["stock_badges"]["000001.SZ"]["polarity"] == "positive_karwei"
    # 分支徽章支持 sector_id 优先 + sector_name 回退匹配
    assert summary["branch_badges"]["S1"]["tone"] == "positive"
    assert summary["branch_badges"]["AI算力"]["tone"] == "positive"
    assert summary["branch_badges"]["机器人"]["tone"] == "danger"

    # 旧归档缺 direction_bias / regime_preference / polarity 优雅补默认值
    legacy_path = recap_pipeline.archive_path(tmp_path, "2026-10-14")
    legacy_path.write_text(
        json.dumps({
            "as_of": "2026-10-14",
            "status": "completed",
            "updated_at": "2026-10-14T16:10:00+08:00",
            "evening_report_available": True,
            "degraded_without_evening_report": False,
            "stages": {
                "index_style": {"status": "done", "output": {"stage": "index_style", "verdict_tag": "偏强", "summary_80c": "旧1", "key_points": [], "cited_memory_ids": []}},
                "abnormal_ecology": {"status": "done", "output": {"stage": "abnormal_ecology", "verdict_tag": "常态", "summary_80c": "旧2", "key_points": [], "cited_memory_ids": []}},
                "core_expectation": {"status": "done", "output": {"stage": "core_expectation", "verdict_tag": "警示", "summary_80c": "旧4", "key_points": [], "cited_memory_ids": [], "stock_warnings": [{"symbol": "000001.SZ", "name": "甲", "tag": "分歧预警", "reason": "旧理由"}]}},
            },
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    loaded = recap_pipeline.get_archive(tmp_path, "2026-10-14")
    assert loaded is not None
    assert loaded["stages"]["index_style"]["output"]["direction_bias"] is None
    assert loaded["stages"]["abnormal_ecology"]["output"]["regime_preference"] is None
    assert loaded["stages"]["core_expectation"]["output"]["stock_warnings"][0]["polarity"] == "negative_warning"
    legacy_sum = recap_pipeline.build_summary(tmp_path, "2026-10-14")
    assert legacy_sum["stock_badges"]["000001.SZ"]["tone"] == "danger"


async def test_empty_top_branches_rejects_fabricated_branch_verdicts(tmp_path, monkeypatch):
    """P2 #8 回归：top_branches 为空时仍须强制白名单校验，拒绝 LLM 编造的分支定性。"""
    empty_slice = {"as_of": "2026-10-20", "top_branches": []}
    fabricated_raw = json.dumps({
        "stage": "branch_verdict",
        "verdict_tag": "编造主线",
        "summary_80c": "无热门分支却输出 A",
        "key_points": [],
        "cited_memory_ids": [],
        "branch_verdicts": [
            {"sector_id": "A", "sector_name": "编造分支", "tag": "真主线扩张", "reason": "捏造"},
        ],
    }, ensure_ascii=False)
    with pytest.raises(ValueError, match="branch_verdicts"):
        recap_pipeline._validate_stage_output("branch_verdict", fabricated_raw, set(), empty_slice)

    valid_empty_raw = json.dumps({
        "stage": "branch_verdict",
        "verdict_tag": "无明显主线",
        "summary_80c": "当日无热门分支",
        "key_points": [],
        "cited_memory_ids": [],
        "branch_verdicts": [],
    }, ensure_ascii=False)
    ok = recap_pipeline._validate_stage_output("branch_verdict", valid_empty_raw, set(), empty_slice)
    assert ok["branch_verdicts"] == []

    # 流水线中连续 2 次编造分支 -> STAGE_SCHEMA_INVALID，绝不入库第 4 步
    monkeypatch.setattr(recap_pipeline, "publish_data_update", lambda *_a, **_kw: None)
    monkeypatch.setattr(recap_memories, "publish_data_update", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        recap_slices,
        "check_slice_availability",
        lambda _dir, _day: {"evening_report_available": True, "degraded_without_evening_report": False},
    )
    monkeypatch.setattr(
        recap_slices,
        "build_stage_slice",
        lambda _dir, day, stage: (
            empty_slice if stage == "branch_verdict" else _mock_stage_slice(day, stage),
            {"evening_report_available": True, "degraded_without_evening_report": False},
        ),
    )
    monkeypatch.setattr(recap_pipeline.recap_catalysts, "prefetch_recap_announcements", lambda *_a, **_kw: {})

    responses = [
        _valid_stage_json("index_style"),
        _valid_stage_json("abnormal_ecology"),
        fabricated_raw,
        fabricated_raw,
    ]

    async def fake_llm(_msgs, **_kw):
        return responses.pop(0)

    monkeypatch.setattr(recap_pipeline.ai_provider, "generate_ai_text", fake_llm)
    events = [json.loads(line) async for line in recap_pipeline.stream_pipeline_run(tmp_path, "2026-10-20")]
    err = next(e for e in events if e["type"] == "error")
    assert err["stage"] == "branch_verdict"
    assert err["code"] == "STAGE_SCHEMA_INVALID"
    assert events[-1]["status"] == "partial"


async def test_pipeline_prefetch_wait_is_bounded_by_budget(tmp_path, monkeypatch):
    """P2 #10 回归：流水线调用公告预取受 asyncio.wait_for 总预算封顶，不阻塞第 3 步执行。"""
    import time

    _patch_slices(monkeypatch)
    monkeypatch.setattr(recap_pipeline, "publish_data_update", lambda *_a, **_kw: None)
    monkeypatch.setattr(recap_memories, "publish_data_update", lambda *_a, **_kw: None)
    monkeypatch.setattr(recap_pipeline, "_PREFETCH_BUDGET_S", 0.20)
    monkeypatch.setattr(
        recap_pipeline.recap_catalysts,
        "prefetch_recap_announcements",
        lambda *_a, **_kw: time.sleep(2.0),
    )

    counter = {"i": 0}

    async def fake_llm(_msgs, **_kw):
        stage = STAGE_IDS[counter["i"]]
        counter["i"] += 1
        return _valid_stage_json(stage)

    monkeypatch.setattr(recap_pipeline.ai_provider, "generate_ai_text", fake_llm)

    t0 = time.monotonic()
    events = [json.loads(line) async for line in recap_pipeline.stream_pipeline_run(tmp_path, "2026-10-20")]
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0
    assert events[-1] == {"type": "done", "as_of": "2026-10-20", "status": "completed"}
