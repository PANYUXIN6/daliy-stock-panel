// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { BoxOscillation } from '@/lib/api'
import { EChartsCandlestick, OVERLAY_INDICATORS, type OHLC } from './EChartsCandlestick'

const chart = vi.hoisted(() => ({
  handlers: {} as Record<string, (event?: any) => void>,
  setOption: vi.fn(),
  on: vi.fn(),
  off: vi.fn(),
  dispatchAction: vi.fn(),
  resize: vi.fn(),
  dispose: vi.fn(),
  getZr: () => ({ on: vi.fn(), off: vi.fn() }),
  getOption: vi.fn(() => ({ dataZoom: [{ start: 0, end: 100 }] })),
  containPixel: () => false,
  convertFromPixel: () => [0, 0],
}))

vi.mock('echarts/core', async importOriginal => ({
  ...await importOriginal<typeof import('echarts/core')>(), init: () => chart,
}))

// 超过 COMPACT_THRESHOLD(60): 切标的后 dataZoom 一响就会走紧凑态转换, 进而重写 markPoint
const DAYS = Array.from({ length: 62 }, (_, i) =>
  new Date(Date.UTC(2024, 0, 1 + i)).toISOString().slice(0, 10))
const rows = (base: number): OHLC[] =>
  DAYS.map(date => ({ date, open: base, high: base + 1, low: base - 1, close: base, volume: 1 }))

let host: HTMLDivElement
let root: ReturnType<typeof createRoot>

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  chart.handlers = {}
  chart.setOption.mockClear()
  chart.resize.mockClear()
  chart.dispose.mockClear()
  chart.getOption.mockClear()
  chart.on.mockImplementation((name: string, callback: (event?: any) => void) => {
    chart.handlers[name] = callback
  })
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})

afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  vi.unstubAllGlobals()
})

/** 最后一次 setOption 里 K 线的 markPoint (买卖箭头来源) */
function lastMarkPoint(): string {
  const option = chart.setOption.mock.calls.at(-1)?.[0] as any
  const k = option?.series?.find((s: any) => s.name === 'K')
  return JSON.stringify(k?.markPoint ?? null)
}

/** 模拟竖虚线命中某根 K 线 (鼠标在数据区内移动时 echarts 派发的事件) */
async function hoverCandle(index: number) {
  await act(async () => { chart.handlers.updateAxisPointer?.({ axesInfo: [{ value: index }] }) })
}

it('多空线按相邻值逐段变色，平走为红，悬停显示数值且开关独立于均线', async () => {
  expect(OVERLAY_INDICATORS).toContainEqual({ key: 'bull_bear_line', label: '多空线' })
  const data = rows(10).slice(0, 5).map((row, index) => ({
    ...row, bull_bear_line: [10, 12, 9, 9, null][index],
  }))
  const render = async (activeIndicators: string[]) => {
    await act(async () => root.render(
      <EChartsCandlestick data={data} showMA={false} activeIndicators={activeIndicators} />,
    ))
  }
  await render(['bull_bear_line'])
  const option = chart.setOption.mock.calls.at(-1)?.[0] as any
  const line = option.series.find((series: any) => series.name === '多空线')
  expect(line.data).toHaveLength(3)
  const strokes = line.data.map((segment: number[]) => line.renderItem({}, {
    value: (index: number) => segment[index], coord: (value: number[]) => value,
  }).style)
  expect(strokes).toEqual([
    { stroke: '#FF0000', lineWidth: 3 },
    { stroke: '#08FF16', lineWidth: 3 },
    { stroke: '#FF0000', lineWidth: 3 },
  ])
  await hoverCandle(2)
  expect(host.textContent).toContain('多空线:9.00')
  expect([...host.querySelectorAll('span')].find(span => span.textContent === '多空线:9.00')?.style.color)
    .toBe('rgb(8, 255, 22)')
  await hoverCandle(4)
  expect(host.textContent).toContain('多空线:—')
  await render([])
  expect(host.textContent).not.toContain('多空线:')
  expect((chart.setOption.mock.calls.at(-1)?.[0] as any).series.some((series: any) => series.name === '多空线')).toBe(false)
})

