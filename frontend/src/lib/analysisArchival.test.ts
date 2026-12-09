// @vitest-environment jsdom
import { act, createElement } from 'react'
import { createRoot } from 'react-dom/client'
import { expect, it, vi } from 'vitest'
import {
  findLatestHistoryReport as stockHistory,
  findTodayReport,
  startAnalysis as startStock,
  useDialogState as useStockDialogState,
} from './stockAnalysisStore'
import {
  findLatestHistoryReport as financialHistory,
  startAnalysis as startFinancial,
  useDialogState as useFinancialDialogState,
} from './aiReportStore'

const mocks = vi.hoisted(() => ({ stockSave: vi.fn(), financialSave: vi.fn(), stockList: vi.fn(), financialList: vi.fn() }))
vi.mock('./api', () => ({ api: {
  async *stockAnalyzeStream() {
    yield { type: 'delta', content: '个股' }
    yield { type: 'delta', content: '报告' }
    yield { type: 'done', archived: true, report_id: 'stock-report' }
  },
  async *financialAnalyzeStream() {
    yield { type: 'delta', content: '财务' }
    yield { type: 'delta', content: '报告' }
    yield { type: 'done', archived: true, report_id: 'financial-report' }
  },
  stockAnalysisReportSave: mocks.stockSave, financialReportSave: mocks.financialSave,
  stockAnalysisReportsList: mocks.stockList, financialReportsList: mocks.financialList,
}, friendlyStreamError: (s: string) => s }))

it('uses collector archived stock and financial reports without duplicate writes and keeps dialogSnap stable across deltas', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  mocks.stockList.mockResolvedValue({ reports: [{ id: 'stock-report', symbol: '600000.SH', content: '个股报告', created_at: '2026-10-22T00:15:00' }] })
  mocks.financialList.mockResolvedValue({ reports: [{ id: 'financial-report', symbol: '600000.SH', content: '财务报告', created_at: '2026-10-22T00:15:00' }] })

  let stockRenders = 0
  let financialRenders = 0
  function Probe() {
    useStockDialogState(); stockRenders += 1
    useFinancialDialogState(); financialRenders += 1
    return null
  }
  const root = createRoot(document.createElement('div'))
  try {
    await act(async () => root.render(createElement(Probe)))
    const beforeStock = stockRenders
    await act(async () => {
      await startStock('600000.SH', '浦发银行')
      await startFinancial('600000.SH', '浦发银行')
    })
    await vi.waitFor(() => { expect(mocks.stockList).toHaveBeenCalled(); expect(mocks.financialList).toHaveBeenCalled() })
    // 只有打开两个弹窗触发状态变化，流式 delta 与 done 不应让 dialogSnap 产生多余引用变化
    expect(stockRenders - beforeStock).toBeLessThanOrEqual(2)
    expect(financialRenders - beforeStock).toBeLessThanOrEqual(2)
    expect((await stockHistory('600000.SH'))?.id).toBe('stock-report')
    expect((await financialHistory('600000.SH'))?.id).toBe('financial-report')
    expect(mocks.stockSave).not.toHaveBeenCalled()
    expect(mocks.financialSave).not.toHaveBeenCalled()

    // UTC 2026-10-21 16:30 = 北京时间 2026-10-22 00:30，应命中 10-22 当日报告
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-10-21T16:30:00Z'))
    expect((await findTodayReport('600000.SH'))?.id).toBe('stock-report')
  } finally {
    vi.useRealTimers()
    await act(async () => root.unmount())
  }
})
