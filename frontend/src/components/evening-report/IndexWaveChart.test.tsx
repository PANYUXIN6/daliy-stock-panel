// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { expect, it, vi } from 'vitest'
import type { IndexWaveBar } from '@/lib/api'
import { IndexWaveChart } from './IndexWaveChart'

const chart = vi.hoisted(() => ({ setOption: vi.fn(), dispose: vi.fn(), resize: vi.fn() }))
vi.mock('echarts/core', () => ({ use: vi.fn(), init: () => chart }))

it('在极值日绘制已确认拐点并在提示中注明确认日，标题区展示最新浪态', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  const host = document.createElement('div')
  const root = createRoot(host)
  const dates = ['2026-10-19', '2026-10-20', '2026-10-21']
  const rows: IndexWaveBar[] = dates.map((date, i) => ({
    date, open: 100, high: 105, low: 95, close: 101, segment: dates[0],
    pivot: i === 0 ? 95 : null, confirmed_at: i === 0 ? dates[2] : null, confirmed_pivot: i === 2 ? 95 : null,
    causal: { regime: '上升', pattern: '推动', wave: i === 2 ? '2' : '1', manual: false },
    retrospective: { regime: '横盘', pattern: '箱体', wave: 'B', manual: true, start: dates[0], end: dates[2] },
  }))
  try {
    await act(async () => root.render(<IndexWaveChart symbol="000001.SH" rows={rows} />))
    const opt = chart.setOption.mock.lastCall?.[0]
    expect(opt.series[1].data).toEqual([[dates[0], 95]])
    expect(opt.tooltip.formatter([{ dataIndex: 0 }])).toContain(`确认日 ${dates[2]}`)
    expect(host.textContent).toContain('上证指数')
    expect(host.textContent).toContain('上升 · 推动 2浪')
    expect(host.querySelector('select')).toBeNull()
  } finally {
    await act(async () => root.unmount())
    vi.unstubAllGlobals()
  }
})
