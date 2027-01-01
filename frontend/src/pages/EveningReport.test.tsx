// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { loadFrontendExtensions, finalizeFrontendExtensions } from '@/extensions/registry'
import { afterEach, beforeAll, beforeEach, expect, it, vi } from 'vitest'
import { EveningReport } from './EveningReport'
import { EveningReportContent } from '@/components/evening-report/EveningReportContent'
import { type ConsolidationWatchItem, type EveningReport as Report, type EveningObservation, type EveningPerformance, type EveningPersonalRecord, type User } from '@/lib/api'
import { AuthContext } from '@/lib/auth'
import { QK } from '@/lib/queryKeys'
const mocks = vi.hoisted(() => ({ get: vi.fn(), status: vi.fn(), add: vi.fn(), rebuild: vi.fn(), personal: vi.fn(), indexWaves: vi.fn(), recapSummary: vi.fn(), watched: [] as {symbol: string}[] }))
vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), api: {
  indexWaves: mocks.indexWaves,
  eveningReport: mocks.get,
  eveningReportStatus: mocks.status,
  recapPipelineSummary: mocks.recapSummary,
  watchlistList: async () => ({ symbols: mocks.watched }),
  watchlistGroups: async () => ({ groups: [{ id: 'group-a', name: '观察组', color: 'blue' }] }),
  watchlistAdd: mocks.add, eveningReportRebuild: mocks.rebuild,
  eveningPersonal: mocks.personal,
} }))
vi.mock('@/components/evening-report/IndexWaveChart', () => ({
  indexNames: { '000001.SH': '上证指数', '399006.SZ': '创业板指' },
  IndexWaveChart: ({ symbol, rows }: { symbol: string; rows: { causal?: { regime: string; wave: string } | null }[] }) => {
    const last = rows.at(-1)?.causal
    return <section data-wave-chart={symbol}>{symbol === '000001.SH' ? '上证指数' : '创业板指'}{last ? ` · ${last.regime} ${last.wave}浪` : ''}</section>
  },
}))
vi.mock('@/lib/useCollectorJob', () => ({ useCollectorJob: (id: string | null) => ({ running: false, cancel: {}, data: id ? { status: 'succeeded', progress: 100, error: null } : undefined, message: id ?? '' }) }))
vi.mock('@/components/StockPreviewDialog', () => ({ StockPreviewDialog: ({ symbol, onClose }: { symbol: string | null; onClose: () => void }) => symbol ? <div role="dialog">当前行情 {symbol}<button onClick={onClose}>关闭</button></div> : null }))
function fixture(version = 'v1'): Report {
  return {
    date: '2026-11-02', trade_date: '2026-11-02', next_trade_date: '2026-11-03', cutoff: '2026-11-02 17:00', generated_at: '2026-11-02 18:00', version, kind: 'original', mode: 'live', status: 'published', rule_version: 'test-v1', summary: `${version}固定摘要`, market: { phase: 'unclassified', phase_reason: '阶段未命中规则' }, selected: ['000001.SZ'],
    records: [{ symbol: '000001.SZ', name: '样例股份', selected: true,
      observation: { ...observation(), risks: ['市场政策证据不足', '位置尚未确认', '当前风险不能计算'] } }],
    statistics: { scope_count: 100, eligible_count: 90, branch_count: 1, pool_counts: { A: 0, B: 0, C: 1 }, selected_count: 1, zero_selection_reasons: [] }, provenance: { source_date: null },
  }
}
let host: HTMLDivElement, root: Root, client: QueryClient
beforeAll(async () => {
  await loadFrontendExtensions({ assistant: () => import('@/custom/assistant/extension') })
  finalizeFrontendExtensions(new Set())
})
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  mocks.get.mockReset().mockImplementation(async (_date: string, version: string) => fixture(version || 'v1'))
  mocks.status.mockReset().mockImplementation(async (date: string) => ({ date: date || '2026-11-02', status: 'waiting', reason: '等待本轮完整分类观察' }))
  mocks.add.mockReset(); mocks.rebuild.mockReset(); mocks.watched = []
  mocks.indexWaves.mockReset().mockResolvedValue({ '000001.SH': [{ date: '2026-11-02', causal: { regime: '上升', wave: '3' } }], '399006.SZ': [] })
  mocks.recapSummary.mockReset().mockImplementation(async (date?: string) => ({
    status: 'not_run', date: date || '2026-11-02', mindset_badge: null, branch_badges: {}, stock_badges: {},
  }))
  mocks.personal.mockReset().mockImplementation(async (date: string, version: string) => {
    const report = await mocks.get(date, version)
    return { user_id: 'test', date, version, ready: true, records: (report.records ?? []).filter((row: Report['records'][number]) => report.selected.includes(row.symbol)).map((row: Report['records'][number]) => personalRecord(row, date, version, report.kind)) }
  })
  host = document.createElement('div'); document.body.append(host); root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity, gcTime: Infinity } } })
})
afterEach(async () => { await act(async () => root.unmount()); client.clear(); host.remove() })
function personalRecord(row: Report['records'][number], date: string, version: string, reportKind: EveningPersonalRecord['report_kind'] = 'original'): EveningPersonalRecord {
  const performance = (window: number): EveningPerformance => ({ window, target_date: null, as_of: date, return: null, status: 'not_due', reason: '目标日未到', trading_constraints: [], data_version: null })
  return { id: `${version}:${row.symbol}`, version, report_kind: reportKind, day: date, month: date.slice(0, 7), symbol: row.symbol, name: row.name, episode_id: row.symbol, observation: row.observation ?? null,
    started_at: date, last_seen: date, ended_at: null, first_reference: `${version}:${row.symbol}`, historical: false,
    performance: { '1': performance(1), '3': performance(3), '5': performance(5) } }
}
async function render(role = 'guest', entry = '/evening-report') { await act(async () => root.render(<AuthContext.Provider value={{ id: 'test', role } as User}><QueryClientProvider client={client}><MemoryRouter initialEntries={[entry]}><EveningReport /></MemoryRouter></QueryClientProvider></AuthContext.Provider>)); await settle(); await settle(); await settle() }
async function settle() { await act(async () => { await new Promise(resolve => setTimeout(resolve, 30)) }) }
async function click(text: string) { const button = [...document.querySelectorAll('button')].find(b => b.textContent === text); expect(button).toBeTruthy(); await act(async () => button!.click()); await settle() }
async function change(label: string, value: string) { const element = host.querySelector(`[aria-label="${label}"]`) as HTMLInputElement; await act(async () => { const setter = Object.getOwnPropertyDescriptor(element instanceof HTMLSelectElement ? HTMLSelectElement.prototype : HTMLInputElement.prototype, 'value')!.set!; setter.call(element, value); element.dispatchEvent(new Event(element instanceof HTMLSelectElement ? 'change' : 'input', { bubbles: true })) }); await settle() }

it.each([false, true])('收盘后打开详情会刷新盘前的个人记录（重新进入晚报 %s）', async reopenReport => {
  const close = Date.parse('2026-11-03T15:00:00+08:00')
  const clock = vi.spyOn(Date, 'now').mockReturnValue(close - 2_000)
  const options = client.getDefaultOptions()
  client.setDefaultOptions({ ...options, queries: { ...options.queries, staleTime: 5_000 } })
  mocks.personal.mockImplementation(async (date: string, version: string) => {
    const record = personalRecord(fixture().records[0], date, version)
    record.performance['1'] = { ...record.performance['1'], target_date: '2026-11-03',
      status: Date.now() >= close ? 'overdue_pending_review' : 'not_due' }
    return { user_id: 'test', date, version, ready: true, records: [record] }
  })
  try {
    await render()
    expect(mocks.personal).toHaveBeenCalledTimes(1)
    if (reopenReport) await act(async () => root.render(null))
    clock.mockReturnValue(close + 1_000)
    if (reopenReport) {
      await render()
      expect(mocks.personal).toHaveBeenCalledTimes(2)
    }
    await click('查看详情')
    expect(document.querySelector('[role="dialog"]')?.textContent).toContain('已到期，待回看')
  } finally {
    clock.mockRestore()
  }
})

