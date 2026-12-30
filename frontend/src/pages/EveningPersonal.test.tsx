// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { EveningPersonalHistory, EveningPersonalRecord, User } from '@/lib/api'
import { AuthContext } from '@/lib/auth'
import { QK } from '@/lib/queryKeys'
import { EveningHistory } from './EveningHistory'
import { EveningFeedbackOverview } from './EveningFeedbackOverview'

const mocks = vi.hoisted(() => ({ history: vi.fn(), backtest: vi.fn() }))
vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), api: { eveningBacktest: mocks.backtest, eveningHistory: mocks.history } }))
let root: Root, host: HTMLDivElement, client: QueryClient
let history: EveningPersonalHistory
const record = (day: string, version: string): EveningPersonalRecord => ({ id: `${version}:000001.SZ`, day, version, report_kind: 'original', month: '2026-11', symbol: '000001.SZ', name: '历史股票', episode_id: 'episode-one', observation: null,
  started_at: '2026-11-02', last_seen: '2026-11-03', ended_at: null, first_reference: 'v1:000001.SZ', historical: false,
  performance: {
    '1': { window: 1, target_date: '2026-11-03', as_of: '2026-11-03', return: .1, status: 'evaluated', reason: null, trading_constraints: ['目标日涨停，价格表现不代表可成交'], data_version: 'v1' },
    '3': { window: 3, target_date: '2026-11-05', as_of: '2026-11-05', return: null, status: 'unavailable', reason: '目标日停牌', trading_constraints: [], data_version: 'v1' },
    '5': { window: 5, target_date: '2026-11-09', as_of: '2026-11-05', return: null, status: 'not_due', reason: '目标交易日未到', trading_constraints: [], data_version: 'v1' },
  } })
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  host = document.createElement('div'); document.body.append(host); root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: Infinity } } })
  history = { user_id: 'a', records: [record('2026-11-03', 'v2'), record('2026-11-02', 'v1')] }
  mocks.backtest.mockReset().mockResolvedValue({ pool: 'live', reports: 1, sessions: 2, samples: [], groups: [] })
  mocks.history.mockReset().mockImplementation(async () => history)
})
afterEach(async () => { await act(async () => root.unmount()); client.clear(); host.remove() })
async function settle() { await act(async () => { await new Promise(resolve => setTimeout(resolve, 25)) }) }
async function render(page: 'history' | 'overview' = 'history', userId = 'a') {
  await act(async () => root.render(<AuthContext.Provider value={{ id: userId, role: 'guest' } as User}><QueryClientProvider client={client}><MemoryRouter>{page === 'history' ? <EveningHistory /> : <EveningFeedbackOverview />}</MemoryRouter></QueryClientProvider></AuthContext.Provider>))
  await settle(); await settle()
}
async function click(text: string) { const button = [...host.querySelectorAll('button')].find(button => button.textContent === text)!; expect(button).toBeTruthy(); await act(async () => button.click()); await settle() }

it('历史保留原报告链接、到期窗口状态与跟踪过程，且不再渲染我的记录列', async () => {
  await render()
  expect(host.querySelectorAll('[data-history-stock]')).toHaveLength(2)
  expect(host.textContent).toContain('+10.00%')
  expect(host.textContent).toContain('不可评价')
  expect(host.textContent).toContain('未到期')
  expect(host.textContent).not.toContain('我的记录')
  expect(host.querySelector('[aria-label="星标"]')).toBeNull()
  expect(host.querySelector('[aria-label="盈亏"]')).toBeNull()
  expect(host.querySelector('a[href="/evening-report?date=2026-11-02&version=v1"]')).not.toBeNull()
  await click('查看跟踪过程')
  expect(host.textContent).toContain('本月同一过程的记录')
  expect(host.textContent).toContain('首次推荐锚点')
  expect(host.textContent).toContain('目标日涨停，价格表现不代表可成交')
  expect(host.textContent).toContain('题材未记录')
})

