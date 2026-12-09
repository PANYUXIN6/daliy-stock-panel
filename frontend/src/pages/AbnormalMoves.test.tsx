// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { expect, it, vi } from 'vitest'
import { QK } from '@/lib/queryKeys'
import { storage } from '@/lib/storage'
import type { AbnormalOverview, AbnormalRow } from '@/lib/api'
import { AbnormalMoves } from './AbnormalMoves'

vi.mock('@/lib/useSharedQueries', () => ({ useQuoteStatus: () => ({ data: { is_trading_hours: false } }) }))

it('偏移异动区分盘中和收盘触线并显示同向、换手和重点监控期', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  const host = document.createElement('div')
  const root = createRoot(host)
  const row: AbnormalRow = {
    symbol: '600000.SH', board: '主板', name: '样例股份', st: false, close: 10, rt_pct: .05,
    rule_version: 'abnormal-rule-v1', benchmark: '000002.SH', as_of: '2026-10-28',
    status: 'intraday_triggered', is_intraday_estimate: true, max_closeness: 1.1,
    windows: {
      turnover_3d: { ratio: 33, total: 22, threshold: 30, value: 33, closeness: 1.1, span: 2 },
      same_dir_10d: { up: 3, down: 0, value: 3, threshold: 4, closeness: .75 },
      '10d': { value: 0.86, threshold: 1.0, closeness: 0.86, span: 10 },
      '30d': { value: 1.24, threshold: 2.0, closeness: 0.62, span: 30 },
    },
    headroom: {
      mode: 'today',
      severe_cap_pct: 0.075,
      severe_trigger_price: 10.75,
      ordinary_cap_pct: 0.09,
      ordinary_trigger_price: 10.9,
      remaining_severe_from_last_pct: 0.023,
      remaining_ordinary_from_last_pct: 0.038,
      binding_window: '10d',
      limit_triggers_severe: true,
      limit_triggers_ordinary: true,
      same_dir_up: 3,
      same_dir_threshold: 4,
    },
    turnover_status: 'available', recent_events: [],
    key_monitoring: { active: true, triggered_on: '2026-10-26', monitoring_start: '2026-10-27', day_count: 2, total_days: 10 },
  }
  const overview: AbnormalOverview = { rows: [row], rules: [], counts: { intraday_triggered: 1 },
    cache_date: row.as_of, asof: 1, includes_today: false, is_intraday_estimate: true, rule_version: row.rule_version }
  const key = QK.abnormalOverview(.5, 300)
  client.setQueryData(key, overview)
  client.setQueryData(QK.abnormalIntraday(500), { rows: [], counts: {} })
  storage.abnormalEnabled.set(true)
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><MemoryRouter><AbnormalMoves /></MemoryRouter></QueryClientProvider>))
    const button = [...host.querySelectorAll('button')].find(el => el.textContent === '偏移异动')
    await act(async () => button!.click())
    const table = host.querySelector('table')!
    expect(table.textContent).toContain('主板换手')
    expect(table.textContent).toContain('10日同向次数')
    expect(table.textContent).toContain('安全涨幅')
    expect(table.textContent).toContain('+7.50%')
    expect(table.textContent).toContain('10日100%')
    expect(table.textContent).toContain('33.0倍 · 累计22.0%')
    expect(table.textContent).toContain('涨3 / 跌0（门槛4次）')
    expect(table.textContent).toContain('重点监控期（第2/10日）')
    expect(table.querySelector('.border-dashed')?.textContent).toBe('盘中预估触线')
    expect(host.textContent).not.toMatch(/科创板|北交所|过滤ST/)
    await act(async () => {
      client.setQueryData(key, { ...overview, is_intraday_estimate: false, includes_today: true,
        counts: { triggered: 1 }, rows: [{ ...row, status: 'ordinary_triggered', is_intraday_estimate: false }] })
      await new Promise(resolve => setTimeout(resolve, 15))
    })
    expect(table.textContent).toContain('一般异动已触发')
    expect(table.querySelector('.border-dashed')).toBeNull()
  } finally {
    await act(async () => root.unmount())
    client.clear()
    storage.abnormalEnabled.remove()
    storage.abnormalLastResult.remove()
  }
})

it('偏移监控关闭时忽略改版前保存在浏览器的结果', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } })
  client.setQueryData(QK.abnormalIntraday(500), { rows: [], counts: {} })
  const host = document.createElement('div')
  const root = createRoot(host)
  storage.abnormalEnabled.set(false)
  storage.abnormalLastResult.set({ rows: [{ symbol: '600000.SH', status: 'triggered' }] })
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><MemoryRouter><AbnormalMoves /></MemoryRouter></QueryClientProvider>))
    await act(async () => [...host.querySelectorAll('button')].find(el => el.textContent === '偏移异动')!.click())
    expect(host.textContent).toContain('监控未开启')
    expect(host.textContent).not.toContain('600000.SH')
  } finally {
    await act(async () => root.unmount())
    client.clear()
    storage.abnormalEnabled.remove()
    storage.abnormalLastResult.remove()
  }
})