it.each([false, true])('打开详情会替换仍在进行的盘前个人请求（已有缓存 %s）', async hasCache => {
  const close = Date.parse('2026-11-03T15:00:00+08:00')
  const clock = vi.spyOn(Date, 'now').mockReturnValue(close - 2_000)
  const previousReads = hasCache ? 2 : 1
  let previousRequest: { signal: AbortSignal; finish: () => void } | undefined
  mocks.personal.mockImplementation((date: string, version: string, signal: AbortSignal) => {
    const record = personalRecord(fixture().records[0], date, version)
    record.performance['1'] = { ...record.performance['1'], target_date: '2026-11-03',
      status: Date.now() >= close ? 'overdue_pending_review' : 'not_due' }
    const response = { user_id: 'test', date, version, ready: true, records: [record] }
    if (mocks.personal.mock.calls.length !== previousReads) return Promise.resolve(response)
    return new Promise(resolve => { previousRequest = { signal, finish: () => resolve(response) } })
  })
  try {
    await render()
    if (hasCache) {
      await act(async () => { void client.invalidateQueries({ queryKey: QK.eveningPersonal('test', '2026-11-02', 'v1') }) })
      await settle()
    }
    expect(previousRequest).toBeDefined()
    clock.mockReturnValue(close + 1_000)
    await click('查看详情')
    expect(mocks.personal).toHaveBeenCalledTimes(previousReads + 1)
    expect(previousRequest!.signal.aborted).toBe(true)
    await act(async () => previousRequest!.finish())
    await settle()
    expect(document.querySelector('[role="dialog"]')?.textContent).toContain('已到期，待回看')
  } finally {
    clock.mockRestore()
  }
})

it('默认展示最近交易日的缺报状态，不为历史日期提供生成操作', async () => {
  const status = { date: '2026-11-13', status: 'unpublished', reason: '该日无正式晚报' }
  mocks.status.mockResolvedValue(status)
  mocks.get.mockResolvedValue(status)
  await render('admin')
  expect((host.querySelector('[aria-label="报告日期"]') as HTMLInputElement).value).toBe('2026-11-13')
  expect(host.textContent?.match(/2026-11-13 · 未发布/g)).toHaveLength(1)
  expect(host.textContent).not.toContain('今日生成状态')
  expect(mocks.get).toHaveBeenCalledTimes(1)
  expect(mocks.get).toHaveBeenCalledWith('', '', expect.any(AbortSignal))
  expect(host.textContent).not.toContain('生成管理')
  expect(mocks.rebuild).not.toHaveBeenCalled()
})
it('手动选择历史日期后只显示所选日期状态，最近日失败不串入', async () => {
  mocks.status.mockImplementation(async (date: string) => date
    ? { date, status: 'waiting', reason: '所选日期等待输入' }
    : { date: '2026-11-13', status: 'failed', reason: '最近日失败原因' })
  mocks.get.mockImplementation(mocks.status)
  await render()
  expect(host.textContent).toContain('最近日失败原因')
  await change('报告日期', '2026-11-02')
  expect(host.textContent).toContain('所选日期等待输入')
  expect(host.textContent?.match(/2026-11-02 · 等待数据/g)).toHaveLength(1)
  expect(host.textContent).not.toContain('最近日失败原因')
  expect(host.textContent).not.toContain('2026-11-13')
})
it('没有已知交易日时显示日历提示，不向自然日请求报告或提供生成操作', async () => {
  const noCalendar = { date: '', status: 'waiting', reason: '交易日历尚未就绪，暂时无法确定最近交易日' }
  mocks.status.mockResolvedValue(noCalendar)
  mocks.get.mockResolvedValue(noCalendar)
  await render('admin')
  expect(host.textContent).toContain('暂时无法确定最近交易日')
  expect(host.textContent).not.toContain('生成管理')
  expect(mocks.get.mock.calls.every(([date]) => date === '')).toBe(true)
})

it('按归档名单顺序展示且每股只出现一次', async () => {
  const report = fixture()
  report.records = Array.from({ length: 7 }, (_, i) => ({ ...report.records[0], symbol: `stock${i}`, name: `股票${i}` }))
  report.selected = ['stock6', 'stock4', 'stock2', 'stock0', 'stock5', 'stock1', 'stock3', 'stock6']
  mocks.get.mockResolvedValue(report)
  await render()
  expect(displayed()).toEqual(['stock6', 'stock4', 'stock2', 'stock0', 'stock5', 'stock1', 'stock3'])
  expect(host.textContent).not.toContain('完整明细')
  expect(host.textContent).not.toContain('固定摘要')
})
it('零入选明确空态，不能回退显示未入选对象或审计计数', async () => {
  const report = fixture(); report.selected = []; report.statistics.eligible_count = 148; report.summary = '完整跟踪148只'
  report.statistics.zero_selection_reasons = ['入选题材中没有满足角色及交易资格的可分配个股']
  mocks.get.mockResolvedValue(report)
  await render()
  expect(host.textContent).toContain('暂无符合条件的观察股票')
  expect(host.textContent).toContain('入选题材中没有满足角色及交易资格的可分配个股')
  expect(host.querySelectorAll('article')).toHaveLength(0)
  expect(host.textContent).not.toContain('148')
  expect(host.textContent).not.toContain('样例股份')
  expect(host.textContent).toContain('2026-11-02 · 等待数据')
})
it('使用实际入选题材及原始收盘价，比例和成交额单位正确且限制保留', async () => {
  const report = fixture()
  const obs = report.records[0].observation
  obs.primary_branch = { ...obs.primary_branch!, id: 'chosen', name: '实际题材' }
  obs.values = { raw_close: 10, return_5d: .12, return_20d: .2, amount_day: 200000000 }
  mocks.get.mockResolvedValue(report)
  await render()
  for (const text of ['实际题材', obs.pool!.reason, '10.00', '+12.00%', '+20.00%', '2.00亿', '市场政策证据不足', '位置尚未确认']) expect(host.textContent).toContain(text)
})
it('缺少角色与收盘价时保留待核验状态', async () => {
  const report = fixture()
  report.records[0].observation.niche = undefined
  report.records[0].observation.values.raw_close = null
  mocks.get.mockResolvedValue(report)
  await render()
  expect(host.textContent).toContain('生态位待核验')
  expect(host.querySelector('td[title="必要数据缺失，不能补零"]')?.textContent).toBe('—')
})

