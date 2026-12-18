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
    assert saved['selection_policy_version'] == 'mainline-track-v4'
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
    assert summary_res['selection_policy_version'] == 'mainline-track-v4'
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
