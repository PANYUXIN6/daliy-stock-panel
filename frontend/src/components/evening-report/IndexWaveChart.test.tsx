// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { expect, it, vi } from 'vitest'
import type { IndexWaveBar } from '@/lib/api'
import { IndexWaveChart } from './IndexWaveChart'

const chart = vi.hoisted(() => ({ setOption: vi.fn(), dispose: vi.fn(), on: vi.fn(), resize: vi.fn() }))
vi.mock('echarts/core', () => ({ use: vi.fn(), init: () => ({
  ...chart, getZr: () => ({ on: chart.on }), containPixel: () => true, convertFromPixel: () => 1,
}) }))

it('实时连线使用确认日，点击K线选择连续浪态，事后视图用极值日', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  const root = createRoot(document.createElement('div'))
  const select = vi.fn()
  const dates = ['2026-10-19', '2026-10-20', '2026-10-21']
  const rows: IndexWaveBar[] = dates.map((date, i) => ({
    date, open: 100, high: 105, low: 95, close: 101, segment: dates[0],
    pivot: i === 0 ? 95 : null, confirmed_at: i === 0 ? dates[2] : null, confirmed_pivot: i === 2 ? 95 : null,
    causal: { regime: '上升', pattern: '推动', wave: i === 2 ? '2' : '1', manual: false },
    retrospective: { regime: '横盘', pattern: '箱体', wave: 'B', manual: true, start: dates[0], end: dates[2] },
  }))
  const render = async (mode: 'causal' | 'retrospective') => act(async () => root.render(
    <IndexWaveChart symbol="000001.SH" rows={rows} mode={mode} selected={null} onSelect={select} />))
  try {
    await render('causal')
    expect(chart.setOption.mock.lastCall?.[0].series[1].data).toEqual([[dates[2], 95]])
    chart.on.mock.lastCall?.[1]({ offsetX: 100, offsetY: 80 })
    expect(select.mock.lastCall?.[0]).toMatchObject({ symbol: '000001.SH', start: dates[0], end: dates[1] })
    await render('retrospective')
    expect(chart.setOption.mock.lastCall?.[0].series[1].data).toEqual([[dates[0], 95]])
    chart.on.mock.lastCall?.[1]({ offsetX: 100, offsetY: 80 })
    expect(select.mock.lastCall?.[0]).toMatchObject({ start: dates[0], end: dates[2], manualStart: dates[0], pattern: '箱体', wave: 'B' })
  } finally {
    await act(async () => root.unmount())
    vi.unstubAllGlobals()
  }
})
