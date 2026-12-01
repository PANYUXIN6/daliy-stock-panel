// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { expect, it, vi } from 'vitest'
import { Watchlist } from './Watchlist'
import { QK } from '@/lib/queryKeys'

const transfer = vi.hoisted(() => vi.fn())
vi.mock('@/lib/api', async importOriginal => {
  const original = await importOriginal<typeof import('@/lib/api')>()
  return { ...original, api: { ...original.api, watchlistGroupTransfer: transfer, watchlistColumns: async () => ({ columns: [] }) } }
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
