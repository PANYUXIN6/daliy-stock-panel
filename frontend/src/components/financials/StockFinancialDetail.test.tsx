// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { expect, it, vi } from 'vitest'
import { StockFinancialDetail } from './StockFinancialDetail'

const state = vi.hoisted(() => ({
  row: {} as Record<string, unknown>,
  enabledCalls: { metrics: [] as boolean[], income: [] as boolean[], balance: [] as boolean[], cashFlow: [] as boolean[], shares: [] as boolean[] },
}))
vi.mock('@/lib/useFinancials', () => {
  const make = (key: keyof typeof state.enabledCalls) => (_symbol?: string, enabled = true) => {
    state.enabledCalls[key].push(enabled)
    return { data: { data: [state.row] }, isLoading: false }
  }
  return {
    useFinancialMetrics: make('metrics'),
    useFinancialIncome: make('income'),
    useFinancialBalanceSheet: make('balance'),
    useFinancialCashFlow: make('cashFlow'),
    useFinancialShares: make('shares'),
    useFinancialCollectionOptions: () => ({ data: { tables: [] } }),
    useFinancialFetch: () => ({ isPending: false, mutate: vi.fn() }),
  }
})
vi.mock('@/lib/aiReportStore', () => ({ startAnalysis: vi.fn(), findLatestHistoryReport: vi.fn(), openHistoryReport: vi.fn() }))
vi.mock('@/lib/useAiCredits', () => ({ useAiFeature: () => ({ available: false, priceLabel: '5 点', reason: '额度未加载' }) }))

it('区别更新日期与无日期指标的采集日期，估值反推 BPS 标记为估算', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  state.row = { period_end: '2025-06-30', announce_date: '2026-08-15', date_basis: 'observed',
    observed_at: '2026-10-12T16:30:00+00:00', bps: 5., bps_basis: 'valuation_snapshot' }
  const host = document.createElement('div')
  const root = createRoot(host)
  try {
    await act(async () => root.render(<StockFinancialDetail symbol="600519.SH" name="贵州茅台" />))
    expect(host.textContent).toContain('采集 2026-10-13')
    expect(host.textContent).not.toContain('披露')
    expect(host.textContent).toContain('每股净资产 BPS（估算）')
    state.row = { period_end: '2025-06-30', announce_date: '2026-08-15', date_basis: 'source_update',
      source_update_date: '2026-08-15', revenue: 100. }
    const income = [...host.querySelectorAll('button')].find(node => node.textContent === '利润表')!
    await act(async () => income.click())
    expect(host.textContent).toContain('更新 2026-08-15')
    expect(host.textContent).not.toContain('披露')
  } finally {
    await act(async () => root.unmount())
  }
})

it('按当前激活 Tab 懒加载财务报表，首屏仅启用 metrics', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  for (const key of Object.keys(state.enabledCalls) as (keyof typeof state.enabledCalls)[]) {
    state.enabledCalls[key].length = 0
  }
  state.row = { period_end: '2025-06-30', revenue: 100 }
  const host = document.createElement('div')
  const root = createRoot(host)
  try {
    await act(async () => root.render(<StockFinancialDetail symbol="600519.SH" name="贵州茅台" />))
    expect(state.enabledCalls.metrics.at(-1)).toBe(true)
    expect(state.enabledCalls.income.at(-1)).toBe(false)
    expect(state.enabledCalls.balance.at(-1)).toBe(false)
    expect(state.enabledCalls.cashFlow.at(-1)).toBe(false)
    expect(state.enabledCalls.shares.at(-1)).toBe(false)

    const incomeBtn = [...host.querySelectorAll('button')].find(node => node.textContent === '利润表')!
    await act(async () => incomeBtn.click())
    expect(state.enabledCalls.metrics.at(-1)).toBe(false)
    expect(state.enabledCalls.income.at(-1)).toBe(true)
    expect(state.enabledCalls.balance.at(-1)).toBe(false)
  } finally {
    await act(async () => root.unmount())
  }
})
