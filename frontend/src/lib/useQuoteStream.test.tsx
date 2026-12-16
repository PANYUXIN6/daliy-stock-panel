import { activateSession, lockSession } from './sessionRuntime'
import { beforeEach } from 'vitest'
// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { expect, it, vi } from 'vitest'
import { clearFocusSymbol, setFocusSymbol, useQuoteStream } from './useQuoteStream'
import { QK } from './queryKeys'
import { AuthContext } from './auth'
import type { User } from './api'
import { loadHistory as loadStockAnalysisHistory } from './stockAnalysisStore'
import { loadHistory as loadFinancialAnalysisHistory } from './aiReportStore'
vi.mock('@/components/AlertToast', () => ({ pushAlertToasts: vi.fn() }))
vi.mock('./stockAnalysisStore', () => ({ loadHistory: vi.fn() }))
vi.mock('./aiReportStore', () => ({ loadHistory: vi.fn() }))
vi.mock('@/components/Toast', () => ({ toast: vi.fn() }))
class Stream extends EventTarget {
  static current: Stream
  onopen: (() => void) | null = null
  onerror: (() => void) | null = null
  constructor() { super(); Stream.current = this }
  close() {}
}
function Probe() { useQuoteStream(false, undefined); return null }
function LiveProbe({ enabled = true, pages }: { enabled?: boolean; pages?: Record<string, boolean> }) {
  useQuoteStream(enabled, pages)
  return null
}
it('日线、日历与指数数据更新会失效各周期箱体，分钟更新保持箱体缓存', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('EventSource', Stream)
  const qc = new QueryClient()
  const keys = [QK.klineBoxes('600000.SH', 'daily', '2026-01-01', '2026-10-26'),
    QK.klineBoxes('000001.SH', 'weekly', '2021-01-01', '2026-10-26')]
  const root = createRoot(document.createElement('div'))
  try {
    await act(async () => root.render(<QueryClientProvider client={qc}><Probe /></QueryClientProvider>))
    for (const dataset of ['daily', 'calendar', 'index', 'etf', 'minute']) {
      keys.forEach(key => qc.setQueryData(key, { value: 1 }))
      await act(async () => Stream.current.dispatchEvent(new MessageEvent('data_updated', { data: JSON.stringify({ datasets: [dataset] }) })))
      keys.forEach(key => expect(qc.getQueryState(key)?.isInvalidated).toBe(dataset !== 'minute'))
    }
  } finally { await act(async () => root.unmount()); qc.clear(); vi.unstubAllGlobals() }
})
it('refreshes collected extension and environment results across pages without invalidating unrelated data', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('EventSource', Stream)
  const qc = new QueryClient()
  const keys = [['ext-data-rows', 'ext_gn_ths'], ['dimension-members', 'ext_gn_ths'], ['rps-rotation', 12], ['regime-history', 'all'], ['regime-mainline', 'concept'], ['regime-phases', '', ''], ['financials', 'metrics'], ['unrelated']]
  for (const key of keys) qc.setQueryData(key, { value: 1 })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(<QueryClientProvider client={qc}><Probe /></QueryClientProvider>))
    await act(async () => Stream.current.dispatchEvent(new MessageEvent('data_updated', { data: JSON.stringify({ datasets: ['ext_data'] }) })))
    for (const key of keys.slice(0, 3)) expect(qc.getQueryState(key)?.isInvalidated).toBe(true)
    expect(qc.getQueryState(keys[3])?.isInvalidated).toBe(false)
    await act(async () => Stream.current.dispatchEvent(new MessageEvent('data_updated', { data: JSON.stringify({ datasets: ['mainline'] }) })))
    expect(qc.getQueryState(keys[4])?.isInvalidated).toBe(true)
    expect(qc.getQueryState(keys[5])?.isInvalidated).toBe(true)
    expect(qc.getQueryState(keys[3])?.isInvalidated).toBe(false)
    await act(async () => Stream.current.dispatchEvent(new MessageEvent('data_updated', { data: JSON.stringify({ datasets: ['regime'] }) })))
    for (const key of keys.slice(3, 6)) expect(qc.getQueryState(key)?.isInvalidated).toBe(true)
    for (const key of keys.slice(6)) expect(qc.getQueryState(key)?.isInvalidated).toBe(false)
  } finally { await act(async () => root.unmount()); qc.clear(); vi.unstubAllGlobals() }
})
it('refreshes only the updated dataset even when realtime display is off, and catches up on connection', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('EventSource', Stream)
  const qc = new QueryClient()
  for (const key of [['kline-minute', '600000.SH'], ['financials', 'status'], ['pipeline-jobs'], ['review-publication', 'today'], ['screener-scoring-columns'], ['screener-cached'], ['unrelated']]) qc.setQueryData(key, { value: 1 })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(<QueryClientProvider client={qc}><Probe /></QueryClientProvider>))
    await act(async () => Stream.current.dispatchEvent(new MessageEvent('data_updated', { data: JSON.stringify({ datasets: ['minute'] }) })))
    expect(qc.getQueryState(['kline-minute', '600000.SH'])?.isInvalidated).toBe(true)
    expect(qc.getQueryState(['financials', 'status'])?.isInvalidated).toBe(false)
    expect(qc.getQueryState(['pipeline-jobs'])?.isInvalidated).toBe(true)
    expect(qc.getQueryState(['screener-scoring-columns'])?.isInvalidated).toBe(false)
    expect(qc.getQueryState(['screener-cached'])?.isInvalidated).toBe(false)
    await act(async () => Stream.current.dispatchEvent(new MessageEvent('data_updated', { data: JSON.stringify({ datasets: ['config'] }) })))
    expect(qc.getQueryState(['screener-scoring-columns'])?.isInvalidated).toBe(true)
    expect(qc.getQueryState(['screener-cached'])?.isInvalidated).toBe(true)
    await act(async () => Stream.current.dispatchEvent(new MessageEvent('data_updated', { data: JSON.stringify({ datasets: ['all'] }) })))
    expect(qc.getQueryState(['review-publication', 'today'])?.isInvalidated).toBe(true)
    await act(async () => Stream.current.onopen?.())
    expect(qc.getQueryState(['financials', 'status'])?.isInvalidated).toBe(true)
    expect(qc.getQueryState(['review-publication', 'today'])?.isInvalidated).toBe(true)
    expect(qc.getQueryState(['unrelated'])?.isInvalidated).toBe(false)
  } finally { await act(async () => root.unmount()); qc.clear(); vi.unstubAllGlobals() }
})

