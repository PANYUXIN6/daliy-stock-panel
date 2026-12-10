// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { StockAnnouncementsSection } from './StockAnnouncementsSection'
import { api, type StockAnnouncementSnapshot, type User } from '@/lib/api'
import { AuthContext } from '@/lib/auth'
import { QK } from '@/lib/queryKeys'
import { toast } from './Toast'

const adminUser: User = { id: 'admin', username: 'admin', role: 'admin', is_initial_admin: true, is_active: true, must_change_password: false, created_at: '', last_login_at: null, last_login_ip: null, login_count: 1 }
const guestUser: User = { ...adminUser, id: 'guest', username: 'guest', role: 'guest', is_initial_admin: false }

vi.mock('@/lib/api', () => ({ api: { stockAnnouncements: vi.fn(), stockAnnouncementsRefresh: vi.fn() } }))
vi.mock('./Toast', () => ({ toast: vi.fn() }))

const symbol = '600519.SH'
const now = '2026-11-27T19:03:00+08:00'
let host: HTMLDivElement
let root: Root
let client: QueryClient

function snapshot(code: string, fetched_at: string | null = null, title = ''): StockAnnouncementSnapshot {
  return {
    symbol: code, fetched_at, window: null, items: title ? [{
      id: '123', title, published_at: null, published_date: '2026-11-30',
      pdf_url: 'https://static.cninfo.com.cn/finalpage/2026-11-30/123.PDF',
    }] : [],
  }
}

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.useFakeTimers()
  vi.setSystemTime(new Date(now))
  vi.resetAllMocks()
  vi.mocked(api.stockAnnouncements).mockImplementation(async code => snapshot(code))
  vi.mocked(api.stockAnnouncementsRefresh).mockImplementation(async code => snapshot(code, now, code))
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { gcTime: Infinity, retry: false } } })
})

afterEach(async () => {
  await act(async () => root.unmount())
  client.clear()
  host.remove()
  vi.useRealTimers()
})

async function advance(ms = 1) {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms) })
}

async function render(code: string, assetType: 'stock' | 'index' | 'etf' = 'stock', user: User = adminUser) {
  await act(async () => root.render(
    <AuthContext.Provider value={user}><QueryClientProvider client={client}><StockAnnouncementsSection symbol={code} assetType={assetType} /></QueryClientProvider></AuthContext.Provider>,
  ))
  await advance()
}

function refreshButton() { return host.querySelector<HTMLButtonElement>('[aria-label="刷新近期公告"]')! }

it('skips non-stocks, debounces navigation, and allows one automatic request per stock until the dialog closes', async () => {
  await render('000001.SH', 'index')
  await render('510300.SH', 'etf')
  expect(host.textContent).toBe('')
  expect(api.stockAnnouncements).not.toHaveBeenCalled()
  await render(symbol)
  await advance(360)
  await render('000001.SZ')
  await advance(350)
  expect(api.stockAnnouncementsRefresh).not.toHaveBeenCalled()
  vi.mocked(api.stockAnnouncementsRefresh).mockRejectedValueOnce(new Error('上游暂不可用'))
  await advance(60)
  await advance()
  expect(host.textContent).toContain('上游暂不可用')
  await render(symbol)
  await advance(200)
  await render('000001.SZ')
  await advance(1000)
  expect(api.stockAnnouncementsRefresh).toHaveBeenCalledTimes(1)
  expect(api.stockAnnouncementsRefresh).toHaveBeenCalledWith('000001.SZ')
  expect(toast).not.toHaveBeenCalled()
})

it('preserves cached rows during manual refresh and on failure; shows new disclosures when refresh succeeds', async () => {
  vi.mocked(api.stockAnnouncements).mockResolvedValue(snapshot(symbol, now, '已有公告'))
  let complete!: (value: StockAnnouncementSnapshot) => void
  vi.mocked(api.stockAnnouncementsRefresh).mockReturnValueOnce(new Promise(resolve => { complete = resolve }))
  await render(symbol)
  await advance(800)
  expect(api.stockAnnouncementsRefresh).not.toHaveBeenCalled()
  await act(async () => refreshButton().click())
  await advance()
  expect(refreshButton().disabled).toBe(true)
  expect(host.textContent).toContain('已有公告')
  await act(async () => complete(snapshot(symbol, '2026-11-27T20:15:00+08:00', '新公告')))
  await advance()
  expect(host.textContent).toContain('新公告')
  expect(host.textContent).toContain('更新于 11-27 20:15')
  expect(host.textContent).toContain('今日/预披露 1 条')
  expect(host.querySelector('a')?.target).toBe('_blank')
  vi.mocked(api.stockAnnouncementsRefresh).mockRejectedValueOnce(new Error('巨潮公告拉取失败'))
  await act(async () => refreshButton().click())
  await advance()
  expect(host.textContent).toContain('新公告')
  expect(toast).toHaveBeenCalledWith('巨潮公告拉取失败', 'error')
})

it('a late response updates only the issuing stock and never overwrites the next stock', async () => {
  let complete!: (value: StockAnnouncementSnapshot) => void
  vi.mocked(api.stockAnnouncementsRefresh).mockReturnValueOnce(new Promise(resolve => { complete = resolve }))
  vi.mocked(api.stockAnnouncements).mockImplementation(async code => snapshot(code, now, code))
  await render(symbol)
  await act(async () => refreshButton().click())
  await render('000001.SZ')
  await act(async () => complete(snapshot(symbol, now, '迟到的公告')))
  await advance()
  expect(host.textContent).toContain('000001.SZ')
  expect(host.textContent).not.toContain('迟到的公告')
  expect(client.getQueryData(QK.stockAnnouncements(symbol))).toEqual(snapshot(symbol, now, '迟到的公告'))
})

it('cancels an outstanding automatic refresh when the dialog closes', async () => {
  await render(symbol)
  await advance(350)
  await act(async () => root.render(null))
  await advance(500)
  expect(api.stockAnnouncementsRefresh).not.toHaveBeenCalled()
})

it('skips automatic refresh and hides manual refresh buttons for guest users', async () => {
  await render(symbol, 'stock', guestUser)
  await advance(1000)
  expect(api.stockAnnouncementsRefresh).not.toHaveBeenCalled()
  expect(host.querySelector('[aria-label="刷新近期公告"]')).toBeNull()
  expect(host.textContent).not.toContain('立即拉取')
  expect(host.textContent).toContain('尚未拉取')
})