it('回测页不再渲染观察表现概览与星标盈亏卡片', async () => {
  await render('overview')
  expect(host.querySelector('[aria-label="晚报回测工作台"]')).not.toBeNull()
  expect(host.querySelector('[aria-label="审美反馈"]')).toBeNull()
  expect(host.querySelector('[aria-label="自报盈亏"]')).toBeNull()
  expect(host.querySelector('[aria-label="客观观察表现"]')).toBeNull()
})

it('观察历史按归档决定展示题材内名次和名额，名次随对应记录一起排序', async () => {
  const [current, other] = history.records
  current.observation = { board: 'main', values: {}, pool: { id: 'B', reason: '首波回踩到位', reason_code: 'dip_full' } }
  const obs = current.observation
  obs.primary_branch = { id: 'branch', name: '分支', rank: 1, score: 50, is_persistent: true }
  obs.niche = { id: 'relay', label: '接力', rank: 2, evidence: {} }
  obs.quota = { decision: 'selected', slot_limit: 2, branch_limit: 5 }
  other.observation = { ...obs, niche: { ...obs.niche, rank: 1 } }
  await render()
  const ranks = () => [...host.querySelectorAll('tbody tr')].map(row => row.textContent?.match(/接力第\d+名 · 槽位\d+只/)?.[0])
  expect(ranks()).toEqual(['接力第2名 · 槽位2只', '接力第1名 · 槽位2只'])
  await act(async () => host.querySelector<HTMLElement>('th[aria-sort]')!.click())
  expect(ranks()).toEqual(['接力第1名 · 槽位2只', '接力第2名 · 槽位2只'])
})

it('端点完成后才补齐期间路径时分别展示两次评价日期', async () => {
  history.records[0].performance['3'] = {
    ...history.records[0].performance['3'], status: 'evaluated', return: .02, reason: null, as_of: '2026-11-12',
    path: { status: 'evaluated', as_of: '2026-11-13', max_favorable_return: .04, max_adverse_return: -.03,
      valid_count: 3, expected_count: 3, missing_count: 0, suspended_count: 0 },
  }
  await render()
  await click('查看跟踪过程')
  expect(host.textContent).toContain('端点收益截至 2026-11-12')
  expect(host.textContent).toContain('期间路径截至 2026-11-13')
})

it('历史表格和详情显示已到期但尚待回看', async () => {
  history.records[0].performance['3'] = { ...history.records[0].performance['3'], status: 'overdue_pending_review', reason: '最近评价截至 2026-11-04' }
  await render()
  expect(host.textContent).toContain('已到期，待回看')
  await click('查看跟踪过程')
  expect(host.textContent?.match(/已到期，待回看/g)).toHaveLength(2)
})

it('打开历史过程详情会替换仍在进行的盘前请求', async () => {
  const close = Date.parse('2026-11-09T15:00:00+08:00')
  const clock = vi.spyOn(Date, 'now').mockReturnValue(close - 2_000)
  let previousRequest: { signal: AbortSignal; finish: () => void } | undefined
  mocks.history.mockImplementation((_month: string, signal: AbortSignal) => {
    const status = Date.now() >= close ? 'overdue_pending_review' : 'not_due'
    const response = { ...history, records: history.records.map(row => ({ ...row, performance: {
      ...row.performance, '5': { ...row.performance['5'], status },
    } })) }
    if (mocks.history.mock.calls.length !== 2) return Promise.resolve(response)
    return new Promise(resolve => { previousRequest = { signal, finish: () => resolve(response) } })
  })
  try {
    await render()
    await act(async () => { void client.invalidateQueries({ queryKey: QK.eveningHistory('a', mocks.history.mock.calls[0][0]) }) })
    await settle()
    expect(previousRequest).toBeDefined()
    clock.mockReturnValue(close + 1_000)
    await click('查看跟踪过程')
    expect(mocks.history).toHaveBeenCalledTimes(3)
    expect(previousRequest!.signal.aborted).toBe(true)
    await act(async () => previousRequest!.finish())
    await settle()
    expect(host.querySelector('[aria-label="历史股票跟踪过程"]')?.textContent).toContain('已到期，待回看')
  } finally {
    clock.mockRestore()
  }
})