it('多空线切股和更新实时尾部后使用当前数值，缺失值不跨空档连线', async () => {
  const render = async (symbol: string, values: (number | null)[]) => {
    await act(async () => root.render(<EChartsCandlestick symbol={symbol} activeIndicators={['bull_bear_line']}
      data={rows(10).slice(0, values.length).map((row, index) => ({ ...row, bull_bear_line: values[index] }))} />))
  }
  await render('600000.SH', [10, 11, 12])
  await render('000001.SZ', [100, null, 90])
  expect(host.textContent).toContain('多空线:90.00')
  expect((chart.setOption.mock.calls.at(-1)?.[0] as any).series.find((series: any) => series.name === '多空线').data).toEqual([])
  await render('000001.SZ', [100, 95, 96])
  expect(host.textContent).toContain('多空线:96.00')
})

it('切标的后响应 dataZoom 仍用当前标的的买卖标记, 不回退到上一只', async () => {
  const render = async (symbol: string, data: OHLC[], markerLabel: string, markerDate: string) => {
    await act(async () => root.render(
      <EChartsCandlestick
        data={data}
        markers={[{ date: markerDate, kind: 'buy', label: markerLabel }]}
        symbol={symbol}
        height={400}
        showInfoBar={false}
        visibleBars="all"
        activeIndicators={['vol']}
      />,
    ))
  }

  await render('600000', rows(10), 'A-BUY', DAYS[10])
  await render('000001', rows(100), 'B-SELL', DAYS[20])

  // 切换标的后图表实例被复用, dataZoom 监听仍是最初注册的那个; 首次 setOption 已是当前标的
  expect(lastMarkPoint()).toContain('B-SELL')

  await act(async () => { chart.handlers.dataZoom?.() })

  expect(lastMarkPoint()).toContain('B-SELL')
  expect(lastMarkPoint()).not.toContain('A-BUY')
})

it('切股后鼠标未离开图表, 竖虚线重新命中即恢复「至今/周期」', async () => {
  const render = async (symbol: string) => {
    await act(async () => root.render(
      <EChartsCandlestick data={rows(10)} symbol={symbol} height={400} visibleBars="all" />,
    ))
  }

  await render('600000')
  const surface = host.firstElementChild as HTMLElement
  await act(async () => { surface.dispatchEvent(new MouseEvent('mouseenter')) })
  await hoverCandle(30)
  expect(host.textContent).toContain('至今')

  // 切股: 上一只的悬停上下文作废, 清掉「至今/周期」
  await render('000001')
  expect(host.textContent).not.toContain('至今')

  // 鼠标没离开图表区 (只是切股), 竖虚线重新命中即恢复, 不靠 mouseenter
  await hoverCandle(20)
  expect(host.textContent).toContain('至今')
  expect(host.textContent).toContain('周期')

  // 移出图表区 → 重新收起
  await act(async () => { surface.dispatchEvent(new MouseEvent('mouseleave')) })
  expect(host.textContent).not.toContain('至今')
})


it('缺口与中点保留颜色、形状、间距、点击日期和悬浮说明，缩放后仍一致', async () => {
  const markers = [
    { date: DAYS[20], kind: 'buy' as const, label: '缺口', description: '缺口回踩\n当日为阳线', color: '#FACC15', symbol: 'arrow' as const, offset: 12 },
    { date: DAYS[20], kind: 'buy' as const, label: '中点', description: '中点回踩\n最低价<断层当天最高价', color: '#A78BFA', symbol: 'diamond' as const, offset: 56 },
  ]
  await act(async () => root.render(<EChartsCandlestick data={rows(10)} markers={markers} visibleBars="all" />))
  const check = () => {
    const option = chart.setOption.mock.calls.at(-1)?.[0] as any
    const points = option.series.find((s: any) => s.name === 'K').markPoint.data
    expect(points.map((p: any) => [p.name, p.symbol, p.symbolOffset, p.itemStyle.color])).toEqual([
      [DAYS[20], 'arrow', [0, 12], '#FACC15'], [DAYS[20], 'diamond', [0, 56], '#A78BFA'],
    ])
    expect(points.map((p: any) => p.label.formatter)).toEqual(['缺口', '中点'])
    expect(points.map((p: any) => p.tooltip.trigger)).toEqual(['item', 'item'])
    expect(points.map((p: any) => p.tooltip.formatter())).toEqual([
      '缺口回踩<br/>当日为阳线', '中点回踩<br/>最低价&lt;断层当天最高价',
    ])
  }
  check()
  await act(async () => { chart.handlers.dataZoom?.() })
  check()
})

