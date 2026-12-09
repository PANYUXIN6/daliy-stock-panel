// @vitest-environment jsdom
import { MemoryRouter } from 'react-router-dom'
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { LimitUpLadder } from './LimitUpLadder'
import { StrengthLadder } from '@/components/StrengthLadder'
import { QK, dataUpdateQueryPrefixes, SSE_INVALIDATE_PREFIXES } from '@/lib/queryKeys'
import type { HighBoardEmotionResult, LimitLadderResult, RegulatoryStanceResult, StrengthLadderResult } from '@/lib/api'

const mocks = vi.hoisted(() => ({
  strength: vi.fn(),
  limit: vi.fn(),
  emotion: vi.fn(),
  stance: vi.fn(),
  preview: vi.fn(),
}))
vi.mock('@/lib/api', () => ({
  api: {
    strengthLadder: mocks.strength,
    limitLadder: mocks.limit,
    highBoardEmotion: mocks.emotion,
    regulatoryStance: mocks.stance,
  },
}))
vi.mock('@/lib/useSharedQueries', () => ({ useCapabilityMatrix: () => ({ data: undefined }), usePreferences: () => ({ data: {} }) }))
vi.mock('@/components/StockPreviewDialog', () => ({ StockPreviewDialog: (props: unknown) => { mocks.preview(props); return null } }))
vi.mock('@/components/DimensionMembersDialog', () => ({ DimensionMembersDialog: () => null }))
vi.mock('@/components/DatePicker', () => ({ DatePicker: ({ value, onChange }: { value: string; onChange: (value: string) => void }) => <input aria-label="交易日期" type="date" value={value} onChange={event => onChange(event.target.value)} /> }))

const data: StrengthLadderResult = {
  as_of: '2026-10-22', total: 10, eligible: 9, counts: { near_high: 2, near_low: 1 }, warnings: ['一只股票历史不足'],
  tiers: [
    { level: 5, minimum: 0.25, maximum: null, count: 1, stocks: [{ symbol: '600000.SH', name: '新高股票', close: 13, change_pct: 0.02, momentum_20d: 0.3, vol_ratio_5d: 2, status: 'high' }] },
    { level: 4, minimum: 0.15, maximum: 0.25, count: 1, stocks: [{ symbol: '302001.SZ', name: '放量股票', close: 12, change_pct: 0.01, momentum_20d: 0.16, vol_ratio_5d: 1.5, status: 'volume' }] },
    { level: 3, minimum: 0.08, maximum: 0.15, count: 1, stocks: [{ symbol: '000001.SZ', name: '动量股票', close: 11, change_pct: -0.01, momentum_20d: 0.09, vol_ratio_5d: 1, status: 'momentum' }] },
  ],
}

const stanceSample: RegulatoryStanceResult = {
  as_of: '2026-12-07',
  window_days: 10,
  window_start: '2026-11-24',
  window_end: '2026-12-07',
  stance: 'tight',
  stance_label: '偏紧',
  insufficient_sample: false,
  stance_summary: '12-01 全筑股份 未触严异(10d偏离95.7%)停牌',
  stance_reasons: ['12-01 全筑股份 未触严异(10d偏离95.7%)停牌'],
  emotion_signal: {
    code: 'ebbing_warning',
    label: '退潮预警',
    summary: '监管偏紧叠加绕异动池溢价转负',
    max_boards_today: 4,
    peak_boards_3d: 5,
  },
  halt_checks: [{
    symbol: '603030.SH', name: '全筑股份', halt_date: '2026-12-01', pre_halt_date: '2026-11-30',
    kind: 'untriggered_halt', pre_halt_boards: 5, pre_halt_10d_dev: 0.957, pre_halt_closeness: 0.957,
    announcement_tag: '停牌核查', announcement_title: '停牌核查公告', is_matter_halt: false, is_active_halt: true,
  }],
  severe_tolerance: {
    total_events: 1, with_t1_count: 1, not_halted_count: 1, halted_count: 0,
    t1_avg_close_pct: -0.09, t1_promo_count: 0, t1_positive_count: 0, t1_limit_down_count: 1, samples: [],
  },
  pattern_premiums: {
    high_board_relay: { pool_count: 2, valid_count: 2, avg_open_pct: 0.01, avg_close_pct: -0.03, big_loss_rate: 0.5, limit_down_count: 1, promo_count: 0, samples: [] },
    dodge_abnormal: { pool_count: 1, valid_count: 1, avg_open_pct: 0.001, avg_close_pct: -0.1, big_loss_rate: 1, limit_down_count: 1, promo_count: 0, samples: [] },
    breakthrough: { pool_count: 0, valid_count: 0, avg_open_pct: null, avg_close_pct: null, big_loss_rate: null, limit_down_count: 0, promo_count: 0, samples: [] },
  },
  recent_5d_dodge_limit_downs: [],
}