it('刷新进入下一份定稿或切换日期时关闭行情，并读取对应的个人记录', async () => {
  let latestDay = '2026-11-02'
  mocks.status.mockImplementation(async (date: string) => ({ date: date || latestDay, status: 'published' }))
  mocks.get.mockImplementation(async (date: string) => {
    const effective = date || latestDay
    const report = fixture(effective === '2026-11-03' ? 'v2' : 'v1')
    report.date = report.trade_date = effective
    report.records[0].name = effective === '2026-11-03' ? '次日股票' : '首日股票'
    return report
  })
  await render(); await act(async () => (host.querySelector('[data-report-stock] button') as HTMLButtonElement).click())
  expect(document.querySelector('[role="dialog"]')).not.toBeNull()
  latestDay = '2026-11-03'
  await click('刷新'); await settle(); await settle()
  expect(document.querySelector('[role="dialog"]')).toBeNull()
  expect(host.textContent).toContain('次日股票')
  expect(mocks.personal).toHaveBeenCalledWith('2026-11-03', 'v2', expect.any(AbortSignal))
  await act(async () => (host.querySelector('[data-report-stock] button') as HTMLButtonElement).click()); await change('报告日期', '2026-11-02')
  expect(document.querySelector('[role="dialog"]')).toBeNull()
  expect(host.textContent).toContain('首日股票')
})
it('历史记录链接保留当时报告，切日后恢复默认读取', async () => {
  await render('guest', '/evening-report?date=2026-11-02&version=v2')
  expect(mocks.get).toHaveBeenCalledWith('2026-11-02', 'v2', expect.any(AbortSignal))
  expect(mocks.personal).toHaveBeenCalledWith('2026-11-02', 'v2', expect.any(AbortSignal))
  await change('报告日期', '2026-10-30')
  expect(mocks.get).toHaveBeenCalledWith('2026-10-30', '', expect.any(AbortSignal))
})
it('添加失败保留分组重试，成功只刷新自选且已有自选不可重复提交', async () => {
  mocks.add.mockRejectedValueOnce(new Error('连接失败')).mockImplementationOnce(async () => { mocks.watched = [{symbol:'000001.SZ'}]; return {symbols:mocks.watched} })
  await render(); await click('查看详情'); const invalidate = vi.spyOn(client, 'invalidateQueries')
  await click('加入自选'); await click('观察组')
  expect(document.body.textContent).toContain('连接失败')
  await click('按原分组重试')
  expect(mocks.add).toHaveBeenNthCalledWith(2, '000001.SZ', '每日晚报 2026-11-02', 'group-a')
  expect(invalidate.mock.calls.map(args => args[0]?.queryKey)).toEqual([QK.watchlist, ['watchlist-enriched']])
  const button = [...document.querySelectorAll('button')].find(b => b.textContent === '已在自选')!
  expect(button.disabled).toBe(true)
  await act(async () => button.click()); expect(mocks.add).toHaveBeenCalledTimes(2)
})
it('添加中禁用按钮，阻止重复请求', async () => {
  let resolve!: (value: unknown) => void
  mocks.add.mockImplementation(() => new Promise(done => {resolve = done}))
  await render(); await click('查看详情'); await click('加入自选'); await click('观察组')
  const button = [...document.querySelectorAll('button')].find(b => b.textContent === '添加中…')!
  expect(button.disabled).toBe(true)
  await act(async () => button.click()); expect(mocks.add).toHaveBeenCalledTimes(1)
  await act(async () => {mocks.watched = [{symbol:'000001.SZ'}]; resolve({symbols:mocks.watched})})
})
it('未生成与读取失败不冒充有效空结果，普通用户没有生成操作', async () => {
  const waiting = {date:'2026-11-02',status:'waiting',reason:'等待正式行情'}
  mocks.get.mockResolvedValueOnce(waiting)
  mocks.status.mockResolvedValueOnce(waiting)
  await render()
  expect(host.textContent).toContain('等待正式行情')
  expect(host.textContent).not.toContain('暂无符合条件的观察股票')
  expect(host.textContent).not.toContain('生成管理')
  mocks.get.mockRejectedValueOnce(new Error('该日读取失败'))
  await change('报告日期', '2026-10-30')
  expect(host.textContent).toContain('该日读取失败')
  expect(mocks.rebuild).not.toHaveBeenCalled()
})
it('管理员显式提交，失败可见且切日后迟到结果不串任务', async () => {
  mocks.rebuild.mockRejectedValueOnce(new Error('输入未就绪'))
  const today = '2026-11-02'
  const pending = { date: today, status: 'waiting', can_generate: true }
  mocks.status.mockImplementation(async (date: string) => !date || date === today ? pending : { date, status: 'unpublished' })
  mocks.get.mockImplementation(async (date: string) => !date || date === today ? pending : { date, status: 'unpublished' })
  await render('admin'); expect(mocks.rebuild).not.toHaveBeenCalled()
  await click('生成晚报'); expect(host.textContent).toContain('输入未就绪')
  let resolve!: (value: unknown)=>void
  mocks.rebuild.mockImplementation(()=>new Promise(done=>{resolve=done}))
  await click('生成晚报'); await change('报告日期','2026-10-30')
  await act(async()=>resolve({job_id:'old-job',status:'generating'})); await settle()
  expect(host.textContent).not.toContain('old-job')
})
it('恢复计算保留真实生成说明，不展示历史审计长页', async () => {
  mocks.get.mockResolvedValue({...fixture(),late_generation:true,recovery_note:'恢复计算、当时未发布',generated_at:'2026-11-03 09:30'})
  await render()
  expect(host.textContent).toContain('恢复计算、当时未发布 · 实际生成时间：2026-11-03 09:30')
  expect(host.textContent).not.toContain('覆盖与方法')
})

it('观察名单保留未归类、过热与成交限制提示，不从完整记录补位', async () => {
  const report = fixture()
  report.selection_policy_version = 'mainline-track-v3'
  report.market = { state: 'neutral', phase: 'unclassified', phase_reason: 'no_rule_match' }
  const row = report.records[0]
  row.observation.risks = ['价格位置过热', '当日一字涨停，存在成交限制']
  row.wait_conditions = ['等待下一交易日正式收盘']
  report.records.push({ ...row, symbol: '600000.SH', name: '未入选对象', selected: false })
  mocks.get.mockResolvedValue(report)
  await render()
  expect(host.querySelectorAll('[data-report-stock]')).toHaveLength(1)
  await click('查看详情')
  for (const text of ['本期观察 1 只', '价格位置过热', '当日一字涨停，存在成交限制', '等待下一交易日正式收盘']) expect(document.body.textContent).toContain(text)
  for (const text of ['未入选对象', '尚未满足：不过热', '阶段仍待确认', '不代表盈利预期或买点', '分类口径：']) expect(host.textContent).not.toContain(text)
  expect(document.querySelector('[role="dialog"]')?.textContent?.match(/价格位置过热/g)).toHaveLength(1)
})

it('晚报精简展示入围分支与主表，隐藏内部评分、辨识度与审计长句', async () => {
  const report = newFixture(1)
  report.branches = [
    { id: 'b1', name: '量子科技', rank: 1, score: 99.1, is_persistent: true, selected_count: 1, member_count: 10, missing_count: 0, dims: { W: 9.5, H: 100.0, P6: 110.1, V: 92.4, vol_ratio: 1.5, n_cap: 3 } },
  ]
  report.records[0].observation.slow_climb = { grade: 'T0', slope: 0.0112, r2: 0.912, max_drawdown_20d: 0.054 }
  mocks.get.mockResolvedValue(report)
  await render()
  expect(host.textContent).toContain('1 · 量子科技')
  expect(host.textContent).toContain('持续主线 · 入选 1 只')
  expect(mocks.indexWaves).toHaveBeenCalledWith('2026-08-05', '2026-11-02', expect.anything())
  expect(host.querySelectorAll('[data-wave-chart]')).toHaveLength(2)
  for (const hidden of ['99.1 分', '爆发宽度', '空间高度', '辨识度', '槽位', '斜率', '分类口径：', '下个交易日', '不代表盈利预期或买点']) {
    expect(host.textContent).not.toContain(hidden)
  }
  await click('查看详情')
  expect(document.querySelector('[role="dialog"]')?.textContent).toContain('斜率')
})

it('顶部波浪图读取失败支持重试，且刷新晚报联动重拉波浪图', async () => {
  mocks.indexWaves.mockRejectedValueOnce(new Error('指数服务暂不可用'))
  await render()
  expect(host.textContent).toContain('指数波浪读取失败：指数服务暂不可用')
  await click('重试波浪图')
  await settle()
  expect(host.querySelectorAll('[data-wave-chart]')).toHaveLength(2)
  const calls = mocks.indexWaves.mock.calls.length
  const refreshBtn = host.querySelector<HTMLButtonElement>('[aria-label="刷新晚报"]')!
  await act(async () => refreshBtn.click()); await settle(); await settle()
  expect(mocks.indexWaves.mock.calls.length).toBeGreaterThan(calls)
})

function observation(index = 0): EveningObservation {
  return { pool: { id: "C", reason: "突破承接未确认", reason_code: "attack_not_confirmed" }, primary_branch: { id: `theme${Math.floor(index / 3)}`, name: `题材${Math.floor(index / 3)}`, rank: 1, score: 60, is_persistent: true }, niche: { id: index % 3 === 2 ? "dragon" : "relay", label: index % 3 === 2 ? "总龙" : "接力", rank: 1, evidence: {} }, board: index % 2 ? 'main' : 'chinext',
    values: { raw_close: 10 + index, change_pct: index / 100, return_5d: index / 100, return_20d: index / 10, identity_score: 40 + index, amount_day: 200000000 },
    variables: {}, dip: { status: index % 2 ? 'partial' : 'none', primary_reason: '首波回调缩量待核验' }, risks: ['首波前置待核验'] }
}
function newFixture(count = 3) {
  const report = fixture()
  report.records = Array.from({ length: count }, (_, index) => ({ ...report.records[0], symbol: `0000${String(index).padStart(2, '0')}.SZ`, name: `观察股票${index}`, observation: observation(index) }))
  report.selected = report.records.map(record => record.symbol)
  report.branches = [...new Map(report.records.map(row => {
    const b = row.observation.primary_branch!
    return [b.id, { ...b, selected_count: report.records.filter(r => r.observation.primary_branch?.id === b.id).length,
      member_count: 4, missing_count: 0, dims: { W: 2, H: 3, P6: 4, V: 5, vol_ratio: 1, n_cap: 1 } }]
  })).values()]
  return report
}
function displayed() { return [...host.querySelectorAll('[data-report-stock]')].map(node => node.getAttribute('data-report-stock')) }