it('收盘后重新打开 history 会刷新仍在新鲜期的盘前缓存', async () => {
  const clock = vi.spyOn(Date, 'now').mockReturnValue(Date.parse('2026-11-09T14:59:58+08:00'))
  const options = client.getDefaultOptions()
  client.setDefaultOptions({ ...options, queries: { ...options.queries, staleTime: 5_000 } })
  try {
    await render('history')
    expect(mocks.history).toHaveBeenCalledTimes(1)
    await act(async () => root.render(null))
    clock.mockReturnValue(Date.parse('2026-11-09T15:00:01+08:00'))
    history = { ...history, records: history.records.map(row => ({ ...row, performance: {
      ...row.performance, '5': { ...row.performance['5'], status: 'overdue_pending_review' },
    } })) }
    await render('history')
    expect(mocks.history).toHaveBeenCalledTimes(2)
    expect(host.textContent).toContain('已到期，待回看')
  } finally {
    clock.mockRestore()
  }
})

it('切换账号读取独立查询，准备期间不显示前账号历史', async () => {
  await render()
  const firstMonth = mocks.history.mock.calls[0][0]
  expect(client.getQueryData(QK.eveningHistory('a', firstMonth))).toBeTruthy()
  let complete!: (value: EveningPersonalHistory) => void
  mocks.history.mockImplementationOnce(() => new Promise(resolve => { complete = resolve }))
  await render('history', 'b')
  expect(host.textContent).not.toContain('历史股票')
  await act(async () => complete({ user_id: 'b', records: [] })); await settle()
  expect(host.textContent).toContain('本月暂无观察记录')
  expect(client.getQueryData(QK.eveningHistory('a', firstMonth))).toBeTruthy()
  expect(client.getQueryData(QK.eveningHistory('b', firstMonth))).toEqual({ user_id: 'b', records: [] })
})

it('工作台切换沙盒和买入支撑，不含事前星标维度', async () => {
  await render('overview')
  async function select(label: string, value: string) {
    const input = [...host.querySelectorAll('label')].find(el => el.textContent?.startsWith(label))?.querySelector('select')
    expect(input).toBeTruthy()
    await act(async () => { input!.value = value; input!.dispatchEvent(new Event('change', { bubbles: true })) })
    await settle()
  }
  expect(host.textContent).not.toContain('事前星标')
  await select('样本池', 'sandbox')
  expect(host.textContent).toContain('采用当前概念快照回看')
  expect(host.textContent).not.toContain('回放所选区间')
  await select('买入基准', 'support_touch')
  await select('D 日支撑', 'bull_bear_line')
  expect(mocks.backtest.mock.calls.at(-1)?.[0]).toMatchObject({ pool: 'sandbox', basis: 'support_touch', support: 'bull_bear_line', dimension: 'wave' })
})


it('覆盖不足日期单列于工作台，报告数和样本数保持为零', async () => {
  mocks.backtest.mockResolvedValue({ pool: 'sandbox', reports: 0, sessions: 1, samples: [], groups: [],
    diagnostics: [{ day: '2026-11-03', reason: '正式日线覆盖不足：应核对 4425 只，有行情或停牌证据 1 只' }] })
  await render('overview')
  expect(host.textContent).toContain('0 / 1 个交易日有报告 · 0 笔样本')
  expect(host.textContent).toContain('2026-11-03 · 正式日线覆盖不足')
})