beforeEach(() => activateSession('test-user'))

it('refreshes only current Beijing-day strategy details and coalesces quote events', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.useFakeTimers()
  // UTC 已跨到 22 日，北京仍是当天 10 点；日期键明确按北京时间。
  vi.setSystemTime(new Date('2026-10-22T02:00:00Z'))
  vi.stubGlobal('EventSource', Stream)
  const qc = new QueryClient()
  const current = [
    QK.screenerSnapshot('stock', 'all', '2026-10-22', ''),
    QK.screenerSnapshot('stock', 'a', '2026-10-22', ''),
  ]
  const unchanged = [
    QK.screenerSnapshot('stock', 'all', '2026-10-21', ''),
    QK.screenerSnapshot('stock', 'a', '2026-10-21', ''),
    QK.screenerSnapshot('stock', 'all', '', ''),
  ]
  const keys = [...current, ...unchanged]
  const reset = () => keys.forEach(key => qc.setQueryData(key, { value: Date.now() }))
  reset()
  const root = createRoot(document.createElement('div'))
  try {
    await act(async () => root.render(<QueryClientProvider client={qc}><LiveProbe /></QueryClientProvider>))
    await act(async () => Stream.current.dispatchEvent(new MessageEvent('quotes_updated')))
    current.forEach(key => expect(qc.getQueryState(key)?.isInvalidated).toBe(true))
    unchanged.forEach(key => expect(qc.getQueryState(key)?.isInvalidated).toBe(false))
    reset()
    await act(async () => {
      vi.advanceTimersByTime(1000)
      Stream.current.dispatchEvent(new MessageEvent('quotes_updated'))
      Stream.current.dispatchEvent(new MessageEvent('quotes_updated'))
    })
    current.forEach(key => expect(qc.getQueryState(key)?.isInvalidated).toBe(false))
    await act(async () => vi.advanceTimersByTime(5000))
    current.forEach(key => expect(qc.getQueryState(key)?.isInvalidated).toBe(true))
    unchanged.forEach(key => expect(qc.getQueryState(key)?.isInvalidated).toBe(false))
  } finally {
    await act(async () => root.unmount())
    qc.clear(); vi.unstubAllGlobals(); vi.useRealTimers()
  }
})