const emotionSample: HighBoardEmotionResult = {
  as_of: '2026-12-07',
  is_intraday_estimate: false,
  counts: { severe: 1, ordinary: 1, approaching: 1, total: 3 },
  groups: [
    {
      id: 'severe', label: '严重异动', subtitle: '红线监控与特停区', count: 2,
      stocks: [{
        symbol: '603030.SH', name: '全筑股份', board: '主板', close: null, change_pct: null, boards: 5,
        tier: 'severe', sub_reason: '停牌核查', is_halted: true, high_risk_severe: true,
        halt_info: stanceSample.halt_checks[0],
        severe_closeness: 0.96, max_pos_closeness: 0.96, windows: {}, headroom: null,
        abnormal_badges: [{ code: 'halt_check', label: '停牌核查', tone: 'danger' }],
        primary_sector: null, secondary_sectors: [], is_independent: true, industry_l2: '建筑装饰',
      }, {
        symbol: '002001.SZ', name: '趋势龙', board: '主板', close: 32.5, change_pct: 0.1, boards: 3,
        tier: 'severe', sub_reason: '当日触发严重异动', triggered_rules: ['30d'], is_halted: false, high_risk_severe: true,
        severe_closeness: 1.03, max_pos_closeness: 1.03,
        windows: {
          '10d': { value: 0.72, threshold: 1.0, closeness: 0.72 },
          '30d': { value: 2.06, threshold: 2.0, closeness: 1.03 },
        },
        headroom: {
          mode: 'next_day', severe_cap_pct: 0.052, severe_trigger_price: 34.19,
          ordinary_cap_pct: 0.08, ordinary_trigger_price: 35.1,
          remaining_severe_from_last_pct: null, remaining_ordinary_from_last_pct: null,
          binding_window: '30d', limit_triggers_severe: true, limit_triggers_ordinary: true,
          same_dir_up: 1, same_dir_threshold: 4,
        },
        abnormal_badges: [{ code: 'breakthrough', label: '无惧异动破局', tone: 'danger' }],
        primary_sector: '算力', secondary_sectors: [], is_independent: false, industry_l2: '电子',
      }],
    },
    {
      id: 'ordinary', label: '异动', subtitle: '一般异动活跃博弈区', count: 1,
      stocks: [{
        symbol: '603232.SH', name: '格尔软件', board: '主板', close: 18.2, change_pct: 0.1, boards: 4,
        tier: 'ordinary', sub_reason: '10日同向 2/4', is_halted: false, high_risk_severe: true,
        severe_closeness: 0.808, max_pos_closeness: 0.808,
        windows: {
          '10d': { value: 0.808, threshold: 1.0, closeness: 0.808 },
          '30d': { value: 1.124, threshold: 2.0, closeness: 0.562 },
          same_dir_10d: { value: 2, threshold: 4, closeness: 0.5, up: 2, down: 0 },
        },
        headroom: {
          mode: 'next_day', severe_cap_pct: 0.0896, severe_trigger_price: 19.83,
          ordinary_cap_pct: 0.08, ordinary_trigger_price: 19.66,
          remaining_severe_from_last_pct: null, remaining_ordinary_from_last_pct: null,
          binding_window: '10d', limit_triggers_severe: true, limit_triggers_ordinary: true,
          same_dir_up: 2, same_dir_threshold: 4,
        },
        abnormal_badges: [{ code: 'next_day_warning', label: '明日触线预警', tone: 'warning', cap_pct: 0.0896, trigger_price: 19.83, binding_window: '10d' }],
        primary_sector: '量子科技', secondary_sectors: ['鸿蒙概念'], is_independent: false, industry_l2: '计算机-软件开发',
      }],
    },
    {
      id: 'approaching', label: '即将异动', subtitle: '首次触线预警区', count: 1,
      stocks: [{
        symbol: '300386.SZ', name: '飞天诚信', board: '创业板', close: 15.0, change_pct: 0.09, boards: 0,
        tier: 'approaching', sub_reason: '偏离接近度 ≥ 70%', is_halted: false, high_risk_severe: false,
        severe_closeness: 0.3, max_pos_closeness: 0.95,
        windows: {
          '3d': { value: 0.287, threshold: 0.3, closeness: 0.956 },
          '10d': { value: 0.312, threshold: 1.0, closeness: 0.312 },
          '30d': { value: 0.42, threshold: 2.0, closeness: 0.21 },
        },
        headroom: {
          mode: 'next_day', severe_cap_pct: 0.65, severe_trigger_price: 24.75,
          ordinary_cap_pct: 0.015, ordinary_trigger_price: 15.23,
          remaining_severe_from_last_pct: null, remaining_ordinary_from_last_pct: null,
          binding_window: '10d', limit_triggers_severe: false, limit_triggers_ordinary: true,
          same_dir_up: 0, same_dir_threshold: 3,
        },
        abnormal_badges: [],
        primary_sector: '量子科技', secondary_sectors: [], is_independent: false, industry_l2: '计算机-软件开发',
      }],
    },
  ],
}