it('换手主导暴跌、30日微正近10日暴跌、基准待数据与负向筛选均隐藏正向安全涨幅，正向股正常显示', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  const host = document.createElement('div')
  const root = createRoot(host)
  const sampleHeadroom = (cap: number) => ({
    mode: 'today' as const,
    severe_cap_pct: cap,
    severe_trigger_price: 10 * (1 + cap),
    ordinary_cap_pct: 0.09,
    ordinary_trigger_price: 10.9,
    remaining_severe_from_last_pct: 0.02,
    remaining_ordinary_from_last_pct: 0.03,
    binding_window: '10d' as const,
    limit_triggers_severe: cap < 0.1,
    limit_triggers_ordinary: true,
    same_dir_up: 0,
    same_dir_threshold: 4,
  })
  const rows: AbnormalRow[] = [
    {
      symbol: '600001.SH', board: '主板', name: '正向龙头', st: false, close: 10, rt_pct: 0.05,
      rule_version: 'abnormal-rule-v1', benchmark: '000002.SH', as_of: '2026-10-28',
      status: 'edge', is_intraday_estimate: true, max_closeness: 0.86,
      windows: {
        turnover_3d: { ratio: 33, total: 22, threshold: 30, value: 33, closeness: 1.1, span: 2 },
        same_dir_10d: { up: 3, down: 0, value: 3, threshold: 4, closeness: 0.75 },
        '10d': { value: 0.86, threshold: 1.0, closeness: 0.86, span: 10 },
      },
      headroom: sampleHeadroom(0.075),
      turnover_status: 'available', recent_events: [], key_monitoring: null,
    },
    {
      symbol: '600002.SH', board: '主板', name: '放量暴跌', st: false, close: 8, rt_pct: -0.09,
      rule_version: 'abnormal-rule-v1', benchmark: '000002.SH', as_of: '2026-10-28',
      status: 'ordinary_triggered', is_intraday_estimate: true, max_closeness: 1.2,
      windows: {
        turnover_3d: { ratio: 36, total: 24, threshold: 30, value: 36, closeness: 1.2, span: 2 },
        '3d': { value: -0.18, threshold: 0.2, closeness: 0.9, span: 3 },
        '10d': { value: -0.35, threshold: 0.5, closeness: 0.7, span: 10 },
      },
      headroom: sampleHeadroom(1.35),
      turnover_status: 'available', recent_events: [], key_monitoring: null,
    },
    {
      symbol: '600003.SH', board: '主板', name: '微正暴跌', st: false, close: 9, rt_pct: -0.08,
      rule_version: 'abnormal-rule-v1', benchmark: '000002.SH', as_of: '2026-10-28',
      status: 'edge', is_intraday_estimate: true, max_closeness: 0.85,
      windows: {
        '3d': { value: -0.17, threshold: 0.2, closeness: 0.85, span: 3 },
        '10d': { value: -0.4, threshold: 0.5, closeness: 0.8, span: 10 },
        '30d': { value: 0.02, threshold: 2.0, closeness: 0.01, span: 30 },
      },
      headroom: sampleHeadroom(1.42),
      turnover_status: 'available', recent_events: [], key_monitoring: null,
    },
    {
      symbol: '600004.SH', board: '主板', name: '基准待数', st: false, close: 10, rt_pct: 0.05,
      rule_version: 'abnormal-rule-v1', benchmark: '000002.SH', as_of: '2026-10-28',
      status: 'pending_benchmark', price_gap: 'pending_benchmark', is_intraday_estimate: true, max_closeness: 0.8,
      windows: {
        '10d': { value: 0.8, threshold: 1.0, closeness: 0.8, span: 10 },
      },
      headroom: sampleHeadroom(0.111),
      turnover_status: 'available', recent_events: [], key_monitoring: null,
    },
  ]
  const overview: AbnormalOverview = {
    rows, rules: [], counts: { edge: 2, pending_benchmark: 1, ordinary_triggered: 1 },
    cache_date: '2026-10-28', asof: 1, includes_today: false, is_intraday_estimate: true, rule_version: 'abnormal-rule-v1',
  }
  client.setQueryData(QK.abnormalOverview(0.5, 300), overview)
  client.setQueryData(QK.abnormalIntraday(500), { rows: [], counts: {} })
  storage.abnormalEnabled.set(true)
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><MemoryRouter><AbnormalMoves /></MemoryRouter></QueryClientProvider>))
    await act(async () => [...host.querySelectorAll('button')].find(el => el.textContent === '偏移异动')!.click())
    const bodyRows = [...host.querySelectorAll('tbody tr')]
    const rowMap = Object.fromEntries(bodyRows.map(tr => {
      const text = tr.textContent ?? ''
      const sym = text.match(/\d{6}\.(?:SH|SZ)/)?.[0] ?? ''
      return [sym, tr.querySelectorAll('td')[9]?.textContent?.trim() ?? '']
    }))
    expect(rowMap['600001.SH']).toContain('+7.50%')
    expect(rowMap['600001.SH']).toContain('10日100%')
    expect(rowMap['600002.SH']).toBe('—')
    expect(rowMap['600003.SH']).toBe('—')
    expect(rowMap['600004.SH']).toBe('—')

    // 切换至「负向」筛选时安全涨幅列统一显示 —
    await act(async () => [...host.querySelectorAll('button')].find(el => el.textContent === '负向')!.click())
    const downCells = [...host.querySelectorAll('tbody tr')].map(tr => tr.querySelectorAll('td')[9]?.textContent?.trim())
    expect(downCells.length).toBeGreaterThan(0)
    expect(downCells.every(c => c === '—')).toBe(true)
  } finally {
    await act(async () => root.unmount())
    client.clear()
    storage.abnormalEnabled.remove()
    storage.abnormalLastResult.remove()
  }
})
