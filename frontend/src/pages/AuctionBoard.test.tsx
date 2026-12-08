// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { AuctionBoard } from './AuctionBoard'
import { api, type AuctionRow, type AuctionStatus, type User } from '@/lib/api'
import { AuthContext } from '@/lib/auth'
import { dataUpdateQueryPrefixes } from '@/lib/queryKeys'
import { openStockPreview } from '@/extensions/stockPreview'

vi.mock('@/extensions/stockPreview', () => ({ openStockPreview: vi.fn() }))
vi.mock('@/lib/api', () => ({ api: { auctionDates: vi.fn(), auctionOverview: vi.fn(), auctionStatus: vi.fn(),
  auctionBenchmark: vi.fn(), auctionCollect: vi.fn(), auctionSchedule: vi.fn() } }))
const date = '2026-12-01'
const status: AuctionStatus = { date, enabled: true, provider: 'test', usable: true, window: 'closed',
  last_trade_date: date, last_count: 2, last_collected_at: null, last_error: null }
const record: AuctionRow = { symbol: '600000.SH', name: '甲公司', trade_date: date, prev_close: 10,
  auction_price: 10.3, open_gap_pct: .03, auction_volume: 900, auction_amount: 927000, vol_ma5_prev: 18000,
  auction_vol_ratio: 12, quote_ts: null, collected_at: date, day0_oc_pct: .021, day0_pct: .052,
  watchlisted: false, group_ids: [], evening_selected: true, theme_name: '科技', branch_name: '科技', evening_pool: 'B', evening_niche: '容量中军', wave_phase: 'pullback_ge_5pct', dip_status: 'partial' }
let host: HTMLDivElement
let root: ReturnType<typeof createRoot>
let client: QueryClient
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.clearAllMocks()
  vi.mocked(api.auctionDates).mockResolvedValue({ dates: [date] })
  vi.mocked(api.auctionStatus).mockResolvedValue(status)
  vi.mocked(api.auctionBenchmark).mockResolvedValue({ state: 'source_unavailable' })
  vi.mocked(api.auctionOverview).mockResolvedValue({ date, previous_trade_date: '2026-11-30', report_available: true,
    groups: [{ id: 'g', name: '低吸池', color: 'blue' }], items: [record,
      { ...record, name: '乙公司', symbol: '600001.SH', open_gap_pct: -.05, auction_vol_ratio: null,
        evening_selected: false, watchlisted: true, group_ids: ['g'] }] })
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
})
afterEach(async () => { await act(async () => root.unmount()); client.clear(); host.remove() })
async function mount(role: User['role']) {
  await act(async () => root.render(<QueryClientProvider client={client}><AuthContext.Provider value={{ role, id: 'u' } as User}>
    <MemoryRouter initialEntries={['/auction?date=' + date]}><AuctionBoard /></MemoryRouter>
  </AuthContext.Provider></QueryClientProvider>))
  for (let i = 0; i < 4; i++) await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
}
async function click(label: string) {
  const button = [...host.querySelectorAll('button')].find(b => b.textContent?.includes(label))!
  await act(async () => button.click())
}
it('普通用户按归档日读取：风向标缺源不影响雷达，观察标签中文显示，导航与筛选同步', async () => {
  await mount('guest')
  expect(host.textContent).toContain('盘前风向标需要配置')
  expect(host.textContent).toContain('科技 · B池 · 容量中军')
  expect(host.textContent).not.toContain('立即采集')
  expect(host.textContent).not.toContain('乙公司')
  await click('全量浏览')
  await click('乙公司')
  expect(openStockPreview).toHaveBeenCalledWith({ symbol: '600001.SH', name: '乙公司',
    navList: [{ symbol: '600000.SH', name: '甲公司' }, { symbol: '600001.SH', name: '乙公司' }] })
  await click('我的自选')
  const observation = host.querySelector('section')!
  expect(observation.textContent).toContain('乙公司')
  expect(observation.textContent).not.toContain('甲公司')
  expect(api.auctionCollect).not.toHaveBeenCalled()
})
it('管理员在窗口结束后仍可查看归档和定时开关，手工采集按钮禁用', async () => {
  await mount('admin')
  expect(host.textContent).toContain('定时采集')
  const collect = [...host.querySelectorAll('button')].find(button => button.textContent === '立即采集')!
  expect(collect.disabled).toBe(true)
  expect(api.auctionCollect).not.toHaveBeenCalled()
})

it('仅风向标有历史数据时，明确显示快照尚未采集', async () => {
  vi.mocked(api.auctionOverview).mockResolvedValue({ date, previous_trade_date: '2026-11-30',
    report_available: false, groups: [], items: [] })
  await mount('guest')
  expect(host.textContent).toContain('当日尚无竞价快照')
  expect(host.textContent).not.toContain('已归档 0 只')
})

it('竞价归档与自选分组写入通知均刷新竞价看板', () => {
  expect(dataUpdateQueryPrefixes(['auction_snapshot'])).toContain('auction-board')
  expect(dataUpdateQueryPrefixes(['config'])).toContain('auction-board')
})
