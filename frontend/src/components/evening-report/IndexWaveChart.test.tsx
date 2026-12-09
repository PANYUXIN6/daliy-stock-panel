// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { expect, it, vi } from 'vitest'
import type { IndexWaveBar } from '@/lib/api'
import { IndexWaveChart } from './IndexWaveChart'

const chart = vi.hoisted(() => ({ setOption: vi.fn(), dispose: vi.fn(), resize: vi.fn() }))
vi.mock('echarts/core', () => ({ use: vi.fn(), init: () => chart }))

it('按报告日截断未来确认拐点，仅展示截至报告日已确认极值与空态占位', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  const host = document.createElement('div')
  const root = createRoot(host)
  const dates = ['2026-10-19', '2026-10-20', '2026-10-21']
  const rows: IndexWaveBar[] = dates.map((date, i) => ({
    date, open: 100, high: 105, low: 95, close: 101, segment: dates[0],
    pivot: i === 0 ? 95 : i === 1 ? 105 : null,
    confirmed_at: i === 0 ? dates[2] : i === 1 ? '2026-10-25' : null,
    confirmed_pivot: i === 2 ? 95 : null,
    causal: { regime: '上升', pattern: '推动', wave: i === 2 ? '2' : '1', manual: false },
    retrospective: { regime: '横盘', pattern: '箱体', wave: 'B', manual: true, start: dates[0], end: dates[2] },
  }))
  try {
    await act(async () => root.render(<IndexWaveChart symbol="000001.SH" rows={rows} asOf={dates[2]} />))
    const opt = chart.setOption.mock.lastCall?.[0]
    // 10-19 的拐点在 10-21 已确认 -> 展示；10-20 的拐点在 10-25 才确认(>10-21) -> causal 模式必须隐藏
    expect(opt.series[1].data).toEqual([[dates[0], 95]])
    expect(opt.tooltip.formatter([{ axisValue: dates[0], dataIndex: 0 }])).toContain(`确认日 ${dates[2]}`)
    expect(opt.tooltip.formatter([{ axisValue: dates[1], dataIndex: 1 }])).not.toContain('波浪拐点')
    expect(host.textContent).toContain('上证指数')
    expect(host.textContent).toContain('上升 · 推动 2浪')
    expect(host.querySelector('select')).toBeNull()

    // retrospective 事后口径保留全部已确认极值
    await act(async () => root.render(<IndexWaveChart symbol="000001.SH" rows={rows} mode="retrospective" asOf={dates[2]} />))
    expect(chart.setOption.mock.lastCall?.[0].series[1].data).toEqual([[dates[0], 95], [dates[1], 105]])

    // 空数据占位
    await act(async () => root.render(<IndexWaveChart symbol="000001.SH" rows={[]} asOf={dates[2]} />))
    expect(host.textContent).toContain('区间内缺少正式指数日线')
  } finally {
    await act(async () => root.unmount())
    vi.unstubAllGlobals()
  }
})
