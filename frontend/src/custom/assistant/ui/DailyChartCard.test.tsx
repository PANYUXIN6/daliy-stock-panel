// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { expect, it, vi } from 'vitest'
import { BULL_BEAR_DOWN, BULL_BEAR_UP } from '@/lib/bullBearLine'
import type { AssistantChart } from '../client'
import { DailyChartCard } from './DailyChartCard'

const open = vi.hoisted(() => vi.fn())
vi.mock('@/extensions/stockPreview', () => ({ openStockPreview: open }))

it('旧图和空值断段兼容，活跃价格带和多空线纳入坐标范围', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const host = document.createElement('div'), root = createRoot(host)
  const chart: Extract<AssistantChart, { kind: 'daily_kline' }> = {
    kind: 'daily_kline', name: '样例', symbol: '000001.SZ',
    points: Array.from({ length: 6 }, (_, i) => [`2026-11-0${i+1}`, 10, 12, 8, 11, 90]),
  }
  try {
    await act(async () => root.render(<DailyChartCard chart={chart} />))
    expect(host.querySelector('[aria-label="多空线"]')).toBeNull()
    await act(async () => root.render(<DailyChartCard chart={{ ...chart, bull_bear_line: [22,23,23,19,null,22],
      active_box: { lower: 6, upper: 17, start_date: '2026-11-02', end_date: '2026-11-04' } }} />))
    expect([...host.querySelectorAll('[aria-label="多空线"]')].map(el => el.getAttribute('stroke')))
      .toEqual([BULL_BEAR_UP, BULL_BEAR_UP, BULL_BEAR_DOWN])
    const box = host.querySelector('[aria-label="活跃箱体"]')!
    const left = Number(box.getAttribute('x'))
    const right = left + Number(box.getAttribute('width'))
    expect(left).toBeGreaterThan(0)
    expect(left).toBeLessThanOrEqual(20)
    expect(right).toBeGreaterThanOrEqual(60)
    expect(right).toBeLessThan(80)
    const lineTop = Number(host.querySelector('[aria-label="多空线"]')!.getAttribute('y2'))
    const boxBottom = Number(box.getAttribute('y')) + Number(box.getAttribute('height'))
    expect(lineTop).toBeGreaterThanOrEqual(0)
    expect(lineTop).toBeLessThan(Number(box.getAttribute('y')))
    expect(boxBottom).toBeLessThanOrEqual(40)
    expect(host.textContent).toContain('低 8.00 · 高 12.00')
    await act(async () => root.render(<DailyChartCard chart={{ ...chart,
      active_box: { lower: 6, upper: 17, start_date: '2026-11-06' } }} />))
    const reopened = host.querySelector('[aria-label="活跃箱体"]')!
    const reopenedLeft = Number(reopened.getAttribute('x'))
    expect(reopenedLeft).toBeGreaterThan(80)
    expect(reopenedLeft).toBeLessThan(100)
    expect(reopenedLeft + Number(reopened.getAttribute('width'))).toBeCloseTo(100)
    host.querySelector('button')!.click()
    expect(open).toHaveBeenCalledWith({ symbol: chart.symbol, name: chart.name })
  } finally { await act(async () => root.unmount()) }
})