it('逐笔池子按最终分池展示，同为 A2 的降级股保留 B 或 C', async () => {
  mocks.backtest.mockResolvedValue({ pool: 'live', reports: 1, sessions: 1, groups: [],
    samples: ['A', 'B', 'C'].map(track => ({ track, symbol: track, name: track, day: '2026-12-03',
      attack_grade: 'A2', entry: null, access: '可买', windows: [] })) })
  await render('overview')
  const rows = host.querySelectorAll('details tbody tr')
  expect([...rows].map(row => row.children[2].textContent)).toEqual(['A2', 'B', 'C'])
})

it('工作台传递 dip_entry、stop_slippage_bps、pit_only 并披露点时覆盖与跌停锁死未开板笔数', async () => {
  mocks.backtest.mockResolvedValue({
    pool: 'sandbox',
    notice: '沙盒',
    as_of: '2026-12-20',
    reports: 5,
    sessions: 5,
    concept_coverage: { exact_pit_days: 3, lagged_pit_days: 1, fallback_days: 1, first_pit_date: '2026-12-10' },
    diagnostics: [],
    groups: [{
      group: '上升 · 3浪',
      count: 2,
      touch: null,
      touch_count: 0,
      windows: [
        { n: 1, evaluated: 2, hit_count: 2, defense_count: 2, win: 0.5, hit: 0.5, loss: 0.5, broken: 0.5, median: -0.02, odds: 0.8, locked_limit_down_count: 1 },
      ],
    }],
    samples: [{
      day: '2026-12-15',
      symbol: '300001.SZ',
      name: '测试洗盘',
      group: '上升 · 3浪',
      track: 'W',
      entry_basis: 'tail_1430',
      entry: 10.5,
      entry_date: '2026-12-15',
      gap: null,
      access: '可买',
      status: '已成交',
      windows: [{ n: 1, date: '2026-12-16', status: '跌停锁死未开板', net: -0.2, hit: false, broken: true }],
    }],
  })
  await render('overview')

  // 默认参数包含 dip_entry / stop_slippage_bps / pit_only
  expect(mocks.backtest.mock.calls.at(-1)?.[0]).toMatchObject({
    dip_entry: 'intraday_dip_5m',
    stop_slippage_bps: '25',
    pit_only: 'false',
  })

  // 概念点时覆盖与跌停锁死未开板披露
  expect(host.querySelector('[data-concept-coverage]')?.textContent).toContain('当日精确 3 日')
  expect(host.querySelector('[data-concept-coverage]')?.textContent).toContain('历史滞后 1 日')
  expect(host.querySelector('[data-concept-coverage]')?.textContent).toContain('当前快照回退 1 日')
  expect(host.querySelector('[data-concept-coverage]')?.textContent).toContain('首个点时日 2026-12-10')
  expect(host.querySelector('[data-locked-limit-down]')?.textContent).toContain('跌停锁死未开板 1 笔')
  expect(host.textContent).toContain('14:30尾盘先手')

  // 切换低吸入场口径、修改滑点并勾选仅点时样本
  const dipSelect = [...host.querySelectorAll('label')].find(el => el.textContent?.startsWith('低吸池入场'))!.querySelector('select')!
  await act(async () => { dipSelect.value = 'tail_1430'; dipSelect.dispatchEvent(new Event('change', { bubbles: true })) })
  const slipInput = [...host.querySelectorAll('label')].find(el => el.textContent?.startsWith('止损滑点'))!.querySelector('input')!
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
  await act(async () => { setter.call(slipInput, '50'); slipInput.dispatchEvent(new Event('input', { bubbles: true })) })
  const pitCheckbox = [...host.querySelectorAll('label')].find(el => el.textContent?.includes('仅点时样本'))!.querySelector('input')!
  await act(async () => { pitCheckbox.click() })
  await settle()

  expect(mocks.backtest.mock.calls.at(-1)?.[0]).toMatchObject({
    dip_entry: 'tail_1430',
    stop_slippage_bps: '50',
    pit_only: 'true',
  })
})