it('价格带使用剩余上下沿，旧缺口从窗口左侧延伸，回补后移除且不覆盖已有区间', async () => {
  const render = async (priceGaps: any[]) => {
    await act(async () => root.render(<EChartsCandlestick data={rows(10)} priceGaps={priceGaps}
      ranges={[{ start: DAYS[10], end: DAYS[12], label: '原有区间' }]} />))
  }
  await render([
    { date: '2023-12-01', direction: 'up', lower: 8, upper: 8.5, original_lower: 8, original_upper: 9 },
    { date: DAYS[30], direction: 'down', lower: 11.5, upper: 12, original_lower: 11, original_upper: 12 },
    { date: DAYS[40], direction: 'up', lower: 10, upper: 10, original_lower: 10, original_upper: 11 },
    { date: '2027-01-01', direction: 'up', lower: 8, upper: 9, original_lower: 8, original_upper: 9 },
  ])
  const option = chart.setOption.mock.calls.at(-1)?.[0] as any
  const areas = option.series.find((s: any) => s.name === '缺口区域').markArea
  expect(areas.silent).toBe(false)
  expect(areas.data).toHaveLength(2)
  expect(areas.data.map((a: any) => [a[0].xAxis, a[0].yAxis, a[1].xAxis, a[1].yAxis])).toEqual([
    [DAYS[0], 8, 'max', 8.5], [DAYS[30], 11.5, 'max', 12],
  ])
  expect(areas.data[0][0].tooltip.formatter()).toContain('未回补区间：8.00–8.50')
  expect(option.series.find((s: any) => s.name === 'K').markArea.data[0][0].name).toBe('原有区间')
  await render([])
  expect((chart.setOption.mock.calls.at(-1)?.[0] as any).series.some((s: any) => s.name === '缺口区域')).toBe(false)
})

const boxFixture = (overrides: Partial<BoxOscillation> = {}): BoxOscillation => ({
  id: 'box-1', period: 'daily', level: 'medium', lower: 8, upper: 12, width: 4, width_pct: 50,
  start_date: '2023-12-01', end_date: DAYS[40], observed_until: DAYS[61], confirmed_date: DAYS[20],
  duration_bars: 45, status: 'confirmed', parent_id: null, missing_conditions: [],
  upper_touches: [{ date: '2023-12-01', price: 12, confirmed_date: '2023-12-03' }, { date: DAYS[12], price: 11.9, confirmed_date: DAYS[14] }],
  lower_touches: [{ date: DAYS[5], price: 8.1, confirmed_date: DAYS[7] }, { date: DAYS[18], price: 8, confirmed_date: DAYS[20] }],
  breakout: { status: 'returned', direction: 'up', first_date: DAYS[30], confirmed_date: null },
  events: [{ type: 'breakout_pending', date: DAYS[30], direction: 'up' }, { type: 'returned', date: DAYS[31], direction: 'up' }],
  ...overrides,
})

it('可见范围之前结束的箱体只延伸历史参考线，回访不恢复矩形区域', async () => {
  const historical = boxFixture({
    start_date: '2023-10-01', end_date: '2023-11-29', confirmed_date: '2023-10-20', status: 'broken',
    upper_touches: [], lower_touches: [], events: [],
    breakout: { status: 'confirmed', direction: 'up', first_date: '2023-11-29', confirmed_date: '2023-11-30' },
    revisits: [{ kind: 'touch', date: DAYS[30], boundary: 'upper' }, { kind: 'entered', date: DAYS[31], boundary: 'upper' }],
  })
  await act(async () => root.render(<EChartsCandlestick data={rows(10)} boxes={[historical]} />))
  const option = chart.setOption.mock.calls.at(-1)?.[0] as any
  const overlay = option.series.find((series: any) => series.name === '箱体区域')
  expect(overlay.markArea.data).toEqual([])
  const lowerReference = option.series.find((series: any) => series.name === '箱体历史下沿')
  const upperReference = option.series.find((series: any) => series.name === '箱体历史上沿')
  expect(lowerReference.data).toEqual(DAYS.map(() => 8))
  expect(upperReference.data).toEqual(DAYS.map(() => 12))
  expect(lowerReference.lineStyle.type).toBe('dotted')
  expect(lowerReference.tooltip.formatter()).toContain('虚线不表示箱体仍在延续')
  expect(overlay.markPoint.data.map((point: any) => point.label.formatter)).toEqual(['回访上沿', '再入原区间'])
  expect(overlay.markPoint.data.every((point: any) => !point.label.show && point.emphasis.label.show)).toBe(true)
  expect(overlay.markPoint.data[1].tooltip.formatter()).toContain('不会恢复其震荡状态')
})