it('respects screener refresh opt-out and cancels delayed invalidation when disabled or unmounted', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-10-21T16:30:00Z')) // 北京已是 22 日。
  vi.stubGlobal('EventSource', Stream)
  const qc = new QueryClient()
  const key = QK.screenerSnapshot('stock', 'a', '2026-10-22', '')
  qc.setQueryData(key, {})
  const root = createRoot(document.createElement('div'))
  let mounted = true
  const render = (enabled: boolean, pages?: Record<string, boolean>) => root.render(
    <QueryClientProvider client={qc}><LiveProbe enabled={enabled} pages={pages} /></QueryClientProvider>,
  )
  try {
    await act(async () => render(true, { 'screener-cached': false }))
    await act(async () => Stream.current.dispatchEvent(new MessageEvent('quotes_updated')))
    expect(qc.getQueryState(key)?.isInvalidated).toBe(false)
    await act(async () => render(true))
    await act(async () => Stream.current.dispatchEvent(new MessageEvent('quotes_updated')))
    expect(qc.getQueryState(key)?.isInvalidated).toBe(true)
    qc.setQueryData(key, {})
    await act(async () => Stream.current.dispatchEvent(new MessageEvent('quotes_updated')))
    await act(async () => render(false))
    await act(async () => vi.advanceTimersByTime(6000))
    expect(qc.getQueryState(key)?.isInvalidated).toBe(false)
    await act(async () => render(true))
    await act(async () => Stream.current.dispatchEvent(new MessageEvent('quotes_updated')))
    qc.setQueryData(key, {})
    await act(async () => Stream.current.dispatchEvent(new MessageEvent('quotes_updated')))
    await act(async () => root.unmount())
    mounted = false
    await act(async () => vi.advanceTimersByTime(6000))
    expect(qc.getQueryState(key)?.isInvalidated).toBe(false)
  } finally {
    if (mounted) await act(async () => root.unmount())
    qc.clear(); vi.unstubAllGlobals(); vi.useRealTimers()
  }
})


it.each(['regime', 'config'])('%s 外部更新在关闭实时刷新时也撤销看板和环境口径缓存', async dataset => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('EventSource', Stream)
  const qc = new QueryClient()
  const keys = [
    QK.overviewMarket(), QK.overviewMarket('2026-10-16'),
    QK.regimeObservations('2026-10-16'), QK.regimeHistory(250),
    QK.regimeStates(250), QK.regimePhases(),
    QK.regimeCoverage, QK.regimeMainline('concept'),
  ]
  for (const key of [...keys, QK.etfReference()]) qc.setQueryData(key, { value: 1 })
  const root = createRoot(document.createElement('div'))
  try {
    await act(async () => root.render(<QueryClientProvider client={qc}><Probe /></QueryClientProvider>))
    await act(async () => Stream.current.dispatchEvent(new MessageEvent('data_updated', { data: JSON.stringify({ datasets: [dataset] }) })))
    for (const key of keys) expect(qc.getQueryState(key)?.isInvalidated).toBe(true)
    expect(qc.getQueryState(QK.etfReference())?.isInvalidated).toBe(false)
  } finally { await act(async () => root.unmount()); qc.clear(); vi.unstubAllGlobals() }
})

