"""Real publication/retention contracts for tiered evening storage."""
from __future__ import annotations

import copy
import gzip
import json
import logging
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import polars as pl
import pytest
from test_evening_report_observation import observation_inputs

from app.market_time import CN_TZ
from app.services import evening_report_jobs as jobs
from app.services import evening_report_tracking as tracking
from app.services import pipeline_jobs
from app.services.evening_report_archive import AUDIT_RETENTION_DAYS, SCHEMA_VERSION
from app.services.evening_report_engine import build_report
from app.services.evening_report_store import EveningReportStore, atomic_json


def rejected_inputs():
    inputs = observation_inputs()
    inputs.metadata = inputs.metadata.with_columns(
        pl.when(pl.col('symbol') == '000003.SZ').then(False)
        .otherwise(pl.col('trading_normal')).alias('trading_normal'))
    return inputs


def test_three_tiers_keep_comparable_snapshots_and_audit_denominators(tmp_path, private_owner):
    inputs = rejected_inputs()
    payload = build_report(inputs)
    original = copy.deepcopy(payload)
    store = EveningReportStore(tmp_path)
    saved = store.save(inputs.trade_date, payload, {'stock_generation': 'current'})
    assert payload == original  # Projection cannot mutate the live continuation state.
    assert saved['storage_version'] == SCHEMA_VERSION
    assert saved['selection_policy_version'] == 'mainline-track-v5'
    assert saved == store.get(inputs.trade_date)
    expected = {r['symbol']: r for r in payload['calculations']
                if r['selected'] or r['observation']['decision']['comparison_eligible']}
    assert {r['symbol'] for r in saved['records']} == set(expected)
    for row in saved['records']:
        assert row['observation'] == expected[row['symbol']]['observation']
    assert len(store.get(inputs.trade_date, view=True)['records']) == 15
    assert len(saved['records']) == 19
    audit = store.audit_rows(inputs.trade_date, saved['version'])
    assert len(audit) == 20
    rejected = next(r for r in audit if r['symbol'] == '000003.SZ')
    assert not rejected['decision']['comparison_eligible']
    assert rejected['decision']['steps'][0]['status'] == 'failed'
    assert rejected['hard_checks']['正常交易'] is False
    assert 'variables' not in rejected and 'features' not in rejected
    assert rejected['missing_features']
    assert saved['audit']['step_counts']['scope']['failed'] == 1

    boundary = store.candidate_boundary(inputs.trade_date, saved['version'])
    assert {r['symbol'] for r in boundary['records']} == set(expected)
    assert all(r['quota_limit'] in (1, 2) for r in boundary['records'])
    assert all(r['snapshot_ref'].startswith(saved['version'] + ':') for r in boundary['records'])

    tracking.refresh_tracking(tmp_path, inputs)
    history = tracking.audit_history(tmp_path, saved['version'])
    assert len(history['records']) == 20
    analysis = history['analyses'][0]['payload']
    assert analysis['audit_missingness']['return_20d']['groups']['all_unselected']['sample_count'] == 5
    assert analysis['windows']['1']['not_due'] == 19
    assert next(r for r in history['records'] if r['symbol'] == '000003.SZ')['performance'] == {}

    path = store.root / 'archive' / f"{saved['version']}.json.gz"
    with gzip.open(path, 'rt') as stream:
        disk = json.load(stream)
    assert 'state' not in disk and 'calculations' not in disk
    assert all('scores' not in sector for sector in disk['branches'])
    assert disk['records'][0]['observation']['values']['return_20d'] is not None
    assert disk['variable_definitions']['return_20d']['as_of'] == inputs.trade_date
    assert not (store.root / 'diagnostics').exists()


def test_retention_preserves_tracking_candidates_and_price_evidence(tmp_path, private_owner):
    inputs = rejected_inputs()
    store = EveningReportStore(tmp_path)
    saved = store.save(inputs.trade_date, build_report(inputs), {'stock_generation': 'current'})
    tracking.refresh_tracking(tmp_path, inputs)
    history_before = tracking.personal_history(tmp_path)
    before = date.fromisoformat(inputs.trade_date) + timedelta(days=AUDIT_RETENTION_DAYS)
    store.prune(before)
    assert store.audit_rows(inputs.trade_date, saved['version'])
    today = before + timedelta(days=1)
    result = store.prune(today)
    assert result['removed_files'] == 2  # only medium-term audit and pool boundary
    assert tracking.prune_tracking(tmp_path, today)['removed_audit_rows'] == 1
    assert store.audit_rows(inputs.trade_date, saved['version']) == []
    assert store.candidate_boundary(inputs.trade_date, saved['version']) is None
    assert store.get(inputs.trade_date) == saved
    assert saved['regime_route']['no_open']
    assert tracking.personal_history(tmp_path) == history_before
    assert len(tracking.audit_history(tmp_path, saved['version'])['records']) == 19
    assert store.prune(today)['removed_files'] == 0


