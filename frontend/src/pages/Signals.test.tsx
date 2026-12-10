// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import { ApiError, api, type CustomSignal } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { toast } from '@/components/Toast'
import { Signals } from './Signals'

vi.mock('@/components/PageHeader', () => ({ PageHeader: () => null }))
vi.mock('@/components/signals/CustomSignalDialog', () => ({ CustomSignalDialog: () => null }))
vi.mock('@/components/Toast', () => ({ toast: vi.fn() }))

let root: Root | undefined
afterEach(() => {
  act(() => root?.unmount())
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

it('renders imported numeric conditions and preserves them when toggling the signal', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const signal: CustomSignal = {
    id: 'imported', name: '导入信号', kind: 'entry', enabled: true,
    conditions: [
      { left: 'close', op: '>', right: 1 },
      { left: 'close', op: '>=', right: 0 },
      { left: 'close', op: '<', right: 'field:ma20', rightDays: 1 },
      { left: 'close', op: '>', right: '-1.5' },
    ],
  }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, enabled: false } } })
  client.setQueryData(QK.customSignals, { signals: [signal] })
  client.setQueryData(QK.customSignalsOptions, { fields: [{ key: 'ma20', label: 'MA20' }] })
  const save = vi.spyOn(api, 'customSignalSave').mockResolvedValue({ ok: true, signal })
  const container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
  await act(async () => root!.render(
    <QueryClientProvider client={client}><MemoryRouter><Signals /></MemoryRouter></QueryClientProvider>,
  ))
  expect(container.textContent).toContain('导入信号')
  expect(container.textContent).toContain('MA20(前1日)')
  expect(container.textContent).toContain('>=0')
  expect(container.textContent).toContain('-1.5')
  await act(async () => container.querySelector<HTMLButtonElement>('button[title="停用"]')!.click())
  expect(save).toHaveBeenCalledWith({ ...signal, enabled: false })
  client.clear()
})

it('切换信号状态遇到 ApiError(含 401/500)时不重复弹 toast，仅对非 ApiError 兜底提示', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.mocked(toast).mockClear()
  const signal: CustomSignal = {
    id: 'sig-1', name: '信号甲', kind: 'entry', enabled: true,
    conditions: [{ left: 'close', op: '>', right: 1 }],
  }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, enabled: false } } })
  client.setQueryData(QK.customSignals, { signals: [signal] })
  client.setQueryData(QK.customSignalsOptions, { fields: [{ key: 'close', label: '收盘价' }] })
  const save = vi.spyOn(api, 'customSignalSave')
  const container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
  await act(async () => root!.render(
    <QueryClientProvider client={client}><MemoryRouter><Signals /></MemoryRouter></QueryClientProvider>,
  ))

  const btn = () => container.querySelector<HTMLButtonElement>('button[title="停用"]')!
  save.mockRejectedValueOnce(new ApiError('Unauthorized', 401))
  await act(async () => { btn().click(); await new Promise(r => setTimeout(r, 10)) })
  expect(toast).not.toHaveBeenCalled()

  save.mockRejectedValueOnce(new ApiError('保存失败', 500))
  await act(async () => { btn().click(); await new Promise(r => setTimeout(r, 10)) })
  expect(toast).not.toHaveBeenCalled()

  save.mockRejectedValueOnce(new TypeError('Failed to fetch'))
  await act(async () => { btn().click(); await new Promise(r => setTimeout(r, 10)) })
  expect(toast).toHaveBeenCalledTimes(1)
  expect(toast).toHaveBeenLastCalledWith('Failed to fetch', 'error')
  client.clear()
})
