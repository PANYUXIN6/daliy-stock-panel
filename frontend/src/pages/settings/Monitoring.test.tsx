// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, expect, it, vi } from 'vitest'
import { SettingsMonitoringPanel } from './Monitoring'

const state = vi.hoisted(() => ({
  matrix: undefined as unknown,
  caps: { capabilities: {} } as unknown,
}))

vi.mock('@/lib/useSharedQueries', () => ({
  usePreferences: () => ({ data: { minute_refresh_enabled: false, limit_ladder_monitor_enabled: false } }),
  useCapabilityMatrix: () => ({ data: state.matrix }),
  useCapabilities: () => ({ data: state.caps }),
  useQuoteStatus: () => ({ data: { running: false, is_trading_hours: false, paused: false } }),
  useQuoteInterval: () => ({ data: { interval: 6, min_interval: 6, max_interval: 60 } }),
}))
vi.mock('@/lib/useSharedMutations', () => ({
  useUpdateQuoteInterval: () => ({ mutate: vi.fn(), isPending: false }),
  useToggleRealtimeQuotes: () => ({ mutateAsync: vi.fn(), isPending: false }),
}))
vi.mock('@/lib/api', () => ({
  api: {
    minuteRefreshStatus: vi.fn(async () => ({ available: false })),
    updateRealtimeMonitorConfig: vi.fn(async () => ({})),
    runLimitLadderFix: vi.fn(async () => ({})),
  },
}))
vi.mock('@/components/Toast', () => ({ toast: vi.fn() }))

let root: Root | undefined
let host: HTMLDivElement | undefined
let client: QueryClient | undefined

afterEach(async () => {
  if (root) await act(async () => root!.unmount())
  host?.remove()
  client?.clear()
  state.matrix = undefined
  state.caps = { capabilities: {} }
})

async function renderPanel() {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  await act(async () => {
    root!.render(
      <MemoryRouter>
        <QueryClientProvider client={client!}>
          <SettingsMonitoringPanel />
        </QueryClientProvider>
      </MemoryRouter>,
    )
    await new Promise(resolve => setTimeout(resolve, 10))
  })
}

it('缺能力时使用中立数据源提示且不出现 TickFlow Expert 档位词', async () => {
  state.matrix = {
    tickflow_tier: 'free',
    capabilities: [
      { id: 'full_minute', usable: false, effective: 'tickflow', effective_display: 'TickFlow' },
      { id: 'depth5', usable: false, effective: 'tickflow', effective_display: 'TickFlow' },
    ],
  }
  await renderPanel()
  expect(host!.textContent).toContain('设置 → 数据源')
  expect(host!.textContent).not.toContain('TickFlow Expert')
  expect(host!.textContent).toContain('五档盘口不可用')
})

it('能力矩阵路由到可用插件时启用全量分钟与五档盘口配置', async () => {
  state.matrix = {
    tickflow_tier: 'none',
    capabilities: [
      { id: 'full_minute', usable: true, effective: 'fuyao', effective_display: '扶摇' },
      { id: 'depth5', usable: true, effective: 'fuyao', effective_display: '扶摇' },
    ],
  }
  await renderPanel()
  const switches = [...host!.querySelectorAll<HTMLButtonElement>('button[role="switch"]')]
  // 全量分钟开关应当可用（非 disabled）
  expect(switches.some(btn => btn.disabled)).toBe(false)
  expect(host!.textContent).not.toContain('五档盘口不可用')
  expect(host!.textContent).toContain('启用真假板修正')
})
