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
