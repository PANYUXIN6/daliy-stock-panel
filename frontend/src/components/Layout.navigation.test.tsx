// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { expect, it, vi } from 'vitest'
import { AuthContext } from '@/lib/auth'
import { QK } from '@/lib/queryKeys'
import type { User } from '@/lib/api'
import { accountStorage, activateSession, isSessionLocked } from '@/lib/sessionRuntime'
import { Layout } from './Layout'

vi.mock('@/lib/useQuoteStream', () => ({ useQuoteStream: () => {}, useQuoteStreamStatus: () => 'connected' }))
vi.mock('@/lib/useSharedQueries', () => ({
  useSettings: () => ({}), useVersion: () => ({}), useQuoteStatus: () => ({}),
  usePreferences: () => ({ data: { watchlist_groups_in_nav: true } }),
}))
vi.mock('@/extensions/registry', () => ({ getFrontendExtensionNavigation: () => [], getFrontendSlotRegistrations: () => [] }))
vi.mock('@/lib/monitorBadge', () => ({ useUnreadAlerts: () => 2, setCurrentTotal: () => {} }))
vi.mock('@/lib/api', async importOriginal => {
  const original = await importOriginal<typeof import('@/lib/api')>()
  return { ...original, api: { ...original.api, dataSources: async () => ({}), pipelineJobs: async () => ({ jobs: [] }),
    indexQuotes: async () => ({ rows: [] }), alertsList: async () => ({ total: 2 }), analysisMenus: async () => ({ items: [] }),
    watchlistGroups: async () => ({ groups: [{ id: 'g', name: '候选', color: 'sky' }] }),
    watchlistEnriched: async () => ({ rows: [] }), watchlistList: async () => ({ symbols: [] }),
    authLogout: vi.fn(async () => { throw new Error('backend offline') }),
  } }
})

it('preserves collapsed groups across the desktop rail, hidden state and narrow drawer', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  let width = 1280
  const matchMedia = vi.spyOn(window, 'matchMedia').mockImplementation(query => ({
    matches: query === '(min-width: 768px)' && width >= 768,
    addListener: () => {}, removeListener: () => {}, addEventListener: () => {}, removeEventListener: () => {},
  } as unknown as MediaQueryList))
  activateSession('nav-test')
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div')
  const root = createRoot(host)
  const render = () => root.render(<AuthContext.Provider value={{ id: 'nav-test', role: 'admin' } as User}>
    <QueryClientProvider client={client}><MemoryRouter initialEntries={['/watchlist']}><Layout /></MemoryRouter></QueryClientProvider>
  </AuthContext.Provider>)
  const click = async (selector: string) => act(async () => host.querySelector<HTMLButtonElement>(selector)!.click())
  try {
    await act(async () => { render() })
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 10)) })
    const group = () => host.querySelector('section[aria-label="看盘与结构"]')!
    expect(group().querySelector('a[href="/watchlist?group=g"]')).not.toBeNull()
    await click('section[aria-label="看盘与结构"] > button')
    expect(group().querySelector('a')).toBeNull()
    expect(group().querySelector('button')?.className).toContain('text-accent')
    expect(JSON.parse(accountStorage.getItem('tf-nav-groups-collapsed')!)).toContain('看盘与结构')
    await click('section[aria-label="监控与底座"] > button')
    expect(host.querySelector('section[aria-label="监控与底座"] > button')?.textContent).toContain('2')
    await click('button[title="收起菜单"]')
    expect(group().querySelector('a[title="看板"]')).not.toBeNull()
    expect(group().querySelector('button')).toBeNull()
    await click('button[title^="隐藏菜单"]')
    await click('button[title="展开菜单"]')
    expect(group().querySelector('a')).toBeNull()

    width = 380
    await act(async () => { render() })
    await click('button[title="打开菜单"]')
    await click('section[aria-label="看盘与结构"] > button')
    expect(group().querySelector('a[href="/watchlist?group=g"]')).not.toBeNull()
    await click('button[title="关闭菜单"]')
    expect(host.querySelector('aside')?.className).toContain('-translate-x-full')
  } finally {
    await act(async () => root.unmount())
    client.clear()
    matchMedia.mockRestore()
  }
})

it('isolates high-frequency sidebar queries from Outlet rerenders and locks session even if logout API fails', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const matchMedia = vi.spyOn(window, 'matchMedia').mockImplementation(query => ({
    matches: query === '(min-width: 768px)',
    addListener: () => {}, removeListener: () => {}, addEventListener: () => {}, removeEventListener: () => {},
  } as unknown as MediaQueryList))
  activateSession('layout-perf-test')
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div')
  const root = createRoot(host)
  let outletRenders = 0
  function ChildPage() {
    outletRenders += 1
    return <div data-outlet-child>page</div>
  }
  const reloadSpy = vi.fn()
  const origLocation = window.location
  Object.defineProperty(window, 'location', { value: { ...origLocation, reload: reloadSpy }, configurable: true })
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={{ id: 'layout-perf-test', role: 'admin', username: 'admin' } as User}>
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={['/']}>
            <Routes>
              <Route element={<Layout />}>
                <Route index element={<ChildPage />} />
              </Route>
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>
      </AuthContext.Provider>,
    ))
    await act(async () => { await new Promise(r => setTimeout(r, 20)) })
    const baseline = outletRenders

    // 高频更新侧栏指数、任务状态与告警总数不应触发 <Outlet /> 重渲染
    await act(async () => {
      client.setQueryData(QK.sidebarCoreIndexQuotes, { rows: [{ symbol: '000001.SH', last_price: 3300, change_pct: 1.2 }] })
      client.setQueryData(QK.pipelineJobs, { active_id: 'job-1', jobs: [] })
      client.setQueryData(QK.alertsTotal, { total: 5 })
    })
    expect(outletRenders).toBe(baseline)

    // 后端离线导致 authLogout 抛错时，仍须执行本地 lockSession 与 reload
    const logoutBtn = host.querySelector<HTMLButtonElement>('button[title="退出登录"]')!
    await act(async () => { logoutBtn.click(); await new Promise(r => setTimeout(r, 10)) })
    expect(isSessionLocked()).toBe(true)
    expect(reloadSpy).toHaveBeenCalledTimes(1)
  } finally {
    Object.defineProperty(window, 'location', { value: origLocation, configurable: true })
    await act(async () => root.unmount())
    client.clear()
    matchMedia.mockRestore()
  }
})