def test_cancelled_database_retention_rolls_back_audit_deletion(tmp_path, private_owner):
    inputs = rejected_inputs()
    store = EveningReportStore(tmp_path)
    saved = store.save(inputs.trade_date, build_report(inputs), {'stock_generation': 'current'})
    tracking.refresh_tracking(tmp_path, inputs)
    before = tracking.audit_history(tmp_path, saved['version'])
    calls = 0

    def cancel_before_commit():
        nonlocal calls
        calls += 1
        if calls == 3:
            raise pipeline_jobs.JobCancelledError('cancel')

    with pytest.raises(pipeline_jobs.JobCancelledError):
        tracking.prune_tracking(tmp_path, date.fromisoformat(inputs.trade_date)
                                + timedelta(days=AUDIT_RETENTION_DAYS + 1), cancel_before_commit)
    assert tracking.audit_history(tmp_path, saved['version']) == before


def test_daily_ready_replacement_and_retention(tmp_path):
    store = EveningReportStore(tmp_path)
    day = '2026-10-09'
    for generation in ('first', 'latest'):
        store.save_readiness(day, {'complete': True, 'stock_generation': generation})
    assert store.readiness(day)['stock_generation'] == 'latest'
    assert [path.relative_to(store.root).as_posix() for path in store.root.rglob('*.json')] == [f'ready/{day}.json']
    store.prune(date(2026, 11, 9))
    assert store.readiness(day) is None


@pytest.mark.parametrize('damaged', [False, True])
def test_missing_published_file_is_local_and_cannot_be_overwritten(tmp_path, damaged, caplog):
    from app.api.evening_report import report as read_report

    store = EveningReportStore(tmp_path)
    first, second = '2026-10-09', '2026-10-12'
    payload = {'audit': {}, 'records': []}
    saved = store.save(first, payload, {})
    other = store.save(second, payload, {})
    path = store._base(saved).with_suffix('.json.gz')
    if damaged:
        path.write_bytes(b'incomplete')
    else:
        path.unlink()
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)))))
    result = read_report(req, date.fromisoformat(first), saved['version'])
    assert result['status'] == 'missing'
    assert any(r.name == 'app.services.evening_report_store' and r.levelno >= logging.WARNING
               and first in r.getMessage() for r in caplog.records)
    assert store.get(second, view=True)['version'] == other['version']
    with pytest.raises(ValueError, match='已发布'):
        store.save(first, payload, {})
    assert store.original_metadata(first)['version'] == saved['version']


def test_retention_refuses_a_symlink_outside_the_module(tmp_path):
    store = EveningReportStore(tmp_path)
    saved = store.save('2026-08-09', build_report(observation_inputs()), {})
    target = tmp_path / 'preserve.json'
    target.write_text('keep')
    audit = store.root / 'archive' / f"{saved['version']}.audit.json.gz"
    audit.unlink()
    audit.symlink_to(target)
    with pytest.raises(ValueError, match='目录'):
        store.prune(date(2029, 8, 10))
    assert target.read_text() == 'keep'


@pytest.mark.asyncio
async def test_retention_uses_existing_slot_and_does_not_repeat_success(tmp_path, monkeypatch):
    from app.services import job_runner

    store = EveningReportStore(tmp_path)
    store.save_readiness('2026-11-13', {'complete': False})
    registry = pipeline_jobs.JobStore(store_dir=tmp_path / 'jobs')
    monkeypatch.setattr(pipeline_jobs, 'job_store', registry)
    monkeypatch.setattr(jobs, 'cn_now', lambda: datetime(2026, 11, 13, 2, 10, tzinfo=CN_TZ))
    submit = AsyncMock(return_value={'job_id': 'maintenance'})
    monkeypatch.setattr(job_runner, 'submit_job', submit)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    assert (await jobs.run_retention(repo))['job_id'] == 'maintenance'
    args, kwargs = submit.call_args
    result = args[2](lambda *a, **k: None)()
    assert result['removed_files'] == 0 and result['removed_audit_rows'] == 0
    assert kwargs['pause_quotes'] is False and kwargs['datasets'] == []
    job_id, _ = registry.create(request_key=kwargs['request_key'])
    registry.start(job_id)
    registry.succeed(job_id, {})
    assert await jobs.run_retention(repo) is None


