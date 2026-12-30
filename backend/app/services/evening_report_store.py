"""单日就绪记录与按交易日原子发布的晚报。"""
from __future__ import annotations

import gzip
import json
import logging
import os
import re
import threading
import uuid
import zlib
from datetime import date, timedelta
from pathlib import Path

from app.indicators.abnormal_rules import VERSION as ABNORMAL_RULE_VERSION
from app.market_time import cn_now, cn_today
from app.services.evening_report_archive import (
    ATTEMPT_RETENTION_DAYS,
    AUDIT_RETENTION_DAYS,
    DIAGNOSTIC_RETENTION_DAYS,
    INPUT_RETENTION_DAYS,
    SCHEMA_VERSION,
    split_report,
)
from app.services.evening_report_rules import SELECTION_POLICY_VERSION

logger = logging.getLogger(__name__)
_LOCK = threading.RLock()


def atomic_json(path: Path, value: dict, *, before_commit=None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.tmp')
    try:
        with temporary.open('xb') as stream:
            payload = json.dumps(value, ensure_ascii=False, allow_nan=False, default=str,
                                 separators=(',', ':')).encode('utf-8')
            if path.suffix == '.gz':
                with gzip.GzipFile(fileobj=stream, mode='wb', mtime=0) as compressed:
                    compressed.write(payload)
            else:
                stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if before_commit:
            before_commit()
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def read_json(path: Path) -> dict | None:
    opener = gzip.open if path.suffix == '.gz' else open
    try:
        with opener(path, 'rt', encoding='utf-8') as stream:
            value = json.load(stream)
        if not isinstance(value, dict):
            raise ValueError('预期 JSON 对象')
        return value
    except FileNotFoundError:
        return None
    except (OSError, EOFError, ValueError, zlib.error):
        logger.warning('晚报文件无法读取 %s', path, exc_info=True)
        return None


def is_live_original(report: dict) -> bool:
    # 盘后已提交的 D 日任务可在午夜后定稿。
    return report.get('kind') == 'original' and report.get('mode', 'live') == 'live'


def discard_stale_abnormal_move(observation: dict) -> None:
    """只在读取副本上淘汰过期的异动快照。"""
    move = observation.get('abnormal_move')
    if move is not None and move.get('rule_version') != ABNORMAL_RULE_VERSION:
        observation.pop('abnormal_move')


def report_view(report: dict) -> dict:
    """A response projection of permanent snapshots, excluding audit and state."""
    fields = ('date', 'trade_date', 'next_trade_date', 'cutoff', 'generated_at', 'version',
              'kind', 'mode', 'status', 'rule_version',
              'scope_version', 'selection_policy_version', 'disclaimer', 'summary', 'market', 'records', 'selected', 'limitations',
              'events', 'late_generation', 'recovery_note', 'storage_version', 'retention', 'as_of',
              'wave_rule', 'wave_starts', 'dip_rule_version', 'regime_route', 'mindset_decision', 'market_eye_ref',
              'abnormal_ecology', 'branches', 'attack_rule_version', 'variable_definitions', 'industry_status',
              'consolidation_watch')
    result = {key: report[key] for key in fields if key in report}
    watch = result.get('consolidation_watch')
    if isinstance(watch, dict):
        copied_watch = dict(watch)
        if isinstance(watch.get('summary'), dict):
            copied_watch['summary'] = dict(watch['summary'])
        if isinstance(watch.get('items'), list):
            copied_items = []
            for item in watch['items']:
                if isinstance(item, dict):
                    copied_item = dict(item)
                    if isinstance(item.get('risks'), list):
                        copied_item['risks'] = list(item['risks'])
                    copied_items.append(copied_item)
                else:
                    copied_items.append(item)
            copied_watch['items'] = copied_items
        result['consolidation_watch'] = copied_watch
    result['records'] = [row for row in report.get('records', []) if row.get('selected')]
    result['statistics'] = dict(report.get('statistics', {}))
    provenance = report.get('provenance', {})
    classifications = []
    for item in provenance.get('classifications', []):
        classifications.append({key: value for key, value in item.items() if key not in ('symbols', 'memberships')}
                               | {'symbol_count': item.get('symbol_count', len(item.get('symbols', []))),
                                  'membership_count': item.get('membership_count', len(item.get('memberships', [])))})
    changes = []
    for item in provenance.get('membership_changes', []):
        private = ('added', 'removed', 'first_observed', 'first_observed_symbols')
        changes.append({key: value for key, value in item.items() if key not in private}
                       | {key + '_count': item.get(key + '_count', len(item.get(key, []))) for key in ('added', 'removed')}
                       | {'first_observed_count': item.get('first_observed_count', len(item.get('first_observed_symbols', [])))})
    result['provenance'] = {'classifications': classifications, 'membership_changes': changes,
                            'recovery': provenance.get('recovery'),
                            'sector_filter': provenance.get('sector_filter', {}),
                            'suspension_evidence_count': provenance.get('suspension_evidence_count', len(provenance.get('suspensions', [])))}
    return result


class EveningReportStore:
    def __init__(self, data_dir: Path):
        self.root = Path(data_dir).resolve() / 'evening_report'

    def _path(self, day: str) -> Path:
        return self.root / 'reports' / f'{date.fromisoformat(day)}.json'

    def original_metadata(self, day: str, version: str | None = None) -> dict | None:
        pointer = read_json(self._path(day))
        if pointer is None:
            return None
        entries = pointer.get('versions')
        entry = entries[0] if isinstance(entries, list) and entries else None
        ref = entry.get('version') if isinstance(entry, dict) else None
        if not isinstance(ref, str) or not re.fullmatch('[a-f0-9]{32}', ref):
            logger.warning('晚报 %s 的归档标识不可读', day)
            return None
        if entry.get('selection_policy_version') != SELECTION_POLICY_VERSION:
            logger.debug('跳过其他选股规则的定稿 %s', day)
            return None
        return entry if version is None or version == ref else None

    def _base(self, entry: dict) -> Path:
        return self.root / 'archive' / entry['version']

    def audit(self, day: str, version: str) -> dict | None:
        entry = self.original_metadata(day, version)
        return read_json(self._base(entry).with_suffix('.audit.json.gz')) if entry else None

    def audit_rows(self, day: str, version: str) -> list[dict] | None:
        entry = self.original_metadata(day, version)
        if not entry:
            return None
        audit = read_json(self._base(entry).with_suffix('.audit.json.gz'))
        return audit['records'] if audit else []

    def candidate_boundary(self, day: str, version: str) -> dict | None:
        entry = self.original_metadata(day, version)
        return read_json(self._base(entry).with_suffix('.candidates.json.gz')) if entry else None

    def get(self, day: str, version: str | None = None, *, view: bool = False) -> dict | None:
        entry = self.original_metadata(day, version)
        if not entry:
            return None
        refresh_moves = view
        base = self._base(entry)
        report = read_json(base.with_suffix('.json.gz'))
        if report is None:
            logger.warning('已发布的晚报归档缺失或不可读 %s %s', day, entry['version'])
            return None
        try:
            if not isinstance(report.get('records'), list):
                raise TypeError('invalid records')
            result = report_view(report) if view else report
        except (TypeError, KeyError, AttributeError):
            logger.warning('晚报归档内容无法读取 %s %s', day, entry['version'], exc_info=True)
            return None
        if refresh_moves:
            from app.services.abnormal_moves import refresh_report_moves
            watch = result.get('consolidation_watch')
            consolidation_items = (
                watch['items']
                if isinstance(watch, dict) and isinstance(watch.get('items'), list) and watch['items']
                else None
            )
            refresh_report_moves(
                self.root.parent, day, result["records"],
                consolidation_items=consolidation_items,
            )
        return result

    def has_original(self, day: str) -> bool:
        return self.original_metadata(day) is not None

    def has_existing_pointer(self, day: str) -> bool:
        return self._path(day).exists()

    def dates(self) -> list[dict]:
        result = []
        for path in sorted((self.root / 'reports').glob('*.json'), reverse=True):
            entry = self.original_metadata(path.stem)
            if entry:
                result.append({'date': path.stem, 'status': 'published', 'versions': [entry]})
        return result

    def latest_published_date(self, before_or_on: str | None = None) -> str | None:
        for path in sorted((self.root / 'reports').glob('*.json'), reverse=True):
            if before_or_on and path.stem > before_or_on:
                continue
            if self.original_metadata(path.stem):
                return path.stem
        return None

    def save(self, day: str, payload: dict, input_reference: dict, *, before_publish=None,
             overwrite: bool = False) -> dict:
        with _LOCK:
            previous_entries: list[dict] = []
            if self._path(day).exists():
                prior = read_json(self._path(day))
                prior_entries = (
                    [item for item in prior['versions'] if isinstance(item, dict)]
                    if isinstance(prior, dict) and isinstance(prior.get('versions'), list)
                    else []
                )
                prior_head = prior_entries[0] if prior_entries else None
                if not overwrite:
                    report = self.get(day)
                    if report is not None:
                        return report
                    is_same_day_legacy_policy = (
                        date.fromisoformat(day) == cn_today()
                        and isinstance(prior_head, dict)
                        and isinstance(prior_head.get('selection_policy_version'), str)
                        and prior_head.get('selection_policy_version') != SELECTION_POLICY_VERSION
                    )
                    if not is_same_day_legacy_policy:
                        raise ValueError('该日已发布，定稿口径不符或归档无法读取，保留原件')
                previous_entries = prior_entries
            if payload.get('selection_policy_version', SELECTION_POLICY_VERSION) != SELECTION_POLICY_VERSION:
                raise ValueError('只能发布现行选股规则的晚报')
            report = {**payload, 'selection_policy_version': SELECTION_POLICY_VERSION, 'date': day, 'mode': 'live', 'status': 'published',
                      'storage_version': SCHEMA_VERSION, 'version': uuid.uuid4().hex, 'kind': 'original',
                      'generated_at': cn_now().isoformat(), 'input_reference': input_reference}
            permanent, audit, boundary = split_report(report)
            path = self._base(report)
            entry = {key: report.get(key) for key in ('version', 'kind', 'generated_at', 'rule_version',
                                                       'scope_version', 'selection_policy_version', 'storage_version')}
            files = [(path.with_suffix('.json.gz'), permanent), (path.with_suffix('.audit.json.gz'), audit),
                     (path.with_suffix('.candidates.json.gz'), boundary)]
            try:
                for destination, value in files:
                    atomic_json(destination, value)
                atomic_json(self._path(day), {'versions': [entry, *previous_entries]}, before_commit=before_publish)
            except BaseException:
                for destination, _ in files:
                    destination.unlink(missing_ok=True)
                raise
            return permanent

    def readiness(self, day: str) -> dict | None:
        return read_json(self.root / 'ready' / f'{date.fromisoformat(day)}.json')

    def save_readiness(self, day: str, evidence: dict, *, before_commit=None) -> None:
        path = self.root / 'ready' / f'{date.fromisoformat(day)}.json'
        atomic_json(path, {**evidence, 'date': day}, before_commit=before_commit)

    def save_diagnostic(self, report: dict, *, reason: str) -> None:
        """Only explicit per-run diagnostics retain full intermediate results."""
        now = cn_now()
        atomic_json(self.root / 'diagnostics' / f'{now.date()}-{uuid.uuid4().hex}.json.gz', {
            'created_at': now.isoformat(), 'expires_at': (now + timedelta(days=DIAGNOSTIC_RETENTION_DAYS)).isoformat(),
            'trigger': reason, 'report': report})

    def prune(self, today: date, cancel_check=None) -> dict:
        check = cancel_check or (lambda: None)
        if self.root.resolve() != self.root:
            raise ValueError('晚报维护目录不能是符号链接')
        targets = []
        audit_cutoff = (today - timedelta(days=AUDIT_RETENTION_DAYS)).isoformat()
        for item in self.dates():
            if item['date'] < audit_cutoff:
                base = self._base(item['versions'][0])
                targets.extend(base.with_suffix(suffix) for suffix in ('.audit.json.gz', '.candidates.json.gz'))
        for folder, pattern, ttl in (('ready', '*.json', INPUT_RETENTION_DAYS),
                                     ('attempts', '*.json', ATTEMPT_RETENTION_DAYS),
                                     ('diagnostics', '*.json.gz', DIAGNOSTIC_RETENTION_DAYS)):
            cutoff = (today - timedelta(days=ttl)).isoformat()
            targets.extend(path for path in (self.root / folder).glob(pattern) if path.name[:10] < cutoff)
        count = size = 0
        for path in targets:
            check()
            if not path.exists():
                continue
            if path.is_symlink() or not path.resolve().is_relative_to(self.root):
                raise ValueError('晚报维护目标超出模块目录')
            size += path.stat().st_size
            path.unlink()
            count += 1
        return {'removed_files': count, 'removed_bytes': size}