const ladderSample: LimitLadderResult = {
  as_of: '2026-12-07',
  counts: { up: 2, down: 0 },
  tiers: [
    {
      boards: 4, count: 1,
      stocks: [{
        symbol: '603232.SH', name: '格尔软件', close: 18.2, change_pct: 0.1, boards: 4,
        consecutive_limit_ups: 4, status: 'limit_up',
        primary_sector: '量子科技', secondary_sectors: ['鸿蒙概念'], is_independent: false, industry_l2: '计算机-软件开发',
        abnormal_badges: [{ code: 'next_day_warning', label: '明日触线预警', tone: 'warning', cap_pct: 0.0896, trigger_price: 19.83, binding_window: '10d' }],
        abnormal_windows: {
          '10d': { value: 0.808, threshold: 1.0, closeness: 0.808 },
          '30d': { value: 1.124, threshold: 2.0, closeness: 0.562 },
        },
      }],
    },
    {
      boards: 1, count: 1,
      stocks: [{
        symbol: '000536.SZ', name: '华映科技', close: 5.5, change_pct: 0.1, boards: 1,
        consecutive_limit_ups: 1, status: 'limit_up',
        primary_sector: null, secondary_sectors: [], is_independent: true, industry_l2: '电子-光学光电子',
        abnormal_badges: [],
      }],
    },
  ],
}

const cleanups: (() => Promise<void>)[] = []
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.clearAllMocks()
  localStorage.clear()
  mocks.strength.mockResolvedValue(data)
  mocks.limit.mockResolvedValue({ as_of: data.as_of, tiers: [], counts: { up: 0, down: 0 } })
  mocks.emotion.mockResolvedValue(emotionSample)
  mocks.stance.mockResolvedValue(stanceSample)
})
afterEach(async () => { for (const cleanup of cleanups.splice(0)) await cleanup() })
async function settle() { for (let i = 0; i < 5; i++) await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) }) }
async function mount(element: React.ReactNode, location = '/') {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div'); document.body.append(host)
  const root = createRoot(host)
  cleanups.push(async () => { await act(async () => root.unmount()); client.clear(); host.remove() })
  await act(async () => root.render(<QueryClientProvider client={client}><MemoryRouter initialEntries={[location]}>{element}</MemoryRouter></QueryClientProvider>))
  await settle()
  return { host, client, root }
}
async function click(host: HTMLElement, text: string) {
  const button = [...host.querySelectorAll('button')].find(node => node.textContent?.includes(text))!
  expect(button).toBeTruthy()
  await act(async () => button.click()); await settle()
}
async function select(host: HTMLElement, label: string, value: string) {
  const input = host.querySelector<HTMLSelectElement>(`select[aria-label="${label}"]`)!
  await act(async () => { input.value = value; input.dispatchEvent(new Event('change', { bubbles: true })) })
}

