// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { expect, it, vi } from 'vitest'
import { Watchlist } from './Watchlist'
import { QK } from '@/lib/queryKeys'

const transfer = vi.hoisted(() => vi.fn())
const removeBatch = vi.hoisted(() => vi.fn())
const watchlistList = vi.hoisted(() => vi.fn())
const watchlistEnriched = vi.hoisted(() => vi.fn())
vi.mock('@/lib/api', async importOriginal => {
  const original = await importOriginal<typeof import('@/lib/api')>()
  return {
    ...original,
    api: {
      ...original.api,
      watchlistList,
      watchlistEnriched,
      watchlistGroupTransfer: transfer,
      watchlistRemoveBatch: removeBatch,
      watchlistColumns: async () => ({ columns: [] }),
    },
  }
})
vi.mock('@/lib/useSharedQueries', () => ({
  useCapabilities: () => ({ data: {} }), usePreferences: () => ({ data: {} }), useQuoteStatus: () => ({ data: {} }),
}))
vi.mock('@/extensions/ExtensionSlot', () => ({ ExtensionSlot: () => null }))
vi.mock('@/components/StockPreviewDialog', () => ({ StockPreviewDialog: () => null }))

it('moves only the chosen rows and immediately updates the active source group', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  const rows = ['600000.SH', '000001.SZ'].map(symbol => ({ symbol, group_ids: ['source'], close: 10 }))
  client.setQueryData(QK.watchlist, { symbols: rows })
  client.setQueryData(QK.watchlistEnriched(''), { rows })
  client.setQueryData(QK.watchlistGroups, { groups: [
    { id: 'source', name: '观察', color: 'sky' }, { id: 'target', name: '候选', color: 'teal' },
  ] })
  transfer.mockResolvedValue({ symbols: [{ ...rows[0], group_ids: ['target'] }, rows[1]] })
  const host = document.createElement('div')
  const root = createRoot(host)
  try {
    await act(async () => root.render(<QueryClientProvider client={client}>
      <MemoryRouter initialEntries={['/watchlist?group=source']}><Watchlist /></MemoryRouter>
    </QueryClientProvider>))
    const rowSelector = 'input[aria-label="选择 600000.SH"]'
    await act(async () => host.querySelector<HTMLInputElement>(rowSelector)!.click())
    const move = [...host.querySelectorAll('button')].find(button => button.textContent === '移动到分组')!
    expect(move.disabled).toBe(true)
    const target = host.querySelector<HTMLSelectElement>('select[aria-label="目标自选分组"]')!
    await act(async () => {
      target.value = 'target'
      target.dispatchEvent(new Event('change', { bubbles: true }))
    })
    await act(async () => { move.click(); await new Promise(resolve => setTimeout(resolve, 10)) })
    expect(transfer).toHaveBeenCalledWith(['600000.SH'], 'source', 'target', 'move')
    expect(host.querySelector(rowSelector)).toBeNull()
    expect(host.querySelector('input[aria-label="选择 000001.SZ"]')).not.toBeNull()
  } finally {
    await act(async () => root.unmount())
    client.clear()
  }
})

it('disables header delete button until items are selected and removes only selected items', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  removeBatch.mockReset()
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  const rows = ['600000.SH', '000001.SZ'].map(symbol => ({ symbol, group_ids: [], close: 10 }))
  client.setQueryData(QK.watchlist, { symbols: rows })
  client.setQueryData(QK.watchlistEnriched(''), { rows })
  client.setQueryData(QK.watchlistGroups, { groups: [] })
  removeBatch.mockResolvedValue({ symbols: [rows[1]], removed: 1 })
  watchlistList.mockResolvedValue({ symbols: [rows[1]] })
  watchlistEnriched.mockResolvedValue({ rows: [rows[1]], as_of: null, elapsed_ms: 0 })
  const host = document.createElement('div')
  const root = createRoot(host)
  try {
    await act(async () => root.render(<QueryClientProvider client={client}>
      <MemoryRouter initialEntries={['/watchlist']}><Watchlist /></MemoryRouter>
    </QueryClientProvider>))
    const deleteBtn = host.querySelector<HTMLButtonElement>('button[aria-label="删除选中自选"]')!
    expect(deleteBtn).not.toBeNull()
    expect(deleteBtn.disabled).toBe(true)

    await act(async () => host.querySelector<HTMLInputElement>('input[aria-label="选择 600000.SH"]')!.click())
    expect(deleteBtn.disabled).toBe(false)

    await act(async () => deleteBtn.click())
    expect(host.textContent).toContain('确认删除选中自选')
    expect(host.textContent).toContain('已选中的 1 只股票')

    const confirmBtn = [...host.querySelectorAll('button')].find(b => b.textContent === '确认删除')!
    await act(async () => { confirmBtn.click(); await new Promise(resolve => setTimeout(resolve, 10)) })
    expect(removeBatch).toHaveBeenCalledWith(['600000.SH'])
    expect(host.querySelector('input[aria-label="选择 600000.SH"]')).toBeNull()
    expect(host.querySelector('input[aria-label="选择 000001.SZ"]')).not.toBeNull()
    expect(deleteBtn.disabled).toBe(true)
  } finally {
    await act(async () => root.unmount())
    client.clear()
  }
})