it('箱体只填充活跃区段，恢复不跨越沉寂和越界空档，未完成K不延长填充', async () => {
  const active_segments = [
    { id: 'one', start_date: DAYS[20], end_date: DAYS[29], start_reason: 'first_active' as const, end_reason: 'breakout_pending' as const, end_event_date: DAYS[30] },
    { id: 'two', start_date: DAYS[40], end_date: null, start_reason: 'reactivated' as const, end_reason: null, end_event_date: null },
  ]
  await act(async () => root.render(<EChartsCandlestick data={rows(10)} boxes={[boxFixture({ active_segments,
    activity: { state: 'active', state_change_date: DAYS[40], as_of: DAYS[60], upper_age_bars: 5, lower_age_bars: 3,
      roundtrip_age_bars: 2, last_roundtrip_confirmed_date: DAYS[58], reasons: [] } })]}
    ranges={[{ start: DAYS[2], end: DAYS[4], label: '原有区间' }]}
    markers={[{ date: DAYS[10], kind: 'buy', label: '买点' }]}
    priceGaps={[{ date: DAYS[8], direction: 'up', lower: 8.5, upper: 9, original_lower: 8.5, original_upper: 9 }]}
  />))
  const option = chart.setOption.mock.calls.at(-1)?.[0] as any
  const overlay = option.series.find((series: any) => series.name === '箱体区域')
  const areas = overlay.markArea.data
  expect(option.yAxis[0].min({ min: 9.8, max: 10.2 })).toBeCloseTo(7.88)
  expect(option.yAxis[0].max({ min: 9.8, max: 10.2 })).toBeCloseTo(12.12)
  expect(areas.map((area: any) => [area[0].xAxis, area[0].yAxis, area[1].xAxis, area[1].yAxis, area[0].itemStyle.borderType])).toEqual([
    [DAYS[20], 8, DAYS[29], 12, 'solid'],
    [DAYS[40], 8, DAYS[60], 12, 'solid'],
  ])
  expect(areas[0][0].tooltip.formatter()).toContain('活跃区段')
  expect(areas[1][0].tooltip.formatter()).toContain('宽度：4.00（50.00%）')
  expect(areas[1][0].tooltip.formatter()).toContain('结构跨度：45 根日 K')
  expect(overlay.markLine.data.every((line: any) => [8, 12].includes(line[0].yAxis) && line[0].yAxis === line[1].yAxis)).toBe(true)
  const points = overlay.markPoint.data
  expect(points.map((point: any) => point.name)).not.toContain('2023-12-01')
  expect(points.find((point: any) => point.label.formatter === '形成').name).toBe(DAYS[20])
  expect(points.filter((point: any) => point.label.formatter?.startsWith('突破')).map((point: any) => point.label.formatter)).toEqual(['突破待确认'])
  expect(points.find((point: any) => point.name === DAYS[30]).label.show).toBe(false)
  expect(points.find((point: any) => point.name === DAYS[31]).tooltip.formatter()).toContain('回箱')
  expect(points.find((point: any) => point.name === DAYS[12]).tooltip.formatter()).toContain(`触点确认：${DAYS[14]}`)
  expect(option.series.find((series: any) => series.name === 'K').markArea.data[0][0].name).toBe('原有区间')
  expect(option.series.find((series: any) => series.name === 'K').markPoint.data[0].label.formatter).toBe('买点')
  expect(option.series.some((series: any) => series.name === '缺口区域')).toBe(true)
})