it('opens the A-share trend tab, exposes only pure boards (A主板/创业板), and navigates the visible stock list', async () => {
  const { host } = await mount(<LimitUpLadder />)
  expect(mocks.strength).not.toHaveBeenCalled()
  await click(host, '趋势强度')
  expect(mocks.strength).toHaveBeenCalledWith(undefined)
  expect(host.textContent).toContain('20日涨幅 25%及以上')
  expect(host.textContent).toContain('一只股票历史不足')
  expect(host.textContent).toContain('可计算 9/10')
  // 科创板、北交所已从趋势板块选项中移除
  const boardSelect = host.querySelector<HTMLSelectElement>('select[aria-label="趋势板块"]')!
  const options = [...boardSelect.options].map(o => o.value)
  expect(options).toEqual(['all', 'A主板', '创业板'])

  await select(host, '趋势状态', 'volume')
  expect(host.textContent).toContain('放量股票')
  expect(host.textContent).not.toContain('新高股票')
  await click(host, '放量股票')
  expect(mocks.preview.mock.lastCall?.[0]).toMatchObject({ symbol: '302001.SZ', navList: [{ symbol: '302001.SZ' }] })
  await select(host, '趋势状态', 'all')
  await select(host, '趋势板块', 'A主板')
  expect(host.textContent).toContain('动量股票')
  expect(host.textContent).not.toContain('放量股票')
  await click(host, '连板 / 连跌')
  expect(host.textContent).toContain('暂无连板数据')
})

it('renders shared regulatory cockpit, switches to high-board emotion 3 tiers, and supports sector grouping', async () => {
  // 模拟旧 localStorage 残留已废弃板块键(star/bj/st)，应自动清理回退纯净池
  localStorage.setItem('limit-ladder-board-filter', JSON.stringify(['limit_up', 'star', 'bj', 'st']))
  mocks.limit.mockResolvedValue(ladderSample)

  const { host } = await mount(<LimitUpLadder />)
  // 顶部监管尺度驾驶舱可见且可展开证据链
  expect(host.textContent).toContain('监管尺度')
  expect(host.textContent).toContain('偏紧')
  expect(host.textContent).toContain('退潮预警')
  await click(host, '退潮预警')
  expect(host.textContent).toContain('全筑股份')
  expect(host.textContent).toContain('停牌核查')

  // 连板页不包含科创板/北交所/ST筛选按钮，且展示主驱动板块、安全涨幅规则角标与 10/30 日偏离
  expect(host.textContent).not.toContain('科创板')
  expect(host.textContent).not.toContain('北交所')
  expect(host.textContent).toContain('量子科技')
  expect(host.textContent).toContain('安全 +9.0% · 10日100%')
  expect(host.textContent).toContain('10日 +80.8%')
  expect(host.textContent).toContain('30日 +112.4%')

  // 切换到「按板块」分组视图
  await click(host, '按板块')
  expect(host.textContent).toContain('独立走强')
  expect(host.textContent).toContain('格尔软件')

  // 切换到平级 Tab「高标情绪」查看三档全景：清晰展示安全涨幅、触发规则、10日偏离与30日偏离
  await click(host, '高标情绪')
  expect(mocks.emotion).toHaveBeenCalledWith(undefined)
  expect(host.textContent).toContain('严重异动')
  expect(host.textContent).toContain('停牌前10日偏离')
  expect(host.textContent).toContain('明日安全涨幅')
  expect(host.textContent).toContain('触发规则')
  expect(host.textContent).toContain('10日100%')
  expect(host.textContent).toContain('30日200%')
  expect(host.textContent).toContain('当日触发 · 30日200%')
  expect(host.textContent).toContain('3日30%')
  expect(host.textContent).toContain('10日偏离')
  expect(host.textContent).toContain('30日偏离')
  expect(host.textContent).toContain('+112.40%')
  expect(host.textContent).toContain('+42.00%')
  expect(host.textContent).toContain('飞天诚信')
})

it('isolates historical requests and keeps date controls in loading and empty states', async () => {
  let resolveHistory!: (value: StrengthLadderResult) => void
  mocks.strength.mockImplementation((asOf?: string) => asOf ? new Promise<StrengthLadderResult>(resolve => { resolveHistory = resolve }) : Promise.resolve(data))
  const { host, root, client } = await mount(<StrengthLadder asOf="" onDateChange={() => {}} />)
  await act(async () => root.render(<QueryClientProvider client={client}><StrengthLadder asOf="2026-10-21" onDateChange={() => {}} /></QueryClientProvider>))
  expect(host.textContent).not.toContain('新高股票')
  expect(host.querySelector('input[aria-label="交易日期"]')).toBeTruthy()
  expect(mocks.strength).toHaveBeenLastCalledWith('2026-10-21')
  await act(async () => resolveHistory({ ...data, as_of: '2026-10-21', tiers: [] })); await settle()
  expect(host.textContent).toContain('暂无趋势股票')
  expect(host.textContent).toContain('返回最新')
  expect(client.getQueryData(QK.strengthLadder())).toEqual(data)
})