it('晚报发布刷新晚报与监控规则查询，行情推送不改变归档事实', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('EventSource', Stream)
  const qc = new QueryClient()
  const reportKeys = [QK.eveningReport('2026-11-02'), QK.eveningReport('2026-11-02', 'original'), QK.eveningReportStatus('2026-11-02'), QK.monitorRules]
  for (const key of [...reportKeys, QK.watchlist]) qc.setQueryData(key, { value: 1 })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(<QueryClientProvider client={qc}><LiveProbe /></QueryClientProvider>))
    await act(async () => Stream.current.dispatchEvent(new MessageEvent('quotes_updated', { data: '{}' })))
    for (const key of reportKeys) expect(qc.getQueryState(key)?.isInvalidated).toBe(false)
    await act(async () => Stream.current.dispatchEvent(new MessageEvent('data_updated', { data: JSON.stringify({ datasets: ['evening_report'] }) })))
    for (const key of reportKeys) expect(qc.getQueryState(key)?.isInvalidated).toBe(true)
    expect(qc.getQueryState(QK.watchlist)?.isInvalidated).toBe(false)
  } finally { await act(async () => root.unmount()); qc.clear(); vi.unstubAllGlobals() }
})

it('客观回看更新只刷新当前账号个人查询，不波及其他账号与行情', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('EventSource', Stream)
  const qc = new QueryClient()
  const own = [QK.eveningPersonal('user-a', '2026-11-02', 'v1'), QK.eveningHistory('user-a', '2026-11')]
  const others = [QK.eveningPersonal('user-b', '2026-11-02', 'v1'), QK.eveningReport('2026-11-02'), QK.watchlist]
  for (const key of [...own, ...others]) qc.setQueryData(key, { value: 1 })
  const root = createRoot(document.createElement('div'))
  try {
    await act(async () => root.render(<AuthContext.Provider value={{ id: 'user-a' } as User}><QueryClientProvider client={qc}><Probe /></QueryClientProvider></AuthContext.Provider>))
    await act(async () => Stream.current.dispatchEvent(new MessageEvent('data_updated', { data: JSON.stringify({ datasets: ['evening_report_tracking'] }) })))
    own.forEach(key => expect(qc.getQueryState(key)?.isInvalidated).toBe(true))
    others.forEach(key => expect(qc.getQueryState(key)?.isInvalidated).toBe(false))
  } finally { await act(async () => root.unmount()); qc.clear(); vi.unstubAllGlobals() }
})

it('skips full invalidation storm on initial open, catches up on reconnect, and stops reconnecting when session locks', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.useFakeTimers()
  vi.stubGlobal('EventSource', Stream)
  vi.mocked(loadStockAnalysisHistory).mockClear()
  vi.mocked(loadFinancialAnalysisHistory).mockClear()
  const qc = new QueryClient()
  qc.setQueryData(['financials', 'status'], { value: 1 })
  qc.setQueryData(['unrelated'], { value: 1 })
  const root = createRoot(document.createElement('div'))
  try {
    await act(async () => root.render(<QueryClientProvider client={qc}><Probe /></QueryClientProvider>))
    // 首次建连：不触发全量失效风暴，也不无条件拉取分析历史
    await act(async () => Stream.current.onopen?.())
    expect(qc.getQueryState(['financials', 'status'])?.isInvalidated).toBe(false)
    expect(loadStockAnalysisHistory).not.toHaveBeenCalled()
    expect(loadFinancialAnalysisHistory).not.toHaveBeenCalled()

    // 断线重连后：补刷受管数据集与分析历史，不影响 unrelated
    await act(async () => Stream.current.onerror?.())
    await act(async () => vi.advanceTimersByTime(5_000))
    await act(async () => Stream.current.onopen?.())
    expect(qc.getQueryState(['financials', 'status'])?.isInvalidated).toBe(true)
    expect(qc.getQueryState(['unrelated'])?.isInvalidated).toBe(false)
    expect(loadStockAnalysisHistory).toHaveBeenCalledTimes(1)
    expect(loadFinancialAnalysisHistory).toHaveBeenCalledTimes(1)

    // 会话锁定后：onerror 不再排程重连，不抛未捕获 AbortError
    lockSession()
    await act(async () => Stream.current.onerror?.())
    await expect(act(async () => { vi.advanceTimersByTime(60_000) })).resolves.toBeUndefined()
  } finally {
    await act(async () => root.unmount())
    qc.clear(); vi.unstubAllGlobals(); vi.useRealTimers()
  }
})