it('周月 K 候选保持虚线和未确认触点，切换或关闭箱体会移除旧叠加', async () => {
  const render = async (boxes: BoxOscillation[]) => {
    await act(async () => root.render(<EChartsCandlestick data={rows(10)} boxes={boxes} />))
  }
  await render([boxFixture({
    period: 'weekly', status: 'candidate', confirmed_date: null, level: 'short', end_date: '2027-01-01',
    missing_conditions: ['下沿独立试探不足'], upper_touches: [{ date: DAYS[30], price: 12, confirmed_date: null }],
    breakout: { status: 'none', direction: null, first_date: null, confirmed_date: null }, events: [],
  })])
  const candidate = (chart.setOption.mock.calls.at(-1)?.[0] as any).series.find((series: any) => series.name === '箱体区域')
  expect(candidate.markArea.data).toHaveLength(0)
  const reference = (chart.setOption.mock.calls.at(-1)?.[0] as any).series.find((series: any) => series.name === '箱体历史上沿')
  expect(reference.lineStyle.type).toBe('dotted')
  expect(reference.data).toEqual(DAYS.map(() => 12))
  expect(reference.tooltip.formatter()).toContain('周 K · 小箱体')
  expect(reference.tooltip.formatter()).toContain('尚缺条件：下沿独立试探不足')
  expect(candidate.markPoint.data.find((point: any) => point.name === DAYS[30]).symbol).toBe('emptyCircle')

  await render([boxFixture({ period: 'monthly', level: 'long', status: 'broken', breakout: {
    status: 'confirmed', direction: 'down', first_date: DAYS[39], confirmed_date: DAYS[41],
  }, events: [{ type: 'breakout_confirmed', date: DAYS[41], direction: 'down' }] })])
  const monthly = (chart.setOption.mock.calls.at(-1)?.[0] as any).series.find((series: any) => series.name === '箱体区域')
  const event = monthly.markPoint.data.find((point: any) => point.name === DAYS[41])
  expect(event.tooltip.formatter()).toContain('月 K · 大箱体')
  expect(event.tooltip.formatter()).toContain('方向：向下')
  expect(event.coord).toEqual([DAYS[41], 8])
  await render([])
  expect((chart.setOption.mock.calls.at(-1)?.[0] as any).series.some((series: any) => series.name === '箱体区域')).toBe(false)
})

it('ETF日K读数、主价格轴与多空线使用三位精度，日期轴仍为日期', async () => {
  await act(async () => root.render(<EChartsCandlestick assetType="etf" data={[{ date: '2026-11-05', open: 0.827, high: 0.829, low: 0.826, close: 0.828, ma5: 0.827, bull_bear_line: 0.827 }]} activeIndicators={['bull_bear_line']} />))
  const option = chart.setOption.mock.calls.at(-1)?.[0] as any
  expect(option.yAxis[0].axisLabel.formatter(0.827)).toBe('0.827')
  expect(option.xAxis[0].data).toEqual(['2026-11-05'])
  expect(host.textContent).toContain('0.828')
  expect(host.textContent).toContain('0.827')
})

it('linkedPrice 走增量 setOption，副图高度变更走 resize 不 dispose，dataZoom 直读事件参数不调 getOption', async () => {
  const data = rows(10)
  const indicators = ['vol']
  const nextIndicators = ['vol', 'macd']
  await act(async () => root.render(
    <EChartsCandlestick symbol="600000.SH" data={data} height={400} activeIndicators={indicators} linkedPrice={null} />,
  ))
  chart.setOption.mockClear()
  chart.resize.mockClear()
  chart.dispose.mockClear()

  // 1) 悬停联动价位更新：必须走增量 setOption（无 notMerge=true）
  await act(async () => root.render(
    <EChartsCandlestick symbol="600000.SH" data={data} height={400} activeIndicators={indicators} linkedPrice={10.5} />,
  ))
  expect(chart.setOption).toHaveBeenCalledTimes(1)
  expect(chart.setOption.mock.calls[0][1]).toBeUndefined()
  expect((chart.setOption.mock.calls[0][0] as any).series[0].id).toBe('__linked-price')
  expect((chart.setOption.mock.calls[0][0] as any).series[0].markLine.data[0].yAxis).toBe(10.5)

  // 2) 增加副图改变 chartHeight：走 chart.resize({ height })，严禁 dispose 重建
  await act(async () => root.render(
    <EChartsCandlestick symbol="600000.SH" data={data} height={500} activeIndicators={nextIndicators} linkedPrice={10.5} />,
  ))
  expect(chart.dispose).not.toHaveBeenCalled()
  expect(chart.resize).toHaveBeenCalledWith({ height: 460 })

  // 3) dataZoom 携带 batch 参数时直读，不调用 chart.getOption()
  chart.getOption.mockClear()
  await act(async () => { chart.handlers.dataZoom?.({ batch: [{ start: 10, end: 80 }] }) })
  expect(chart.getOption).not.toHaveBeenCalled()
})