def test_earliest_plain_json_and_v2_packed_originals_remain_readable(tmp_path):
    store = EveningReportStore(tmp_path)
    for day, version, storage_version in [('2026-10-08', '1' * 32, None), ('2026-10-09', '2' * 32, 'evening-storage-v2')]:
        header = {'version': version, 'kind': 'original', 'storage_version': storage_version}
        atomic_json(store._path(day), {'versions': [header]})
        obs = {'variables': {'return_20d': {'value': .5}}}
        archive = {'trade_date': day, **header, 'selected': ['A'], 'records': [{'symbol': 'A', 'selected': True, 'observation': obs}]}
        path = store._base(header)
        if storage_version:
            atomic_json(path.with_suffix('.json.gz'), {**archive, 'variable_definitions': {'return_20d': {'unit': '小数'}}})
        else:
            atomic_json(path.with_suffix('.json'), archive)
            atomic_json(path.with_suffix('.view.json'), archive)

        assert store.get(day, view=True) is None
        assert store.get(day) is None
        assert store._path(day).exists() and store.dates() == []


def test_archive_report_view_and_assistant_catalog_expose_v4_fields(tmp_path):
    from app.custom.assistant.catalog.evening_report import (
        explain_evening_stock,
        get_evening_report,
    )
    from app.services.evening_report_store import report_view
    from scripts.export_evening_baseline import (
        build_current_groups,
        evaluation_segments,
        is_tradable_sample,
    )

    store = EveningReportStore(tmp_path)
    day = '2026-10-15'
    ecology = {
        'regime': 'multi_wave_tolerant',
        'stance_10d': 'loose',
        'severe_sample_count': 4,
        'severe_5d_limit_down_rate': 0.0,
        'severe_5d_new_high_rate': 0.75,
        'severe_3d_avg_premium': 0.08,
        'dodge_sample_count': 2,
        'dodge_3d_avg_premium': 0.02,
    }
    payload = {
        'trade_date': day,
        'next_trade_date': '2026-10-16',
        'rule_version': 'evening-v4',
        'attack_rule_version': 'attack-rule-v4',
        'abnormal_ecology': ecology,
        'branches': [{
            'id': 'S1', 'name': '主线甲', 'rank': 1, 'score': 92.0, 'is_persistent': True,
            'mid_health': {'mid_sample_count': 3, 'mid_big_loss_rate': 0.0, 'mid_avg_change': 0.02, 'rotation_degraded': False},
            'rotation_degraded': False,
        }],
        'selected': ['600001.SH'],
        'audit': {},
        'records': [{
            'symbol': '600001.SH', 'name': '龙头甲', 'selected': True,
            'observation': {
                'track': 'mainline',
                'primary_branch': {'id': 'S1', 'name': '主线甲', 'rotation_degraded': False},
                'niche': {'id': 'dragon', 'rank': 1},
                'pool': {'id': 'A', 'reason_code': 'attack_confirmed'},
                'attack': {'grade': 'A2', 'minute_coverage': {'status': 'pass', 'vwap_hold_ratio': 0.85, 'positive_amount_ratio': 0.62, 'volume_ratio_5m': 2.5}},
                'values': {
                    'effective_identity_score': 63.0, 'bypass_stalled': False,
                    'beta_pos': 1.4, 'beta_neg': 0.8, 'asymmetric_weakness': False,
                    'internal_noise': 123,
                },
                'eligibility': {'inputs': {}},
                'data_completeness': {'missing_fields': []},
                'decision': {'comparison_eligible': True, 'comparison_group': 'S1:dragon', 'rank_within_niche': 1, 'steps': []},
            },
        }],
    }
    saved = store.save(day, payload, {'stock_generation': 'g1'})
    assert saved['abnormal_ecology'] == ecology
    assert store.get(day, view=False)['abnormal_ecology'] == ecology
    assert store.get(day, view=True)['abnormal_ecology'] == ecology
    assert report_view(saved)['abnormal_ecology'] == ecology
    assert 'abnormal_ecology' not in report_view({'records': [], 'statistics': {}, 'provenance': {}})

    ctx = SimpleNamespace(data_dir=tmp_path, report_date=day)
    summary_res = get_evening_report({'date': day}, ctx)
    assert summary_res['abnormal_ecology'] == ecology
    assert summary_res['selection_policy_version'] == 'mainline-track-v5'
    assert summary_res['branches'][0]['mid_health']['mid_sample_count'] == 3
    assert summary_res['branches'][0]['rotation_degraded'] is False
    rec = summary_res['records'][0]
    assert rec['attack']['minute_coverage']['vwap_hold_ratio'] == pytest.approx(0.85)
    assert rec['values'] == {
        'effective_identity_score': 63.0, 'bypass_stalled': False,
        'beta_pos': 1.4, 'beta_neg': 0.8, 'asymmetric_weakness': False,
    }
    stock_res = explain_evening_stock({'date': day, 'symbol': '600001.SH'}, ctx)
    assert stock_res['abnormal_ecology'] == ecology

    # 验证基线脚本 A+B+W+S(T0) 综合可交易池切分与样本外分段
    samples = [
        {'track': 'A', 'attack_grade': 'A1'},
        {'track': 'B'},
        {'track': 'W'},
        {'track': 'S', 'slow_climb_grade': 'T0'},
        {'track': 'S', 'slow_climb_grade': 'T1'},
        {'track': 'C'},
    ]
    assert [is_tradable_sample(s) for s in samples] == [True, True, True, True, False, False]
    groups = build_current_groups(samples)
    assert len(groups['A+B+W+S(T0)']) == 4
    assert len(groups['S(T0)']) == 1 and len(groups['W']) == 1 and len(groups['A1']) == 1
    segs = evaluation_segments(['2026-08-28', '2026-08-31', '2026-09-01', '2026-09-02'], 'all', oos_start='2026-09-01')
    assert [label for label, _ in segs] == ['全部', '样本内', '样本外']
    assert segs[1][1] == ['2026-08-28', '2026-08-31'] and segs[2][1] == ['2026-09-01', '2026-09-02']