it('按归档分池和生态位筛选，空分支保留在摘要中', async () => {
  const report = newFixture(3)
  report.branches!.push({ ...report.branches![0], id: 'empty', name: '空分支', selected_count: 0 })
  report.records[0].observation.pool!.id = 'A'
  report.records[1].observation.pool!.id = 'B'
  report.records[1].observation.dip!.status = 'full'
  mocks.get.mockResolvedValue(report)
  await render()
  expect(host.querySelector('[aria-label="入围分支"]')?.textContent).toContain('空分支')
  for (const label of ['A 进攻池', 'B 低吸池', 'C 观察池']) {
    expect(host.querySelector(`[aria-label="${label}"]`)?.querySelectorAll('[data-report-stock]')).toHaveLength(1)
  }
  await change('低吸状态', 'full')
  expect(displayed()).toEqual([report.records[1].symbol])
  await click('清除筛选')
  await change('生态位', 'dragon')
  expect(displayed()).toEqual([report.records[2].symbol])
  await change('题材', 'empty')
  expect(displayed()).toEqual([])
})

it('15只观察股票按归档排序；组合筛选、数值排序及恢复都不重选、不改归档', async () => {
  const report = newFixture(15)
  report.records[0].observation!.values.return_5d = null
  report.selected = [...report.selected].reverse()
  const original = JSON.stringify(report)
  mocks.get.mockResolvedValue(report)
  await render()
  expect(displayed()).toEqual(report.selected)
  expect(host.querySelectorAll('table')).toHaveLength(1)
  for (const label of ['搜索股票', '星标', '盈亏']) expect(host.querySelector(`[aria-label="${label}"]`)).toBeNull()
  const requests = mocks.get.mock.calls.length
  const header = [...host.querySelectorAll('th')].find(node => node.textContent?.startsWith('5日涨幅'))!
  await act(async () => header.click())
  expect(displayed()[0]).toBe(report.records[1].symbol)
  expect(displayed().at(-1)).toBe(report.records[0].symbol)
  await act(async () => header.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true })))
  expect(displayed()[0]).toBe(report.records[14].symbol)
  expect(displayed().at(-1)).toBe(report.records[0].symbol)
  await click('恢复原报告顺序')
  expect(displayed()).toEqual(report.selected)
  await change('题材', 'theme1'); await change('生态位', 'relay'); await change('交易板块', 'chinext'); await change('观察池', 'C')
  expect(displayed()).toEqual([report.records[4].symbol])
  await change('观察池', 'B')
  expect(host.textContent).toContain('没有符合当前筛选的股票')
  expect(host.textContent).toContain('本报告仍有 15 只')
  await click('清除筛选')
  expect(displayed()).toEqual(report.selected)
  expect(JSON.stringify(report)).toBe(original)
  expect(mocks.get).toHaveBeenCalledTimes(requests)
  expect(mocks.rebuild).not.toHaveBeenCalled()
})

it('晚报表格不再展示我的记录列和星标盈亏按钮', async () => {
  mocks.get.mockResolvedValue(newFixture())
  await render()
  expect(host.textContent).not.toContain('我的记录')
  expect(host.querySelector('[aria-label*="个人反馈"]')).toBeNull()
})

it('详情按钮打开独立弹窗，关闭后恢复焦点，切股与切报告不残留旧详情', async () => {
  mocks.get.mockResolvedValue(newFixture())
  await render()
  const buttons = [...host.querySelectorAll('button')].filter(button => button.textContent === '查看详情')
  buttons[0].focus()
  await act(async () => buttons[0].click()); await settle()
  const dialog = document.querySelector('[role="dialog"]')!
  expect(dialog.getAttribute('aria-modal')).toBe('true')
  expect(dialog.querySelector('h3')?.textContent).toBe('观察股票0 · 观察详情')
  expect(dialog.textContent).toContain('报告日期 2026-11-02')
  expect(dialog.textContent).toContain('推荐后价格表现')
  expect(document.activeElement?.textContent).toBe('关闭详情')
  expect(buttons[0].textContent).toBe('查看详情')
  expect(buttons[0].hasAttribute('aria-expanded')).toBe(false)
  await click('关闭详情')
  expect(document.querySelector('[role="dialog"]')).toBeNull()
  expect(document.activeElement).toBe(buttons[0])

  buttons[1].focus()
  await act(async () => buttons[1].click()); await settle()
  expect(document.querySelector('[role="dialog"] h3')?.textContent).toBe('观察股票1 · 观察详情')
  await act(async () => document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })))
  expect(document.querySelector('[role="dialog"]')).toBeNull()
  expect(document.activeElement).toBe(buttons[1])

  await click('查看详情')
  await click('查看当前行情')
  expect(document.querySelectorAll('[role="dialog"]')).toHaveLength(1)
  expect(document.querySelector('[role="dialog"]')?.textContent).toContain('当前行情 000000.SZ')
  await click('关闭')
  await click('查看详情')
  mocks.get.mockImplementation(async (day: string) => ({ ...newFixture(1), date: day, trade_date: day }))
  await change('报告日期', '2026-11-01')
  expect(document.querySelector('[role="dialog"]')).toBeNull()
  expect(displayed()).toHaveLength(1)
})

it('日期切换不保留上一报告筛选', async () => {
  mocks.get.mockImplementation(async (day: string) => ({ ...newFixture(), date: day || '2026-11-02', trade_date: day || '2026-11-02' }))
  mocks.personal.mockResolvedValue({ user_id: 'test', ready: false, records: [] })
  await render()
  await change('题材', 'theme0'); await change('生态位', 'dragon')
  expect(displayed()).toHaveLength(1)
  await change('报告日期', '2026-11-01')
  expect(displayed()).toHaveLength(3)
  expect((host.querySelector('[aria-label="生态位"]') as HTMLSelectElement).value).toBe('')
})

it('晚报并列展示低吸、收盘异动和重点监控期，详情读取当日官方基准', async () => {
  const report = newFixture(1)
  report.records[0].observation.abnormal_move = {
    status: 'ordinary_triggered', rule_version: 'abnormal-rule-v1', benchmark: '399107.SZ',
    as_of: report.trade_date, is_intraday_estimate: false, max_closeness: 1.1,
    windows: { turnover_3d: { value: 33, ratio: 33, total: 24, threshold: 30, closeness: 1.1, span: 1 } },
    turnover_status: 'available', key_monitoring: { active: true, triggered_on: '2026-10-30', monitoring_start: report.trade_date, day_count: 1, total_days: 10 },
    recent_events: [{ date: report.trade_date, level: 'ordinary', reasons: ['turnover'] }],
  }
  mocks.get.mockResolvedValue(report)
  await render()
  expect(host.textContent).toContain('异动状态')
  expect(host.textContent).toContain('一般异动已触发')
  expect(host.textContent).toContain('重点监控期（第1/10日）')
  await click('查看详情')
  expect(document.querySelector('[role="dialog"]')?.textContent).toContain('深证A指')
  expect(document.querySelector('[role="dialog"]')?.textContent).toContain('累计24.0%')
})

it('总龙关注按正负零及缺失数值正确格式化异动空间', async () => {
  const cases = [
    { symbol: '000000.SZ', tag: '控异动总龙', headroom_pct: 0.08, expected: '控异动总龙 · MA5 10.09 · 异动+8.0%' },
    { symbol: '000001.SZ', tag: '控异动总龙', headroom_pct: -0.0774, expected: '控异动总龙 · MA5 10.09 · 异动-7.7%' },
    { symbol: '000002.SZ', tag: '控异动总龙', headroom_pct: 0, expected: '控异动总龙 · MA5 10.09 · 异动0.0%' },
    { symbol: '000003.SZ', tag: '总龙深水关注', headroom_pct: null, expected: '总龙深水关注 · MA5 10.09' },
    { symbol: '000004.SZ', tag: '总龙深水关注', headroom_pct: Number.NaN, expected: '总龙深水关注 · MA5 10.09' },
    { symbol: '000005.SZ', tag: '总龙深水关注', headroom_pct: Number.POSITIVE_INFINITY, expected: '总龙深水关注 · MA5 10.09' },
  ]
  const report = newFixture(cases.length)
  cases.forEach(({ tag, headroom_pct }, idx) => {
    report.records[idx].observation.dragon_watch = { tag, ma5: 10.09, low_ref: 9.22, headroom_pct }
  })
  await act(async () => root.render(<EveningReportContent report={report} reportNotes={[]} />))
  expect(host.textContent).not.toContain('异动+-')
  for (const item of cases) {
    const row = host.querySelector(`[data-report-stock="${item.symbol}"]`)?.closest('tr')
    const watchText = row?.querySelector('p.text-accent')?.textContent
    expect(watchText).toBe(item.expected)
    if (item.headroom_pct === null || !Number.isFinite(item.headroom_pct)) {
      expect(watchText).not.toContain('异动')
    }
  }
})

