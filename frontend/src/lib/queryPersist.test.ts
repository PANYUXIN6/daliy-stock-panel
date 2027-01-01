import { describe, expect, it } from 'vitest'
import { QK } from './queryKeys'
import { shouldPersistQuery } from './queryPersist'

function publishedEveningReport(overrides: Record<string, unknown> = {}) {
  return {
    date: '2026-11-02',
    trade_date: '2026-11-02',
    status: 'published',
    mode: 'live',
    kind: 'original',
    version: 'v1',
    records: [],
    selected: [],
    ...overrides,
  }
}

describe('shouldPersistQuery', () => {
  it('persists whitelisted root queries only on success', () => {
    expect(shouldPersistQuery({ queryKey: QK.settings, state: { status: 'success' } })).toBe(true)
    expect(shouldPersistQuery({ queryKey: QK.settings, state: { status: 'pending' } })).toBe(false)
    expect(shouldPersistQuery({ queryKey: QK.overviewMarket(), state: { status: 'success' } })).toBe(false)
  })

  it('persists immutable published live evening reports keyed by concrete ISO date', () => {
    expect(shouldPersistQuery({
      queryKey: QK.eveningReport('2026-11-02'),
      state: { status: 'success', data: publishedEveningReport() },
    })).toBe(true)

    expect(shouldPersistQuery({
      queryKey: QK.eveningReport('2026-11-02', 'v1'),
      state: { status: 'success', data: publishedEveningReport({ version: 'v1' }) },
    })).toBe(true)
  })

  it('rejects mutable, unpublished, status-only, default-date, or mismatched evening report queries', () => {
    // 默认无日期查询会随新交易日变动，禁止持久化
    expect(shouldPersistQuery({
      queryKey: QK.eveningReport(''),
      state: { status: 'success', data: publishedEveningReport() },
    })).toBe(false)

    // 状态查询禁止持久化
    expect(shouldPersistQuery({
      queryKey: QK.eveningReportStatus('2026-11-02'),
      state: { status: 'success', data: { date: '2026-11-02', status: 'published' } },
    })).toBe(false)
    expect(shouldPersistQuery({
      queryKey: QK.eveningReportStatus(),
      state: { status: 'success', data: { date: '2026-11-02', status: 'published' } },
    })).toBe(false)

    // 未定稿 / 等待 / 生成中 / 失败 / 归档缺失等可变状态禁止持久化
    for (const status of ['waiting', 'ready', 'generating', 'failed', 'cancelled', 'unpublished', 'missing', 'draft']) {
      expect(shouldPersistQuery({
        queryKey: QK.eveningReport('2026-11-02'),
        state: { status: 'success', data: { date: '2026-11-02', status } },
      })).toBe(false)
    }

    // 非 live 模式、非 original 类型、缺少 records 或日期不匹配均禁止持久化
    expect(shouldPersistQuery({
      queryKey: QK.eveningReport('2026-11-02', '', 'revision'),
      state: { status: 'success', data: publishedEveningReport({ mode: 'revision' }) },
    })).toBe(false)
    expect(shouldPersistQuery({
      queryKey: QK.eveningReport('2026-11-02'),
      state: { status: 'success', data: publishedEveningReport({ kind: 'draft' }) },
    })).toBe(false)
    expect(shouldPersistQuery({
      queryKey: QK.eveningReport('2026-11-02'),
      state: { status: 'success', data: { date: '2026-11-02', status: 'published', mode: 'live', kind: 'original' } },
    })).toBe(false)
    expect(shouldPersistQuery({
      queryKey: QK.eveningReport('2026-11-02'),
      state: { status: 'success', data: publishedEveningReport({ date: '2026-11-01' }) },
    })).toBe(false)
  })
})