def test_consolidation_watch_archived_and_legacy_reports_readable(tmp_path):
    from app.services.evening_report_store import report_view

    store = EveningReportStore(tmp_path)
    day_new = '2026-12-23'
    watch_payload = {
        'rule_version': 'consolidation-v1',
        'summary': {
            'total_count': 1,
            'watch_count': 1,
            'breakout_count': 0,
            'new_count': 0,
            'overlap_count': 0,
        },
        'items': [{
            'symbol': '300508.SZ',
            'name': '维宏股份',
            'board': 'chinext',
            'anchor_date': '2026-12-16',
            'first_signal_date': '2026-12-21',
            'sessions_since_anchor': 5,
            'is_new': False,
            'state': 'watch',
            'grade': 'strong',
            'held_ma5': True,
            'anchor_return': 0.20,
            'close': 57.01,
            'raw_close': 57.01,
            'change_pct': 0.011892,
            'ma5': 55.96,
            'bull_bear_line': 52.6434,
            'prior_upper_close': 57.10,
            'distance_to_upper_close': -0.001576,
            'range_pct': 0.047706,
            'volume_vs_anchor': 0.6791,
            'breakout_volume_ratio': None,
            'anchor_body_mid': 50.98,
            'primary_branch': None,
            'selected_pool': None,
            'financial_risk': {'status': 'unverified', 'excluded': False, 'reason': None, 'risk_note': '财务待核验'},
            'abnormal_move': None,
            'risks': ['财务待核验'],
        }],
    }
    payload_new = {
        'trade_date': day_new,
        'next_trade_date': '2026-12-24',
        'rule_version': 'evening-v4',
        'selected': [],
        'audit': {},
        'records': [],
        'consolidation_watch': watch_payload,
    }
    saved_new = store.save(day_new, payload_new, {'stock_generation': 'g1'})
    assert saved_new['consolidation_watch'] == watch_payload
    assert store.get(day_new, view=False)['consolidation_watch'] == watch_payload
    viewed_new = store.get(day_new, view=True)
    assert viewed_new['consolidation_watch'] == watch_payload
    assert viewed_new['records'] == []

    # 历史旧定稿缺少 consolidation_watch 字段时读取无误，且不伪造字段
    day_legacy = '2026-12-22'
    payload_legacy = {
        'trade_date': day_legacy,
        'next_trade_date': day_new,
        'rule_version': 'evening-v4',
        'selected': [],
        'audit': {},
        'records': [],
    }
    saved_legacy = store.save(day_legacy, payload_legacy, {'stock_generation': 'g0'})
    assert 'consolidation_watch' not in saved_legacy
    viewed_legacy = store.get(day_legacy, view=True)
    assert viewed_legacy is not None
    assert 'consolidation_watch' not in viewed_legacy
    assert 'consolidation_watch' not in report_view(saved_legacy)