it('右上角重新生成按钮仅对管理员在当日16:00-24:00开放，且需二次确认才提交 force=true', async () => {
  mocks.status.mockResolvedValue({ date: '2026-11-02', status: 'published', can_regenerate: true })
  mocks.rebuild.mockResolvedValue({ job_id: 'regen-job-1', status: 'generating' })

  // 普通访客不可见
  await render('guest')
  expect(host.textContent).not.toContain('重新生成')

  // 管理员但非当日可重生成窗口（can_regenerate=false）不可见
  mocks.status.mockResolvedValue({ date: '2026-11-02', status: 'published', can_regenerate: false })
  await act(async () => root.render(null))
  client.clear()
  await render('admin')
  expect(host.textContent).not.toContain('重新生成')

  // 管理员且当日 16:00-24:00（can_regenerate=true）可见，二次确认后调用 force=true
  mocks.status.mockResolvedValue({ date: '2026-11-02', status: 'published', can_regenerate: true })
  await act(async () => root.render(null))
  client.clear()
  await render('admin')
  expect(host.textContent).toContain('重新生成')
  await click('重新生成')
  expect(host.textContent).toContain('覆盖当日晚报？')
  expect(mocks.rebuild).not.toHaveBeenCalled()
  await click('确认')
  expect(mocks.rebuild).toHaveBeenCalledWith('2026-11-02', true)
})

it('当日晚报未发布前默认展示上一份定稿并保留当日生成入口，发布后自动切换当日', async () => {
  let publishedToday = false
  mocks.status.mockImplementation(async (date: string) => {
    if (!date) {
      return publishedToday
        ? { date: '2026-11-03', status: 'published', can_regenerate: true }
        : { date: '2026-11-03', status: 'waiting', reason: '等待正式收盘数据', can_generate: true, latest_published_date: '2026-11-02' }
    }
    return date === '2026-11-03' && !publishedToday
      ? { date: '2026-11-03', status: 'waiting', reason: '等待正式收盘数据', can_generate: true }
      : { date, status: 'published' }
  })
  mocks.get.mockImplementation(async (date: string) => {
    const effective = date || (publishedToday ? '2026-11-03' : '2026-11-02')
    if (effective === '2026-11-03' && !publishedToday) return { date: '2026-11-03', status: 'waiting', reason: '等待正式收盘数据' }
    const report = fixture(effective === '2026-11-03' ? 'v2' : 'v1')
    report.date = report.trade_date = effective
    report.records[0].name = effective === '2026-11-03' ? '今日新股' : '昨日旧股'
    return report
  })
  mocks.rebuild.mockResolvedValue({ job_id: 'today-gen-1', status: 'generating' })

  await render('admin')
  // 默认展示上一份定稿（2026-11-02），顶部提示当日状态，且不展示"重新生成"覆盖按钮
  expect((host.querySelector('[aria-label="报告日期"]') as HTMLInputElement).value).toBe('2026-11-02')
  expect(host.textContent).toContain('当前展示上一份晚报（2026-11-02）')
  expect(host.textContent).toContain('2026-11-03 等待数据')
  expect(host.textContent).toContain('昨日旧股')
  expect(host.textContent).not.toContain('重新生成')
  // 管理员点击生成晚报仍针对当日 2026-11-03 提交
  await click('生成晚报')
  expect(mocks.rebuild).toHaveBeenCalledWith('2026-11-03', false)

  // 手动选择今日（2026-11-03）时严格展示今日等待态，不回退上一份
  await change('报告日期', '2026-11-03')
  expect(host.textContent).toContain('2026-11-03 · 等待数据')
  expect(host.textContent).not.toContain('昨日旧股')
  expect(host.textContent).not.toContain('当前展示上一份晚报')

  // 清空选日回到默认视图，当日发布并刷新后自动切换至今日定稿
  await change('报告日期', '')
  expect(host.textContent).toContain('昨日旧股')
  publishedToday = true
  await click('刷新'); await settle(); await settle()
  expect((host.querySelector('[aria-label="报告日期"]') as HTMLInputElement).value).toBe('2026-11-03')
  expect(host.textContent).toContain('今日新股')
  expect(host.textContent).not.toContain('当前展示上一份晚报')
})

it('默认回退加载上一份晚报期间不闪现整块今日未发布状态卡片', async () => {
  let resolvePrev!: (value: unknown) => void
  mocks.status.mockResolvedValue({
    date: '2026-11-03', status: 'waiting', reason: '等待正式收盘数据', latest_published_date: '2026-11-02',
  })
  mocks.get.mockImplementation(() => new Promise(resolve => { resolvePrev = resolve }))

  await render()
  expect(host.textContent).toContain('正在读取 2026-11-02 晚报观察名单…')
  expect(host.textContent).not.toContain('2026-11-03 · 等待数据')

  const prev = fixture('v1')
  prev.date = prev.trade_date = '2026-11-02'
  prev.records[0].name = '上一份定稿股'
  await act(async () => resolvePrev(prev))
  await settle(); await settle()
  expect(host.textContent).toContain('当前展示上一份晚报（2026-11-02）')
  expect(host.textContent).toContain('上一份定稿股')
  expect(host.textContent).not.toContain('2026-11-03 · 等待数据')
})

it('挂载四步白盒只读影子裁决徽章并正确链接到对应复盘环节，未运行时静默不占位', async () => {
  const report = newFixture(1)
  report.regime_route = {
    tier: 'active_rotation', reason: '活跃轮动阶段', no_open: false,
    phase: 'rotation', state: 'normal', sentiment_state: 'warm',
    pools: { A: ['dragon'], B: ['relay'], C: true }, a_min_grade: 'A2',
  }
  const branchId = report.branches![0].id
  const symbol = report.records[0].symbol
  mocks.get.mockResolvedValue(report)

  // 未运行（status === 'not_run'）：静默不占位
  await render()
  expect(mocks.recapSummary).toHaveBeenCalledWith('2026-11-02')
  expect(host.querySelectorAll('[data-shadow-badge]')).toHaveLength(0)

  // 已运行（status === 'ok'）：在心法横幅、入围分支头与个股行挂载徽章及跳转链接
  mocks.recapSummary.mockResolvedValue({
    status: 'ok',
    date: '2026-11-02',
    mindset_badge: { tag: '护盘失真防御占优', reason: '上证护盘而创业板弱势', tone: 'warning', stage: 'index_style', stale_upstream: false },
    branch_badges: {
      [branchId]: { tag: '主线证伪降级轮动', reason: '中位股大面率超 50%', tone: 'danger', stage: 'branch_verdict', stale_upstream: true },
    },
    stock_badges: {
      [symbol]: { tag: '绕异动次日滞涨', reason: '刚绕过异动但次日未能加速', tone: 'warning', stage: 'core_expectation', stale_upstream: false },
    },
  })
  await act(async () => root.render(null))
  client.clear()
  await render()

  const mindsetLink = host.querySelector<HTMLAnchorElement>('[data-shadow-badge="index_style"]')!
  const branchLink = host.querySelector<HTMLAnchorElement>('[data-shadow-badge="branch_verdict"]')!
  const stockLink = host.querySelector<HTMLAnchorElement>('[data-shadow-badge="core_expectation"]')!
  expect(mindsetLink).toBeTruthy()
  expect(branchLink).toBeTruthy()
  expect(stockLink).toBeTruthy()
  expect(mindsetLink.getAttribute('href')).toBe('/review?date=2026-11-02&stage=index_style')
  expect(mindsetLink.textContent).toContain('AI 护盘失真防御占优')
  expect(branchLink.getAttribute('href')).toBe('/review?date=2026-11-02&stage=branch_verdict')
  expect(branchLink.textContent).toContain('AI 主线证伪降级轮动')
  expect(branchLink.textContent).toContain('过期')
  expect(stockLink.getAttribute('href')).toBe('/review?date=2026-11-02&stage=core_expectation')
  expect(stockLink.textContent).toContain('AI 绕异动次日滞涨')

  // 支持按 sector_name 回退匹配分支徽章，且正向卡位 stock_badge 渲染正向色
  mocks.recapSummary.mockResolvedValue({
    status: 'ok',
    date: '2026-11-02',
    mindset_badge: null,
    branch_badges: {
      [report.branches![0].name]: {
        tag: '真主线扩张',
        reason: '中位承接强',
        tone: 'positive',
        sector_id: branchId,
        sector_name: report.branches![0].name,
        stage: 'branch_verdict',
        stale_upstream: false,
      },
    },
    stock_badges: {
      [symbol]: {
        tag: '弱转强卡位',
        reason: '主动卡位封板',
        tone: 'positive',
        polarity: 'positive_karwei',
        stage: 'core_expectation',
        stale_upstream: false,
      },
    },
  })
  await act(async () => root.render(null))
  client.clear()
  await render()
  const posBranch = host.querySelector<HTMLAnchorElement>('[data-shadow-badge="branch_verdict"]')!
  const posStock = host.querySelector<HTMLAnchorElement>('[data-shadow-badge="core_expectation"]')!
  expect(posBranch.textContent).toContain('AI 真主线扩张')
  expect(posStock.textContent).toContain('AI 弱转强卡位')
  expect(posStock.className).toContain('emerald')
})

