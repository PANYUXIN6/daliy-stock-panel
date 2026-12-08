// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { expect, it, vi } from 'vitest'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { RuleEditor } from './RuleEditor'

vi.mock('@/lib/auth', () => ({ useCurrentUser: () => ({ role: 'admin' }) }))
vi.mock('@/lib/useSharedQueries', () => ({
  usePreferences: () => ({ data: {} }), useQuoteStatus: () => ({ data: {} }),
}))

it('主板换手只保存双向，切回价格窗口可重新选方向', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } })
  client.setQueryData(QK.monitorRuleOptions, {})
  client.setQueryData(QK.screenerStrategies('stock'), [])
  const host = document.createElement('div')
  const root = createRoot(host)
  const save = vi.spyOn(api, 'monitorRuleSave').mockImplementation(async rule => ({ ok: true, rule }))
  const button = (label: string) => [...host.querySelectorAll('button')].find(el => el.textContent === label)!
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><MemoryRouter>
      <RuleEditor rule={null} preset={{ type: 'abnormal', scope: 'all', threshold_pct: 70, direction: 'up', abnormal_window: '3d' }} onClose={() => {}} />
    </MemoryRouter></QueryClientProvider>))
    await act(async () => button('主板换手').click())
    expect(button('涨势偏离').disabled).toBe(true)
    expect(button('跌势偏离').disabled).toBe(true)
    expect(button('全部').getAttribute('aria-pressed')).toBe('true')
    await act(async () => button('保存').click())
    expect(save).toHaveBeenCalledWith(expect.objectContaining({ abnormal_window: 'turnover_3d', direction: 'both' }))
    await act(async () => button('3日偏离').click())
    expect(button('跌势偏离').disabled).toBe(false)
    await act(async () => button('跌势偏离').click())
    expect(button('跌势偏离').getAttribute('aria-pressed')).toBe('true')
  } finally {
    await act(async () => root.unmount())
    client.clear()
    save.mockRestore()
  }
})