def test_consolidation_watch_abnormal_move_recovers_on_view_without_mutating_archive(tmp_path):
    from app.indicators.abnormal_rules import LOOKBACK
    from app.indicators.abnormal_rules import VERSION as ABNORMAL_VERSION
    from app.services.evening_report_store import report_view

    days = []
    cur = date(2026, 7, 1)
    while len(days) < LOOKBACK + 1:
        if cur.weekday() < 5:
            days.append(cur.isoformat())
        cur += timedelta(days=1)
    day = days[-1]
    atomic_json(tmp_path / 'calendar' / 'trading_days.json', {'days': days})

    # 600508.SH 末两日连涨 +21%（相对平盘基准触发主板 3 日一般异动）；600509.SH 全程平盘无异动
    for i, d_str in enumerate(days):
        dt = date.fromisoformat(d_str)
        c_trig = 10.0 if i < len(days) - 2 else (11.0 if i == len(days) - 2 else 12.1)
        p_stock = tmp_path / 'kline_daily_enriched' / f'date={d_str}'
        p_stock.mkdir(parents=True, exist_ok=True)
        pl.DataFrame({
            'symbol': ['600508.SH', '600509.SH'],
            'date': [dt, dt],
            'close': [c_trig, 10.0],
            'raw_close': [c_trig, 10.0],
            'turnover_rate': [1.0, 1.0],
            'quote_ts': pl.Series([None, None], dtype=pl.Int64),
        }).write_parquet(p_stock / 'part.parquet')

    watch_payload = {
        'rule_version': 'consolidation-v1',
        'summary': {
            'total_count': 2, 'watch_count': 1, 'breakout_count': 1,
            'new_count': 0, 'overlap_count': 0,
        },
        'items': [
            {
                'symbol': '600508.SH', 'name': '补数突破股', 'board': 'main',
                'anchor_date': days[-6], 'first_signal_date': days[-3], 'sessions_since_anchor': 5,
                'is_new': False, 'state': 'breakout', 'grade': None, 'held_ma5': True,
                'anchor_return': 0.08, 'close': 12.1, 'raw_close': 12.1, 'change_pct': 0.10,
                'ma5': 10.6, 'bull_bear_line': 10.3, 'prior_upper_close': 11.0,
                'distance_to_upper_close': 0.10, 'range_pct': 0.04, 'volume_vs_anchor': 0.90,
                'breakout_volume_ratio': 1.50, 'anchor_body_mid': 10.5,
                'primary_branch': None, 'selected_pool': None,
                'financial_risk': {'status': 'unverified', 'excluded': False, 'reason': None, 'risk_note': '财务待核验'},
                'abnormal_move': {
                    'status': 'pending_benchmark', 'rule_version': ABNORMAL_VERSION,
                    'history_complete': False, 'price_gap': 'pending_benchmark', 'windows': {},
                },
                'risks': ['财务待核验', '缺失MA5，形态强度待核验'],
            },
            {
                'symbol': '600509.SH', 'name': '旧版异动股', 'board': 'main',
                'anchor_date': days[-6], 'first_signal_date': days[-3], 'sessions_since_anchor': 5,
                'is_new': False, 'state': 'watch', 'grade': 'strong', 'held_ma5': True,
                'anchor_return': 0.08, 'close': 10.0, 'raw_close': 10.0, 'change_pct': 0.0,
                'ma5': 9.9, 'bull_bear_line': 9.8, 'prior_upper_close': 10.1,
                'distance_to_upper_close': -0.01, 'range_pct': 0.02, 'volume_vs_anchor': 0.65,
                'breakout_volume_ratio': None, 'anchor_body_mid': 9.9,
                'primary_branch': None, 'selected_pool': None,
                'financial_risk': None,
                'abnormal_move': {'status': 'ordinary_triggered', 'rule_version': 'legacy-v0', 'windows': {}},
                'risks': ['一般异动', '高砸盘一日游席位参与（某席位）'],
            },
        ],
    }
    store = EveningReportStore(tmp_path)
    saved = store.save(
        day,
        {'trade_date': day, 'rule_version': 'evening-v4', 'selected': [], 'audit': {}, 'records': [],
         'consolidation_watch': watch_payload},
        {'stock_generation': 'g1'},
    )
    archive_path = store._base(saved).with_suffix('.json.gz')
    archived_bytes = archive_path.read_bytes()

    # report_view 深拷贝 consolidation_watch / items / risks，不污染原始内存对象
    view_copy = report_view(saved)
    view_copy['consolidation_watch']['items'][0]['risks'].append('局部临时标记')
    assert '局部临时标记' not in saved['consolidation_watch']['items'][0]['risks']

    # 1) 基准指数尚未补齐：600508 保持 pending_benchmark 且未触发；600509 淘汰过期 legacy-v0 并清旧异动文案
    before_view = store.get(day, view=True)
    before_by_sym = {it['symbol']: it for it in before_view['consolidation_watch']['items']}
    assert before_by_sym['600508.SH']['abnormal_move']['status'] == 'pending_benchmark'
    assert '一般异动' not in before_by_sym['600508.SH']['risks']
    assert before_by_sym['600509.SH']['abnormal_move']['status'] == 'pending_benchmark'
    assert before_by_sym['600509.SH']['risks'] == ['高砸盘一日游席位参与（某席位）']

    # 2) 补齐基准指数 000002.SH：读取历史视图后 P 池异动恢复且 risks 同步更新
    for d_str in days:
        dt = date.fromisoformat(d_str)
        p_idx = tmp_path / 'kline_index_daily' / f'date={d_str}'
        p_idx.mkdir(parents=True, exist_ok=True)
        pl.DataFrame({
            'symbol': ['000002.SH'], 'date': [dt], 'close': [100.0],
            'quote_ts': pl.Series([None], dtype=pl.Int64),
        }).write_parquet(p_idx / 'part.parquet')

    after_view = store.get(day, view=True)
    after_by_sym = {it['symbol']: it for it in after_view['consolidation_watch']['items']}
    assert after_by_sym['600508.SH']['abnormal_move']['status'] == 'ordinary_triggered'
    assert after_by_sym['600508.SH']['abnormal_move']['history_complete'] is True
    assert after_by_sym['600508.SH']['risks'] == ['财务待核验', '缺失MA5，形态强度待核验', '一般异动']
    assert after_by_sym['600509.SH']['abnormal_move']['status'] == 'normal'
    assert after_by_sym['600509.SH']['abnormal_move']['history_complete'] is True
    assert after_by_sym['600509.SH']['risks'] == ['高砸盘一日游席位参与（某席位）']

    # 3) 永久归档磁盘文件与 view=False 读取原样保持不变
    assert archive_path.read_bytes() == archived_bytes
    raw_stored = store.get(day, view=False)
    raw_by_sym = {it['symbol']: it for it in raw_stored['consolidation_watch']['items']}
    assert raw_by_sym['600508.SH']['abnormal_move']['status'] == 'pending_benchmark'
    assert raw_by_sym['600508.SH']['risks'] == ['财务待核验', '缺失MA5，形态强度待核验']
    assert raw_by_sym['600509.SH']['abnormal_move']['rule_version'] == 'legacy-v0'