it('观察详情正确展示分钟均价站稳率与新增预期差变量（并兼容旧阳额占比）', async () => {
  const report = newFixture(2)
  report.records[0].observation.attack = {
    grade: 'A1',
    position: 'breakout',
    checks: { amount_ratio: 'pass', residency: 'pass', minute: 'pass' },
    minute_coverage: { bars: 240, coverage: 1, vwap_hold_ratio: 0.785, volume_ratio_5m: 2.65 },
  }
  report.records[0].observation.values = {
    ...report.records[0].observation.values,
    effective_identity_score: 76.5,
    beta_pos: 0.42,
    beta_neg: 1.38,
    bypass_stalled: true,
    asymmetric_weakness: false,
  }
  report.records[1].observation.attack = {
    grade: 'A2',
    position: 'breakout',
    checks: { amount_ratio: 'pass', residency: 'edge', minute: 'pass' },
    minute_coverage: { bars: 240, coverage: 1, positive_amount_ratio: 0.61 },
  }
  mocks.get.mockResolvedValue(report)
  await render()

  const detailButtons = [...host.querySelectorAll('button')].filter(b => b.textContent === '查看详情')
  await act(async () => detailButtons[0].click()); await settle()
  const dialogText = document.querySelector('[role="dialog"]')?.textContent ?? ''
  expect(dialogText).toContain('均价站稳 78.5%')
  expect(dialogText).toContain('5m量比 2.65倍')
  expect(dialogText).toContain('广义辨识度')
  expect(dialogText).toContain('76.5分')
  expect(dialogText).toContain('顺风弹性(Beta+)')
  expect(dialogText).toContain('0.42')
  expect(dialogText).toContain('逆风弹性(Beta-)')
  expect(dialogText).toContain('1.38')
  expect(dialogText).toContain('绕异动次日滞涨')
  expect(dialogText).toContain('只跟跌不跟涨')

  await click('关闭详情')
  await act(async () => detailButtons[1].click()); await settle()
  expect(document.querySelector('[role="dialog"]')?.textContent).toContain('阳额占比 61.0%')
})

it('当日存在旧口径或不可读归档时允许管理员触发 force=true 覆盖生成', async () => {
  mocks.status.mockResolvedValue({
    date: '2026-11-03',
    status: 'failed',
    reason: '该日已发布，定稿口径不符或归档无法读取，保留原件',
    can_generate: true,
    needs_force_overwrite: true,
    latest_published_date: '2026-11-02',
  })
  mocks.get.mockResolvedValue({ ...fixture('v1'), date: '2026-11-02', trade_date: '2026-11-02' })
  mocks.rebuild.mockResolvedValue({ job_id: 'overwrite-job-1', status: 'generating' })

  await render('admin')
  expect(host.textContent).toContain('覆盖生成晚报')
  await click('覆盖生成晚报')
  expect(mocks.rebuild).toHaveBeenCalledWith('2026-11-03', true)

  // 现行口径归档损坏（status=missing）且处于当日可重生成窗口时，右上角允许重新生成
  mocks.rebuild.mockClear()
  mocks.status.mockResolvedValue({ date: '2026-11-03', status: 'published', can_regenerate: true })
  mocks.get.mockResolvedValue({ date: '2026-11-03', status: 'missing', reason: '该日晚报已定稿，归档文件暂不可读' })
  await act(async () => root.render(null))
  client.clear()
  await render('admin')
  expect(host.textContent).toContain('重新生成')
  await click('重新生成')
  await click('确认')
  expect(mocks.rebuild).toHaveBeenCalledWith('2026-11-03', true)
})

function consolidationItem(overrides: Partial<ConsolidationWatchItem> = {}): ConsolidationWatchItem {
  return {
    symbol: '300508.SZ',
    name: '维宏股份',
    board: 'chinext',
    anchor_date: '2026-12-16',
    first_signal_date: '2026-12-21',
    sessions_since_anchor: 5,
    is_new: false,
    state: 'watch',
    grade: 'strong',
    held_ma5: true,
    anchor_return: 0.2,
    close: 57.01,
    raw_close: 57.01,
    change_pct: 0.0119,
    ma5: 55.96,
    bull_bear_line: 52.6434,
    prior_upper_close: 57.1,
    distance_to_upper_close: 57.01 / 57.1 - 1,
    range_pct: 0.047706,
    volume_vs_anchor: 0.6791,
    breakout_volume_ratio: null,
    anchor_body_mid: 50.98,
    primary_branch: null,
    selected_pool: null,
    financial_risk: null,
    abnormal_move: null,
    risks: [],
    ...overrides,
  }
}

it('五池为空时仍独立展示强势整理观察区，含突破单列、观察依据文案与无交易预案', async () => {
  const report = fixture()
  report.date = report.trade_date = '2026-12-23'
  report.selected = []
  report.statistics.selected_count = 0
  report.statistics.zero_selection_reasons = ['当日无五池入选股']
  report.consolidation_watch = {
    rule_version: 'consolidation-v1',
    summary: {
      total_count: 3,
      watch_count: 2,
      breakout_count: 1,
      new_count: 1,
      overlap_count: 0,
    },
    items: [
      consolidationItem({
        symbol: '300750.SZ',
        name: '突破样例',
        state: 'breakout',
        grade: null,
        sessions_since_anchor: 6,
        close: 64.0,
        raw_close: 64.0,
        prior_upper_close: 57.1,
        distance_to_upper_close: 64.0 / 57.1 - 1,
        volume_vs_anchor: 0.87,
        breakout_volume_ratio: 1.32,
        primary_branch: { id: 'b1', name: '智能制造', rank: 1, score: 88, is_persistent: true },
      }),
      consolidationItem(),
      consolidationItem({
        symbol: '600519.SH',
        name: '待核验样例',
        board: 'main',
        first_signal_date: '2026-12-23',
        is_new: true,
        sessions_since_anchor: 3,
        grade: null,
        held_ma5: null,
        ma5: null,
        anchor_return: 0.085,
        risks: ['财务风险待核验', 'MA5 缺失，强度待核验'],
      }),
    ],
  }
  mocks.get.mockResolvedValue(report)
  await render()

  expect(host.textContent).toContain('本期观察 0 只')
  expect(host.textContent).toContain('暂无符合条件的观察股票')
  const section = host.querySelector('[data-consolidation-watch]')!
  expect(section).toBeTruthy()
  expect(section.textContent).toContain('强势整理观察（P 池）')
  expect(section.textContent).toContain('仅观察形态，不生成交易预案')
  expect(section.textContent).toContain('共 3 只')
  expect(section.textContent).toContain('突破 1')
  expect(section.textContent).toContain('观察 2')
  expect(section.textContent).toContain('新增 1')
  // 突破单列分组置顶，观察分组在后
  const breakoutGroup = section.querySelector('[aria-label="放量突破"]')!
  const watchGroup = section.querySelector('[aria-label="强势整理观察列表"]')!
  expect(breakoutGroup.querySelectorAll('[data-consolidation-stock]')).toHaveLength(1)
  expect(breakoutGroup.textContent).toContain('突破样例 · 启动后第 6 天 · 放量突破 · 突破量比 1.32倍 · 前收盘上沿 57.10（+12.08%）')
  expect(breakoutGroup.textContent).toContain('主线：智能制造')
  expect(watchGroup.querySelectorAll('[data-consolidation-stock]')).toHaveLength(2)
  expect(watchGroup.textContent).toContain(
    '维宏股份 · 强势横盘第 5 天 · 启动日 +20.00% · 收盘区间宽 4.77% · 成交量为启动日 68% · 连续守住 MA5 · 距前收盘上沿 0.16%',
  )
  expect(watchGroup.textContent).toContain('横盘待核验第 3 天')
  expect(watchGroup.textContent).toContain('财务风险待核验')
  // 严禁出现次日预案或交易执行入口
  for (const forbidden of ['参考买点', '止损', '次日预案', '竞价', '模拟盘', '托管']) {
    expect(section.textContent).not.toContain(forbidden)
  }
  // 点击 P 池股票名可打开行情预览弹窗
  const stockBtn = section.querySelector<HTMLButtonElement>('[data-consolidation-stock="300508.SZ"] button')!
  await act(async () => stockBtn.click())
  await settle()
  expect(document.querySelector('[role="dialog"]')?.textContent).toContain('当前行情 300508.SZ')
})

