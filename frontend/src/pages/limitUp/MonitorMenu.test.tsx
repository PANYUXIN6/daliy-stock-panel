// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { LimitLadderStock } from '@/lib/api'
import { MonitorMenu } from './MonitorMenu'

vi.mock('@/lib/useSharedQueries', () => ({
  usePreferences: () => ({ data: { webhook_default_channels: [] } }),
}))

const sampleStock: LimitLadderStock = {
  symbol: '600519.SH',
  name: '贵州茅台',
  close: 1500,
  change_pct: 0.1,
  boards: 2,
  consecutive_limit_ups: 2,
  status: 'limit_up',
}

const anchorRect = {
  top: 100,
  bottom: 120,
  left: 200,
  right: 260,
  width: 60,
  height: 20,
  x: 200,
  y: 100,
  toJSON: () => ({}),
} as DOMRect

let host: HTMLDivElement
let root: Root
let client: QueryClient

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
})

afterEach(async () => {
  await act(async () => root.unmount())
  client.clear()
  host.remove()
})

it('缺五档盘口能力时展示中立数据源引导与 MissingCapChip，不残留 Key/免费源旧文案', async () => {
  await act(async () => root.render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <MonitorMenu
          stock={sampleStock}
          direction="up"
          sealMode="vol"
          anchorRect={anchorRect}
          hasDepth={false}
          onClose={() => {}}
          onChanged={() => {}}
        />
      </QueryClientProvider>
    </MemoryRouter>,
  ))

  expect(host.textContent).toContain('设置 → 数据源')
  expect(host.textContent).toContain('五档盘口 · 不可用')
  expect(host.textContent).not.toContain('Key')
  expect(host.textContent).not.toContain('免费数据源')

  const submitBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('五档盘口不可用'))
  expect(submitBtn).toBeDefined()
  expect(submitBtn!.disabled).toBe(true)
  expect(submitBtn!.title).not.toContain('批量')
})

it('具备五档盘口能力时不展示缺失提示', async () => {
  await act(async () => root.render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <MonitorMenu
          stock={sampleStock}
          direction="up"
          sealMode="vol"
          anchorRect={anchorRect}
          hasDepth={true}
          onClose={() => {}}
          onChanged={() => {}}
        />
      </QueryClientProvider>
    </MemoryRouter>,
  ))

  expect(host.textContent).not.toContain('五档盘口 · 不可用')
  expect(host.textContent).toContain('开启监控')
})