def test_consolidation_watch_headroom_invariant_across_ex_dividend_and_unknown_on_missing_day_bar(tmp_path):
    """P3-05 回归：归档后除权导致历史前复权价缩放时，补算 headroom 与除权前完全一致；报告日无有效前复权或原始价时降级 unknown。"""
    from app.indicators.abnormal_rules import LOOKBACK
    from app.indicators.abnormal_rules import VERSION as ABNORMAL_VERSION

    days = []
    cur = date(2026, 7, 1)
    while len(days) < LOOKBACK + 2:
        if cur.weekday() < 5:
            days.append(cur.isoformat())
        cur += timedelta(days=1)
    day = days[-2]
    next_day = days[-1]
    hist_days = days[:-1]

    # 600608.SH：近 10 日由 10.0 缓涨至 16.0（+60%，未触发 3d 异动），100% 严异触发价=20.00，空间=+25%，次日涨停 17.60 不触发严异；
    # 600609.SH：末 2 日由 10.0 涨至 11.0 -> 12.1（当日触发 3d 一般异动，验证 state.ordinary_age==0 时仍正常计算 headroom）；
    # 600610.SH：报告日缺正式行（不可拿前一日 prev_stock 充当报告日收盘）；
    # 600611.SH：报告日归档缺失 raw_close。
    n = len(hist_days)
    series_608 = [10.0] * (n - 8) + [10.8, 11.6, 12.4, 13.2, 14.0, 14.8, 15.4, 16.0]
    series_609 = [10.0] * (n - 2) + [11.0, 12.1]

    def _write_market_data(root, qfq_scale: float):
        atomic_json(root / 'calendar' / 'trading_days.json', {'days': days})
        for i, d_str in enumerate(hist_days):
            dt = date.fromisoformat(d_str)
            syms = ['600608.SH', '600609.SH', '600611.SH']
            closes = [series_608[i] * qfq_scale, series_609[i] * qfq_scale, series_608[i] * qfq_scale]
            raws = [series_608[i], series_609[i], series_608[i]]
            if i < n - 1:
                syms.extend(['600610.SH', '600612.SH'])
                closes.extend([series_608[i] * qfq_scale, series_608[i] * qfq_scale])
                raws.extend([series_608[i], series_608[i]])
            p_raw = root / 'kline_daily' / f'date={d_str}'
            p_raw.mkdir(parents=True, exist_ok=True)
            raw_syms = list(syms)
            raw_o = list(raws)
            raw_h = list(raws)
            raw_l = list(raws)
            raw_c = list(raws)
            raw_v = [1_000_000.0] * len(syms)
            raw_a = [1.0e8] * len(syms)
            if i == n - 1:
                # 600612.SH 报告日停牌：kline_daily 零量停牌行会让 replay 保留前一日 prev_stock 但清空 bases
                raw_syms.append('600612.SH')
                raw_o.append(0.0)
                raw_h.append(0.0)
                raw_l.append(0.0)
                raw_c.append(series_608[i - 1])
                raw_v.append(0.0)
                raw_a.append(0.0)
            pl.DataFrame({
                'symbol': raw_syms, 'date': [dt] * len(raw_syms),
                'open': raw_o, 'high': raw_h, 'low': raw_l, 'close': raw_c,
                'volume': raw_v, 'amount': raw_a,
                'quote_ts': pl.Series([None] * len(raw_syms), dtype=pl.Int64),
            }).write_parquet(p_raw / 'part.parquet')
            p_stock = root / 'kline_daily_enriched' / f'date={d_str}'
            p_stock.mkdir(parents=True, exist_ok=True)
            pl.DataFrame({
                'symbol': syms,
                'date': [dt] * len(syms),
                'close': closes,
                'raw_close': raws,
                'turnover_rate': [1.0] * len(syms),
                'quote_ts': pl.Series([None] * len(syms), dtype=pl.Int64),
            }).write_parquet(p_stock / 'part.parquet')
            p_idx = root / 'kline_index_daily' / f'date={d_str}'
            p_idx.mkdir(parents=True, exist_ok=True)
            pl.DataFrame({
                'symbol': ['000002.SH'], 'date': [dt], 'close': [100.0],
                'quote_ts': pl.Series([None], dtype=pl.Int64),
            }).write_parquet(p_idx / 'part.parquet')

    def _make_item(sym: str, name: str, close_val: float, raw_val: float | None) -> dict:
        return {
            'symbol': sym, 'name': name, 'board': 'main',
            'anchor_date': hist_days[-6], 'first_signal_date': hist_days[-3], 'sessions_since_anchor': 5,
            'is_new': False, 'state': 'watch', 'grade': 'strong', 'held_ma5': True,
            'anchor_return': 0.08, 'close': close_val, 'raw_close': raw_val, 'change_pct': 0.03,
            'ma5': close_val * 0.96, 'bull_bear_line': close_val * 0.94, 'prior_upper_close': close_val,
            'distance_to_upper_close': 0.0, 'range_pct': 0.04, 'volume_vs_anchor': 0.70,
            'breakout_volume_ratio': None, 'anchor_body_mid': close_val * 0.95,
            'primary_branch': None, 'selected_pool': None,
            'financial_risk': {'status': 'passed', 'excluded': False, 'reason': None, 'risk_note': None},
            'abnormal_move': {
                'status': 'pending_benchmark', 'rule_version': ABNORMAL_VERSION,
                'history_complete': False, 'price_gap': 'pending_benchmark', 'windows': {},
            },
            'risks': [],
        }

    payload = {
        'trade_date': day, 'next_trade_date': next_day, 'rule_version': 'evening-v4',
        'selected': [], 'audit': {}, 'records': [],
        'consolidation_watch': {
            'rule_version': 'consolidation-v1',
            'summary': {
                'total_count': 5, 'watch_count': 5, 'breakout_count': 0,
                'new_count': 0, 'overlap_count': 0,
            },
            'items': [
                _make_item('600608.SH', '除权对照股', 16.0, 16.0),
                _make_item('600609.SH', '当日一般异动除权股', 12.1, 12.1),
                _make_item('600610.SH', '报告日缺行股', 16.0, 16.0),
                _make_item('600611.SH', '缺原始价股', 16.0, None),
                _make_item('600612.SH', '报告日停牌股', 15.4, 15.4),
            ],
        },
    }

    pre_dir = tmp_path / 'pre_ex'
    post_dir = tmp_path / 'post_ex'
    _write_market_data(pre_dir, qfq_scale=1.0)
    _write_market_data(post_dir, qfq_scale=0.5)  # 10 送 10 除权，历史前复权价减半而归档旧 close=16.0 不变

    store_pre = EveningReportStore(pre_dir)
    store_post = EveningReportStore(post_dir)
    store_pre.save(day, copy.deepcopy(payload), {'stock_generation': 'g1'})
    store_post.save(day, copy.deepcopy(payload), {'stock_generation': 'g1'})

    pre_items = {it['symbol']: it for it in store_pre.get(day, view=True)['consolidation_watch']['items']}
    post_items = {it['symbol']: it for it in store_post.get(day, view=True)['consolidation_watch']['items']}

    # 1) 600608.SH：除权前后 severe_headroom_pct / severe_trigger_price / d1_limit_triggers_severe / risks 完全一致
    for sym in ('600608.SH', '600609.SH'):
        hr_pre = pre_items[sym]['abnormal_move']['next_day_headroom']
        hr_post = post_items[sym]['abnormal_move']['next_day_headroom']
        assert hr_pre['status'] == 'known' and hr_post['status'] == 'known'
        assert hr_post['severe_headroom_pct'] == pytest.approx(hr_pre['severe_headroom_pct'], abs=1e-9)
        assert hr_post['severe_trigger_price'] == pytest.approx(hr_pre['severe_trigger_price'], abs=1e-6)
        assert hr_post['d1_limit_triggers_severe'] is hr_pre['d1_limit_triggers_severe'] is False
        assert post_items[sym]['risks'] == pre_items[sym]['risks']
        assert '次日涨停触及严重异动' not in post_items[sym]['risks']
        assert '严重异动空间受限' not in post_items[sym]['risks']

    assert post_items['600608.SH']['abnormal_move']['next_day_headroom']['severe_headroom_pct'] == pytest.approx(0.25, abs=1e-9)
    assert post_items['600608.SH']['abnormal_move']['next_day_headroom']['severe_trigger_price'] == pytest.approx(20.0, abs=0.01)
    assert post_items['600609.SH']['abnormal_move']['status'] == 'ordinary_triggered'
    assert post_items['600609.SH']['risks'] == ['一般异动']

    # 2) 600610.SH（报告日缺行）、600611.SH（缺原始价）与 600612.SH（报告日停牌）：必须降级为 unknown
    for sym in ('600610.SH', '600611.SH', '600612.SH'):
        hr = post_items[sym]['abnormal_move']['next_day_headroom']
        assert hr['status'] == 'unknown'
        assert hr['d1_limit_triggers_severe'] is None
        assert hr['severe_headroom_pct'] is None
        assert '次日涨停触及严重异动' not in post_items[sym]['risks']
        assert '严重异动空间受限' not in post_items[sym]['risks']