it('同股已入 W 池时只在 W 池行附形态标签，独立区不重复展示并标注重合数', async () => {
  const report = newFixture(1)
  report.records[0].symbol = '300508.SZ'
  report.records[0].name = '维宏股份'
  report.records[0].observation.pool = { id: 'W', reason: '创业板首板洗盘', reason_code: 'gem_washout' }
  report.selected = ['300508.SZ']
  report.consolidation_watch = {
    rule_version: 'consolidation-v1',
    summary: {
      total_count: 2,
      watch_count: 2,
      breakout_count: 0,
      new_count: 1,
      overlap_count: 1,
    },
    items: [
      consolidationItem({ symbol: '300508.SZ', name: '维宏股份', selected_pool: 'W' }),
      consolidationItem({
        symbol: '600036.SH',
        name: '独立观察股',
        board: 'main',
        grade: 'normal',
        held_ma5: false,
        selected_pool: null,
        abnormal_move: {
          status: 'edge',
          rule_version: 'abnormal-rule-v1',
          benchmark: '000002.SH',
          as_of: report.trade_date,
          is_intraday_estimate: false,
          max_closeness: 0.92,
          windows: { '3d': { value: 0.185, threshold: 0.2, closeness: 0.92, span: 3 } },
          turnover_status: 'available',
          key_monitoring: null,
          recent_events: [],
        },
      }),
    ],
  }
  mocks.get.mockResolvedValue(report)
  await render()

  // W 池原行显示重合形态标签
  const wSection = host.querySelector('[aria-label="W 创业板洗盘"]')!
  expect(wSection.querySelector('[data-consolidation-overlap="300508.SZ"]')?.textContent).toBe('强势横盘第 5 天')
  // 独立 P 池观察区不重复展示 300508.SZ，仅展示独立项且显示重合数
  const pSection = host.querySelector('[data-consolidation-watch]')!
  expect(pSection.querySelector('[data-consolidation-stock="300508.SZ"]')).toBeNull()
  expect(pSection.querySelector('[data-consolidation-stock="600036.SH"]')).not.toBeNull()
  expect(pSection.textContent).toContain('另 1 只已入五池并在上表标注')
  expect(pSection.textContent).toContain('正常横盘第 5 天')
  expect(pSection.textContent).toContain('异动边缘')
})

it('禁止开仓时仍展示 P 池观察区且不展示交易预案', async () => {
  const report = fixture()
  report.selected = []
  report.regime_route = {
    tier: 'freeze',
    reason: '冰点防线禁止开仓',
    no_open: true,
    phase: 'decline',
    state: 'weak',
    sentiment_state: 'cold',
    pools: { A: [], B: [], C: true },
    a_min_grade: 'A1',
  }
  report.consolidation_watch = {
    rule_version: 'consolidation-v1',
    summary: { total_count: 1, watch_count: 1, breakout_count: 0, new_count: 0, overlap_count: 0 },
    items: [consolidationItem()],
  }
  mocks.get.mockResolvedValue(report)
  await render()

  expect(host.textContent).toContain('冰点防线禁止开仓')
  const pSection = host.querySelector('[data-consolidation-watch]')!
  expect(pSection).toBeTruthy()
  expect(pSection.querySelector('[data-consolidation-stock="300508.SZ"]')).not.toBeNull()
  expect(pSection.textContent).toContain('仅观察形态，不生成交易预案')
  for (const forbidden of ['参考买点', '止损', '次日预案', '竞价', '模拟盘', '托管']) {
    expect(pSection.textContent).not.toContain(forbidden)
  }
})

it('历史旧报告缺 consolidation_watch 时正常渲染，items 为空时展示当日无命中，切日不沿用上日数据', async () => {
  const dayWithWatch = fixture('v1')
  dayWithWatch.date = dayWithWatch.trade_date = '2026-12-23'
  dayWithWatch.consolidation_watch = {
    rule_version: 'consolidation-v1',
    summary: { total_count: 1, watch_count: 1, breakout_count: 0, new_count: 0, overlap_count: 0 },
    items: [consolidationItem()],
  }
  const dayEmptyWatch = fixture('v1')
  dayEmptyWatch.date = dayEmptyWatch.trade_date = '2026-12-22'
  dayEmptyWatch.consolidation_watch = {
    rule_version: 'consolidation-v1',
    summary: { total_count: 0, watch_count: 0, breakout_count: 0, new_count: 0, overlap_count: 0 },
    items: [],
  }
  const legacyDay = fixture('v1')
  legacyDay.date = legacyDay.trade_date = '2026-12-21'
  // 历史旧报告不带 consolidation_watch 字段

  mocks.status.mockImplementation(async (date: string) => ({ date: date || '2026-12-23', status: 'published' }))
  mocks.get.mockImplementation(async (date: string) => {
    if (date === '2026-12-22') return dayEmptyWatch
    if (date === '2026-12-21') return legacyDay
    return dayWithWatch
  })

  await render()
  expect(host.querySelector('[data-consolidation-stock="300508.SZ"]')).not.toBeNull()

  // 切到空命中日：不沿用上日的维宏股份，明确展示当日无命中
  await change('报告日期', '2026-12-22')
  expect(host.querySelector('[data-consolidation-stock="300508.SZ"]')).toBeNull()
  expect(host.querySelector('[data-consolidation-watch]')?.textContent).toContain('当日无命中强势整理形态股票')

  // 切到历史旧报告：不渲染 P 池区域且无异常
  await change('报告日期', '2026-12-21')
  expect(host.querySelector('[data-consolidation-watch]')).toBeNull()
  expect(host.textContent).toContain('样例股份')
})

it('默认无 ?date 时并行请求 status 与 report，回填具体日期缓存且不重复请求；状态领先时以采集状态为准', async () => {
  let resolveStatus!: (value: unknown) => void
  let resolveReport!: (value: unknown) => void
  mocks.personal.mockResolvedValue({ user_id: 'test', date: '2026-11-02', version: 'v1', ready: true, records: [] })
  mocks.status.mockImplementation(() => new Promise(resolve => { resolveStatus = resolve }))
  mocks.get.mockImplementation((date: string) => {
    if (!date) return new Promise(resolve => { resolveReport = resolve })
    const r = fixture('v2')
    r.date = r.trade_date = date
    r.records[0].name = '新发布日股票'
    return Promise.resolve(r)
  })

  await act(async () => root.render(
    <AuthContext.Provider value={{ id: 'test', role: 'guest' } as User}>
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={['/evening-report']}><EveningReport /></MemoryRouter>
      </QueryClientProvider>
    </AuthContext.Provider>,
  ))
  await settle()

  // status 尚未返回时，eveningReport('') 已并行发出
  expect(mocks.status).toHaveBeenCalledTimes(1)
  expect(mocks.get).toHaveBeenCalledTimes(1)
  expect(mocks.get).toHaveBeenCalledWith('', '', expect.any(AbortSignal))

  // report 先返回 2026-11-02，立即回填具体日期缓存
  const prevReport = fixture('v1')
  await act(async () => resolveReport(prevReport))
  await settle()
  expect(client.getQueryData(QK.eveningReport('2026-11-02', ''))).toEqual(prevReport)
  expect(host.textContent).toContain('样例股份')

  // status 同日返回 -> 不触发重复 eveningReport('2026-11-02') 请求
  await act(async () => resolveStatus({ date: '2026-11-02', status: 'published' }))
  await settle()
  expect(mocks.get).toHaveBeenCalledTimes(1)

  // 发布边界竞态：status 返回更新日期 2026-11-03 已发布时，以 status 为准补拉 2026-11-03
  await act(async () => {
    client.setQueryData(QK.eveningReportStatus(), { date: '2026-11-03', status: 'published' })
  })
  await settle(); await settle()
  expect(mocks.get).toHaveBeenCalledWith('2026-11-03', '', expect.any(AbortSignal))
  expect(host.textContent).toContain('新发布日股票')
})

