import { useEffect, useMemo, useRef } from 'react'
import * as echarts from 'echarts/core'
import { CandlestickChart, LineChart } from 'echarts/charts'
import { GridComponent, TooltipComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import { useChartTheme } from '@/lib/theme'
import type { IndexCode, IndexWaveBar, WaveMode } from '@/lib/api'
import { eveningControl } from './EveningFilters'

echarts.use([CandlestickChart, LineChart, GridComponent, TooltipComponent, CanvasRenderer])

export const indexNames: Record<IndexCode, string> = { '000001.SH': '上证指数', '399006.SZ': '创业板指' }
export interface WaveInterval { symbol: IndexCode; start: string; end: string; label: string; pattern?: string; wave?: string; manualStart?: string; manualEnd?: string }

export function waveIntervals(symbol: IndexCode, rows: IndexWaveBar[], mode: WaveMode) {
  const intervals: WaveInterval[] = []
  let previousSegment: string | undefined
  for (const bar of rows) {
    const state = bar[mode]
    const label = state ? `${state.regime} · ${state.pattern} ${state.wave}浪${state.manual ? '（人工）' : ''}` : '待确认'
    const last = intervals.at(-1)
    if (previousSegment === bar.segment && last?.label === label && last.manualStart === state?.start) last.end = bar.date
    else intervals.push({ symbol, start: bar.date, end: bar.date, label, pattern: state?.pattern ?? undefined, wave: state?.wave ?? undefined, manualStart: state?.start, manualEnd: state?.end })
    previousSegment = bar.segment
  }
  return intervals
}

export function IndexWaveChart({ symbol, rows, mode, selected, onSelect }: {
  symbol: IndexCode; rows: IndexWaveBar[]; mode: WaveMode; selected: WaveInterval | null
  onSelect: (interval: WaveInterval | null) => void
}) {
  const ref = useRef<HTMLDivElement>(null)
  const theme = useChartTheme()
  const intervals = useMemo(() => waveIntervals(symbol, rows, mode), [symbol, rows, mode])
  useEffect(() => {
    if (!ref.current || !rows.length) return
    const chart = echarts.init(ref.current)
    const dates = rows.map(b => b.date)
    const lines = new Map<string, [string, number][]>()
    for (const bar of rows) {
      const price = mode === 'causal' ? bar.confirmed_pivot : bar.pivot
      if (price == null) continue
      if (!lines.has(bar.segment)) lines.set(bar.segment, [])
      lines.get(bar.segment)!.push([bar.date, price])
    }
    chart.setOption({
      animation: false,
      grid: { left: 52, right: 14, top: 12, bottom: 27 },
      tooltip: { trigger: 'axis', confine: true, renderMode: 'richText' },
      xAxis: { type: 'category', data: dates, axisLabel: { color: theme.text, hideOverlap: true, formatter: (d: string) => d.slice(5) } },
      yAxis: { type: 'value', scale: true, axisLabel: { color: theme.text }, splitLine: { lineStyle: { color: theme.grid } } },
      series: [
        { type: 'candlestick', name: indexNames[symbol], data: rows.map(b => [b.open, b.close, b.low, b.high]),
          itemStyle: { color: '#c74040', color0: '#2d9b65', borderColor: '#c74040', borderColor0: '#2d9b65' } },
        ...Array.from(lines.values(), data => ({
          type: 'line', name: mode === 'causal' ? '确认日极值' : '已确认极值', data,
          symbolSize: 5, itemStyle: { color: '#c58d36' },
        })),
      ],
    })
    chart.getZr().on('click', e => {
      const pixel = [e.offsetX, e.offsetY]
      if (!chart.containPixel({ gridIndex: 0 }, pixel)) return
      const index = Math.round(chart.convertFromPixel({ xAxisIndex: 0 }, pixel[0]) as number)
      const interval = intervals.find(i => i.start <= dates[index] && dates[index] <= i.end)
      if (interval) onSelect(interval)
    })
    const observer = new ResizeObserver(() => chart.resize())
    observer.observe(ref.current)
    return () => { observer.disconnect(); chart.dispose() }
  }, [rows, mode, symbol, intervals, onSelect, theme])
  return <section className="min-w-0 rounded-lg border border-border bg-surface p-3">
    <div className="flex flex-wrap items-center justify-between gap-2"><h3 className="font-semibold">{indexNames[symbol]}</h3>
      <select className={eveningControl + ' max-w-full'} aria-label={indexNames[symbol] + '波段'} value={selected?.symbol === symbol ? selected.start : ''}
        onChange={e => onSelect(intervals.find(i => i.start === e.target.value) ?? null)}>
        <option value="">全部波段</option>{intervals.map(i => <option key={i.start} value={i.start}>{i.start.slice(5)}～{i.end.slice(5)} {i.label}</option>)}
      </select></div>
    {rows.length ? <div ref={ref} className="h-56 w-full" aria-label={indexNames[symbol] + '日K与波浪连线'} /> : <p className="p-6 text-sm text-muted">区间内缺少正式指数日线</p>}
  </section>
}
