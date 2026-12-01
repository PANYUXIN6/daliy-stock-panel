// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { expect, it, vi } from 'vitest'
import { CustomSignalDialog } from './CustomSignalDialog'

const save = vi.hoisted(() => vi.fn(async signal => ({ signal })))
vi.mock('@/lib/api', () => ({ api: { customSignalsOptions: async () => ({ fields: [] }), customSignalSave: save } }))

it('手动新建信号保留条件并提交', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const host = document.createElement('div'), root = createRoot(host), client = new QueryClient()
  document.body.append(host)
  try {
    await act(async () => root.render(<QueryClientProvider client={client}>
      <CustomSignalDialog open defaultKind="entry" onClose={() => {}} />
    </QueryClientProvider>))
    expect(host.textContent).not.toMatch(/AI 生成/)
    for (const [placeholder, value] of [['如 low_touches_ma5', 'my_rule'], ['如 跌至MA5', '手动条件']]) {
      const input = host.querySelector(`input[placeholder="${placeholder}"]`)!
      await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, value)
        input.dispatchEvent(new Event('input', { bubbles: true }))
      })
    }
    const button = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('保存'))!
    await act(async () => button.click())
    expect(save).toHaveBeenCalledWith(expect.objectContaining({ id: 'my_rule', name: '手动条件', kind: 'entry',
      conditions: [expect.objectContaining({ left: 'close', op: '>', right: 'field:ma20' })] }))
  } finally { await act(async () => root.unmount()); host.remove(); client.clear() }
})