it('同日默认报告返回 waiting 后状态转为 published 时，自动补拉该日定稿并展示正文', async () => {
  mocks.personal.mockResolvedValue({ user_id: 'test', date: '2026-11-03', version: 'v2', ready: true, records: [] })
  mocks.status.mockResolvedValue({ date: '2026-11-03', status: 'waiting', reason: '等待正式收盘数据' })
  mocks.get.mockImplementation(async (date: string) => {
    if (!date) return { date: '2026-11-03', status: 'waiting', reason: '等待正式收盘数据' }
    const report = fixture('v2')
    report.date = report.trade_date = date
    report.records[0].name = '同日发布定稿股'
    return report
  })

  await render()
  expect(host.textContent).toContain('2026-11-03 · 等待数据')
  expect(mocks.get).toHaveBeenCalledTimes(1)
  expect(mocks.get).toHaveBeenCalledWith('', '', expect.any(AbortSignal))

  // 同日状态轮询从 waiting 转为 published：defaultReport 仍是同日 waiting，不能跳过 datedReport
  await act(async () => {
    client.setQueryData(QK.eveningReportStatus(), { date: '2026-11-03', status: 'published' })
  })
  await settle(); await settle()
  expect(mocks.get).toHaveBeenCalledWith('2026-11-03', '', expect.any(AbortSignal))
  expect(host.textContent).toContain('同日发布定稿股')
})

it('路径A：跨日发布刷新中及失败时不得把昨日晚报正文或空已发布卡片串用到新日', async () => {
  const prevReport = fixture('v1')
  prevReport.date = prevReport.trade_date = '2026-11-02'
  prevReport.records[0].name = '昨日定稿股'

  let rejectRefresh!: (err: Error) => void
  let defaultCalls = 0
  mocks.personal.mockResolvedValue({ user_id: 'test', date: '2026-11-02', version: 'v1', ready: true, records: [] })
  mocks.status
    .mockResolvedValueOnce({ date: '2026-11-03', status: 'waiting', latest_published_date: '2026-11-02' })
    .mockResolvedValueOnce({ date: '2026-11-03', status: 'published', can_regenerate: true })
  mocks.get.mockImplementation((date: string) => {
    if (!date) {
      defaultCalls += 1
      if (defaultCalls === 1) return Promise.resolve(prevReport)
      return new Promise((_resolve, reject) => { rejectRefresh = reject })
    }
    return Promise.reject(new Error('不应重复请求 datedReport'))
  })

  await render('admin')
  expect(host.textContent).toContain('昨日定稿股')

  // 点击刷新：status 先返回 2026-11-03 published，defaultReport 仍在请求中
  await click('刷新')
  expect(host.textContent).toContain('正在读取 2026-11-03 晚报观察名单')
  expect(host.textContent).not.toContain('昨日定稿股')
  expect(host.textContent).not.toContain('2026-11-03 · 已发布')
  expect(host.textContent).not.toContain('重新生成')

  // defaultReport 请求失败：展示错误提示，不串用昨日正文，不重复触发 datedReport，也不渲染空“已发布”卡
  await act(async () => rejectRefresh(new Error('网络超时')))
  await settle()
  expect(host.textContent).toContain('读取失败：网络超时')
  expect(host.textContent).not.toContain('昨日定稿股')
  expect(host.textContent).not.toContain('2026-11-03 · 已发布')
  expect(mocks.get).toHaveBeenCalledTimes(2)
  expect(mocks.get).not.toHaveBeenCalledWith('2026-11-03', '', expect.any(AbortSignal))
})

it('路径B：同日 waiting 转 published 经 datedReport 展示后，刷新中与失败均保留已加载正文不闪没', async () => {
  const todayReport = fixture('v2')
  todayReport.date = todayReport.trade_date = '2026-11-03'
  todayReport.records[0].name = '同日正式定稿股'

  let rejectRefresh!: (err: Error) => void
  let defaultCalls = 0
  mocks.personal.mockResolvedValue({ user_id: 'test', date: '2026-11-03', version: 'v2', ready: true, records: [] })
  mocks.status
    .mockResolvedValueOnce({ date: '2026-11-03', status: 'waiting', reason: '等待正式收盘数据' })
    .mockResolvedValue({ date: '2026-11-03', status: 'published' })
  mocks.get.mockImplementation((date: string) => {
    if (!date) {
      defaultCalls += 1
      if (defaultCalls === 1) return Promise.resolve({ date: '2026-11-03', status: 'waiting', reason: '等待正式收盘数据' })
      return new Promise((_resolve, reject) => { rejectRefresh = reject })
    }
    return Promise.resolve(todayReport)
  })

  await render()
  expect(host.textContent).toContain('2026-11-03 · 等待数据')

  await act(async () => {
    client.setQueryData(QK.eveningReportStatus(), { date: '2026-11-03', status: 'published' })
  })
  await settle(); await settle()
  expect(host.textContent).toContain('同日正式定稿股')

  // 点击刷新：defaultReport 仍持有旧 waiting 且 isFetching=true，正文不得卸载或退化为等待/空白状态卡
  await click('刷新')
  expect(host.textContent).toContain('同日正式定稿股')
  expect(host.textContent).not.toContain('2026-11-03 · 已发布')

  // 刷新失败后仍保留有效正文，并提示错误
  await act(async () => rejectRefresh(new Error('归档刷新失败')))
  await settle()
  expect(host.textContent).toContain('读取失败：归档刷新失败')
  expect(host.textContent).toContain('同日正式定稿股')
})

it('路径C：盘前加载昨日定稿后经轮询切换至今日定稿，刷新中与失败不得倒退回昨日定稿', async () => {
  const prevReport = fixture('v1')
  prevReport.date = prevReport.trade_date = '2026-11-02'
  prevReport.records[0].name = '昨日旧定稿股'
  const todayReport = fixture('v2')
  todayReport.date = todayReport.trade_date = '2026-11-03'
  todayReport.records[0].name = '今日新定稿股'

  let resolveRefresh!: (value: unknown) => void
  let defaultCalls = 0
  mocks.personal.mockResolvedValue({ user_id: 'test', date: '2026-11-03', version: 'v2', ready: true, records: [] })
  mocks.status
    .mockResolvedValueOnce({ date: '2026-11-03', status: 'waiting', latest_published_date: '2026-11-02' })
    .mockResolvedValue({ date: '2026-11-03', status: 'published' })
  mocks.get.mockImplementation((date: string) => {
    if (!date) {
      defaultCalls += 1
      if (defaultCalls === 1) return Promise.resolve(prevReport)
      return new Promise(resolve => { resolveRefresh = resolve })
    }
    return Promise.resolve(todayReport)
  })

  await render()
  expect(host.textContent).toContain('昨日旧定稿股')

  // 轮询切今日已发布，经 datedReport 渲染今日定稿
  await act(async () => {
    client.setQueryData(QK.eveningReportStatus(), { date: '2026-11-03', status: 'published' })
  })
  await settle(); await settle()
  expect(host.textContent).toContain('今日新定稿股')
  expect(host.textContent).not.toContain('昨日旧定稿股')

  // 点击刷新：defaultReport 重新拉取期间绝不倒退回昨日定稿
  await click('刷新')
  expect(host.textContent).toContain('今日新定稿股')
  expect(host.textContent).not.toContain('昨日旧定稿股')

  await act(async () => resolveRefresh(todayReport))
  await settle()
  expect(host.textContent).toContain('今日新定稿股')
  expect(host.textContent).not.toContain('昨日旧定稿股')
})
