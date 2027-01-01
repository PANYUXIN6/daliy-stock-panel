// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { MonitorWidget } from './widgets'

const mocks = vi.hoisted(() => ({
  alertsList: vi.fn(),
  quoteStatus: { is_trading_hours: false },
}))

vi.mock('@/lib/api', async importOriginal => {
  const original = await importOriginal<typeof import('@/lib/api')>()
  return { ...original, api: { ...original.api, alertsList: mocks.alertsList } }
})
vi.mock('@/lib/useSharedQueries', () => ({
  useQuoteStatus: () => ({ data: mocks.quoteStatus }),
}))
vi.mock('@/lib/useCustomSignalNames', () => ({
  useCustomSignalNames: () => ({}),
}))

let host: HTMLDivElement
let root: Root
let client: QueryClient

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.useFakeTimers()
  mocks.alertsList.mockReset().mockResolvedValue({ alerts: [], total: 0 })
  mocks.quoteStatus = { is_trading_hours: false }
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
})

afterEach(async () => {
  await act(async () => root.unmount())
  client.clear()
  host.remove()
  vi.useRealTimers()
})

async function renderWidget() {
  await act(async () => root.render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <MonitorWidget onStockClick={() => {}} />
      </MemoryRouter>
    </QueryClientProvider>,
  ))
}

it('disables polling outside trading hours and still refreshes on SSE invalidation', async () => {
  mocks.quoteStatus = { is_trading_hours: false }
  await renderWidget()
  expect(mocks.alertsList).toHaveBeenCalledTimes(1)

  await act(async () => { await vi.advanceTimersByTimeAsync(120_000) })
  expect(mocks.alertsList).toHaveBeenCalledTimes(1)

  await act(async () => { await client.invalidateQueries({ queryKey: ['alerts'] }) })
  expect(mocks.alertsList).toHaveBeenCalledTimes(2)
})

it('uses 60s low-frequency fallback polling during trading hours instead of 10s', async () => {
  mocks.quoteStatus = { is_trading_hours: true }
  await renderWidget()
  expect(mocks.alertsList).toHaveBeenCalledTimes(1)

  await act(async () => { await vi.advanceTimersByTimeAsync(30_000) })
  expect(mocks.alertsList).toHaveBeenCalledTimes(1)

  await act(async () => { await vi.advanceTimersByTimeAsync(30_000) })
  expect(mocks.alertsList).toHaveBeenCalledTimes(2)
})