it('shows a recoverable error while keeping date controls', async () => {
  mocks.strength.mockRejectedValue(new Error('unavailable'))
  const { host } = await mount(<StrengthLadder asOf="" onDateChange={() => {}} />)
  expect(host.textContent).toContain('趋势梯队加载失败')
  expect(host.querySelector('input[aria-label="交易日期"]')).toBeTruthy()
  expect(host.textContent).toContain('重试')
})

it('shares the ladder refresh preference and daily publication invalidation without colliding with limit results', () => {
  expect(QK.strengthLadder()[0]).toBe(QK.limitLadder()[0])
  expect(QK.highBoardEmotion()[0]).toBe(QK.limitLadder()[0])
  expect(QK.regulatoryStance()[0]).toBe(QK.limitLadder()[0])
  expect(SSE_INVALIDATE_PREFIXES).toContain(QK.strengthLadder()[0])
  expect(dataUpdateQueryPrefixes(['daily'])).toContain(QK.strengthLadder()[0])
  expect(QK.strengthLadder('2026-10-21')).not.toEqual(QK.limitLadder('2026-10-21'))
  expect(QK.highBoardEmotion('2026-10-21')).not.toEqual(QK.regulatoryStance('2026-10-21'))
})

it('opens the trading date and direction linked from the dashboard', async () => {
  await mount(<LimitUpLadder />, '/limit-ladder?date=2026-10-21&direction=up')
  expect(mocks.limit).toHaveBeenCalledWith('2026-10-21', undefined, 'up')
  expect(mocks.stance).toHaveBeenCalledWith('2026-10-21')
})

it('renders immediate_severe_halt card with generic severe halt label instead of hardcoded 10d 100%', async () => {
  const severeHaltEmotion: HighBoardEmotionResult = {
    ...emotionSample,
    counts: { severe: 1, ordinary: 0, approaching: 0, total: 1 },
    groups: [
      {
        id: 'severe', label: '严重异动', subtitle: '红线监控与特停区', count: 1,
        stocks: [{
          symbol: '002999.SZ', name: '特停示例', board: '主板', close: null, change_pct: null, boards: 6,
          tier: 'severe', sub_reason: '停牌核查', is_halted: true, high_risk_severe: true,
          halt_info: {
            ...stanceSample.halt_checks[0],
            symbol: '002999.SZ',
            name: '特停示例',
            kind: 'immediate_severe_halt',
            pre_halt_10d_dev: 0.78,
          },
          severe_closeness: 1.05, max_pos_closeness: 1.05, windows: {}, headroom: null,
          abnormal_badges: [{ code: 'halt_check', label: '停牌核查', tone: 'danger' }],
          primary_sector: null, secondary_sectors: [], is_independent: true, industry_l2: '电子',
        }],
      },
      { id: 'ordinary', label: '异动', subtitle: '一般异动活跃博弈区', count: 0, stocks: [] },
      { id: 'approaching', label: '即将异动', subtitle: '首次触线预警区', count: 0, stocks: [] },
    ],
  }
  mocks.emotion.mockResolvedValue(severeHaltEmotion)
  const { host } = await mount(<LimitUpLadder />)
  await click(host, '高标情绪')
  expect(host.textContent).toContain('特停示例')
  expect(host.textContent).toContain('严重异动 · 特停')
  expect(host.textContent).not.toContain('10日100% · 特停')
})

it('空态与错误态均保留日期选择器与涨跌切换控件，避免陷入死路', async () => {
  mocks.limit.mockResolvedValueOnce({ as_of: '2026-12-07', counts: { up: 0, down: 0 }, tiers: [] })
  const emptyView = await mount(<LimitUpLadder />)
  expect(emptyView.host.textContent).toContain('暂无连板数据')
  expect(emptyView.host.querySelector('input[aria-label="交易日期"]')).not.toBeNull()
  expect([...emptyView.host.querySelectorAll('button')].some(b => b.textContent?.includes('跌停'))).toBe(true)

  mocks.limit.mockRejectedValueOnce(new Error('接口暂不可用'))
  const errorView = await mount(<LimitUpLadder />)
  expect(errorView.host.textContent).toContain('连板数据加载失败')
  expect(errorView.host.querySelector('input[aria-label="交易日期"]')).not.toBeNull()
  expect([...errorView.host.querySelectorAll('button')].some(b => b.textContent?.includes('涨停'))).toBe(true)
})
