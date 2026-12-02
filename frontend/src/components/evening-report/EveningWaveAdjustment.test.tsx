// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { expect, it, vi } from 'vitest'
import { AdjustWave } from './EveningBacktestWorkbench'
import type { WaveInterval } from './IndexWaveChart'

const { save } = vi.hoisted(() => ({ save: vi.fn().mockResolvedValue({}) }))
vi.mock('@/lib/api', async importOriginal => {
  const original = await importOriginal<typeof import('@/lib/api')>()
  return { ...original, api: { ...original.api, adjustIndexWave: save } }
})

it('保留人工浪态，切换区间后仅改日期仍提交新选中区间的浪态', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const client = new QueryClient()
  const interval: WaveInterval = {
    symbol: '399006.SZ', start: '2026-05-20', end: '2026-05-21', label: '横盘 · 箱体 B 浪',
    manualStart: '2026-05-19', manualEnd: '2026-05-22', pattern: '箱体', wave: 'B',
  }
  async function render(initial: WaveInterval) {
    await act(async () => root.render(
      <QueryClientProvider client={client}><AdjustWave initial={initial} onSaved={() => {}} /></QueryClientProvider>,
    ))
  }
  async function submit() {
    const button = Array.from(host.querySelectorAll('button')).find(b => b.textContent?.includes('保存'))
    expect(button).toBeDefined()
    await act(async () => button!.click())
  }
  try {
    await render(interval)
    await submit()
    expect(save).toHaveBeenLastCalledWith(expect.objectContaining({
      pattern: '箱体', wave: 'B', start: '2026-05-19', end: '2026-05-22',
    }))
    await render({ ...interval, start: '2026-06-01', end: '2026-06-05',
      manualStart: '2026-06-01', manualEnd: '2026-06-05', label: '横盘 · 三角 D 浪', pattern: '三角', wave: 'D' })
    const end = host.querySelectorAll<HTMLInputElement>('input[type=date]')[1]
    expect(end.value).toBe('2026-06-05')
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(end, '2026-06-04')
      end.dispatchEvent(new Event('change', { bubbles: true }))
    })
    await submit()
    expect(save).toHaveBeenLastCalledWith(expect.objectContaining({
      pattern: '三角', wave: 'D', start: '2026-06-01', end: '2026-06-04', previous_range: ['2026-06-01', '2026-06-05'],
    }))
  } finally {
    await act(async () => root.unmount())
    client.clear()
    host.remove()
  }
})