it('catches up managed datasets and analysis history when initial connection fails and later recovers', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.useFakeTimers()
  vi.stubGlobal('EventSource', Stream)
  vi.mocked(loadStockAnalysisHistory).mockClear()
  vi.mocked(loadFinancialAnalysisHistory).mockClear()
  const qc = new QueryClient()
  qc.setQueryData(['financials', 'status'], { value: 1 })
  qc.setQueryData(['unrelated'], { value: 1 })
  const root = createRoot(document.createElement('div'))
  try {
    await act(async () => root.render(<QueryClientProvider client={qc}><Probe /></QueryClientProvider>))
    // 首连尚未 open 就直接失败
    await act(async () => Stream.current.onerror?.())
    expect(qc.getQueryState(['financials', 'status'])?.isInvalidated).toBe(false)
    expect(loadStockAnalysisHistory).not.toHaveBeenCalled()
    expect(loadFinancialAnalysisHistory).not.toHaveBeenCalled()

    // 退避重连后首次成功 open：即使 hasOpened 仍为 false，因 failCount > 0 也必须触发补刷失效
    await act(async () => vi.advanceTimersByTime(5_000))
    await act(async () => Stream.current.onopen?.())
    expect(qc.getQueryState(['financials', 'status'])?.isInvalidated).toBe(true)
    expect(qc.getQueryState(['unrelated'])?.isInvalidated).toBe(false)
    expect(loadStockAnalysisHistory).toHaveBeenCalledTimes(1)
    expect(loadFinancialAnalysisHistory).toHaveBeenCalledTimes(1)
  } finally {
    await act(async () => root.unmount())
    qc.clear(); vi.unstubAllGlobals(); vi.useRealTimers()
  }
})

it('discards out-of-order focus klineDailyLatest responses via monotonic seq', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('EventSource', Stream)
  const resolvers: Array<(v: any) => void> = []
  const qc = new QueryClient()
  const fetchSpy = vi.spyOn(qc, 'fetchQuery').mockImplementation(() => new Promise(resolve => { resolvers.push(resolve) }))
  const key = QK.kline('600519.SH', '2026-01-01', '2026-10-26')
  qc.setQueryData(key, {
    symbol: '600519.SH',
    rows: [{ date: '2026-10-26', open: 100, high: 100, low: 100, close: 100, volume: 1 }],
  })
  setFocusSymbol('600519.SH')
  const root = createRoot(document.createElement('div'))
  try {
    await act(async () => root.render(<QueryClientProvider client={qc}><LiveProbe /></QueryClientProvider>))
    await act(async () => Stream.current.dispatchEvent(new MessageEvent('quotes_updated')))
    await act(async () => Stream.current.dispatchEvent(new MessageEvent('quotes_updated')))
    expect(resolvers).toHaveLength(2)
    // 后发请求先返回（最新价 105），随后早发请求迟到（旧价 101）不得覆盖 105
    await act(async () => {
      resolvers[1]({ symbol: '600519.SH', row: { date: '2026-10-26', open: 100, high: 105, low: 100, close: 105, volume: 2 } })
      await Promise.resolve()
    })
    expect((qc.getQueryData(key) as any).rows[0].close).toBe(105)
    await act(async () => {
      resolvers[0]({ symbol: '600519.SH', row: { date: '2026-10-26', open: 100, high: 101, low: 100, close: 101, volume: 1 } })
      await Promise.resolve()
    })
    expect((qc.getQueryData(key) as any).rows[0].close).toBe(105)
  } finally {
    clearFocusSymbol()
    fetchSpy.mockRestore()
    await act(async () => root.unmount())
    qc.clear(); vi.unstubAllGlobals()
  }
})