def test_same_day_v4_pointer_switches_atomically_to_v5_and_historical_v4_stays_readonly_unpublished(tmp_path, monkeypatch):
    from app.api.evening_report import report as read_report
    from app.services import evening_report_store as store_mod

    store = EveningReportStore(tmp_path)
    today_str = '2026-12-30'
    hist_str = '2026-12-29'
    monkeypatch.setattr(store_mod, 'cn_today', lambda: date.fromisoformat(today_str))
    monkeypatch.setattr(jobs, 'cn_now', lambda: datetime(2026, 12, 30, 17, 0, tzinfo=CN_TZ))

    def _write_legacy_v4(day_s: str, ver: str):
        header = {
            'version': ver, 'kind': 'original', 'generated_at': f'{day_s}T16:30:00+08:00',
            'rule_version': 'evening-v4', 'scope_version': 's1',
            'selection_policy_version': 'mainline-track-v4', 'storage_version': SCHEMA_VERSION,
        }
        archive_p = store.root / 'archive' / f'{ver}.json.gz'
        atomic_json(archive_p, {'trade_date': day_s, **header, 'selected': [], 'records': [], 'audit': {}})
        atomic_json(store._path(day_s), {'versions': [header]})
        return archive_p

    v4_today_archive = _write_legacy_v4(today_str, 'a' * 32)
    v4_hist_archive = _write_legacy_v4(hist_str, 'b' * 32)
    v4_today_bytes = v4_today_archive.read_bytes()

    # 1) Historical v4 returns unpublished via API and store.get() -> None, and save() refuses overwrite=False
    assert store.get(hist_str) is None
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)))))
    hist_resp = read_report(req, date.fromisoformat(hist_str), version=None)
    assert hist_resp['status'] == 'unpublished'
    with pytest.raises(ValueError, match='已发布'):
        store.save(hist_str, {'trade_date': hist_str, 'rule_version': 'evening-v5', 'audit': {}, 'records': []}, {})
    assert v4_hist_archive.exists()

    # 2) Same-day v4 pointer: save(overwrite=False) atomically switches pointer to v5 without deleting old .json.gz
    v5_saved = store.save(
        today_str,
        {'trade_date': today_str, 'rule_version': 'evening-v5', 'selected': [], 'audit': {}, 'records': []},
        {'stock_generation': 'g5'},
        overwrite=False,
    )
    assert v5_saved['selection_policy_version'] == 'mainline-track-v5'
    assert store.get(today_str)['version'] == v5_saved['version']
    # Old v4 archive file preserved untouched on disk, and retained in pointer history
    assert v4_today_archive.exists() and v4_today_archive.read_bytes() == v4_today_bytes
    pointer = json.loads(store._path(today_str).read_text(encoding='utf-8'))
    assert [e['selection_policy_version'] for e in pointer['versions']] == ['mainline-track-v5', 'mainline-track-v4']
