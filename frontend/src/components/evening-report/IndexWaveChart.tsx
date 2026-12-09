import { useEffect, useRef } from 'react'
import * as echarts from 'echarts/core'
import { CandlestickChart, LineChart } from 'echarts/charts'
import { GridComponent, TooltipComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import { useChartTheme } from '@/lib/theme'
import type { IndexCode, IndexWaveBar, WaveMode } from '@/lib/api'

echarts.use([CandlestickChart, LineChart, GridComponent, TooltipComponent, CanvasRenderer])

export const indexNames: Record<IndexCode, string> = { '000001.SH': '上证指数', '399006.SZ': '创业板指' }

export function IndexWaveChart({ symbol, rows, mode = 'causal', asOf }: {
  symbol: IndexCode; rows: IndexWaveBar[]; mode?: WaveMode; asOf?: string
}) {
  const ref = useRef<HTMLDivElement>(null)
  const theme = useChartTheme()
  const cutoff = asOf ?? rows.at(-1)?.date
  const latest = rows.at(-1)?.[mode]
  const badge = latest ? `${latest.regime} · ${latest.pattern} ${latest.wave}浪${latest.manual ? '（人工）' : ''}` : '待确认'
  useEffect(() => {
    if (!ref.current || !rows.length) return
    const chart = echarts.init(ref.current)
    const dates = rows.map(b => b.date)
    const byDate = new Map(rows.map(b => [b.date, b]))
    const pivotVisible = (bar: IndexWaveBar) =>
      bar.pivot != null && (mode !== 'causal' || (bar.confirmed_at != null && cutoff != null && bar.confirmed_at <= cutoff))
    const lines = new Map<string, [string, number][]>()
    for (const bar of rows) {
      if (!pivotVisible(bar)) continue
      if (!lines.has(bar.segment)) lines.set(bar.segment, [])
      lines.get(bar.segment)!.push([bar.date, bar.pivot!])
    }
    chart.setOption({
      animation: false,
      grid: { left: 52, right: 14, top: 12, bottom: 27 },
      tooltip: {
        trigger: 'axis',
        confine: true,
        renderMode: 'richText',
        formatter: (params: unknown) => {
          const list = Array.isArray(params) ? params : []
          const first = list[0] as { axisValue?: string; dataIndex?: number } | undefined
          const bar = (first?.axisValue ? byDate.get(first.axisValue) : undefined)
            ?? (first?.dataIndex !== undefined ? rows[first.dataIndex] : undefined)
          if (!bar) return ''
          const state = bar[mode]
          const wave = state ? `${state.regime} · ${state.pattern} ${state.wave}浪${state.manual ? '（人工）' : ''}` : '待确认'
          const parts = [
            `${bar.date}  ${wave}`,
            `开 ${bar.open.toFixed(2)}  收 ${bar.close.toFixed(2)}  高 ${bar.high.toFixed(2)}  低 ${bar.low.toFixed(2)}`,
          ]
          if (pivotVisible(bar)) {
            parts.push(`波浪拐点 ${bar.pivot!.toFixed(2)}${bar.confirmed_at ? `（确认日 ${bar.confirmed_at}）` : ''}`)
          }
          return parts.join('\n')
        },
      },
      xAxis: { type: 'category', data: dates, axisLabel: { color: theme.text, hideOverlap: true, formatter: (d: string) => d.slice(5) } },
      yAxis: { type: 'value', scale: true, axisLabel: { color: theme.text }, splitLine: { lineStyle: { color: theme.grid } } },
      series: [
        { type: 'candlestick', name: indexNames[symbol], data: rows.map(b => [b.open, b.close, b.low, b.high]),
          itemStyle: { color: '#c74040', color0: '#2d9b65', borderColor: '#c74040', borderColor0: '#2d9b65' } },
        ...Array.from(lines.values(), data => ({
          type: 'line', name: '已确认极值', data,
          symbolSize: 5, itemStyle: { color: '#c58d36' },
        })),
      ],
    })
    const observer = new ResizeObserver(() => chart.resize())
    observer.observe(ref.current)
    return () => { observer.disconnect(); chart.dispose() }
  }, [rows, mode, symbol, cutoff, theme])
  return <section className="min-w-0 rounded-lg border border-border bg-surface p-3">
    <div className="flex flex-wrap items-baseline justify-between gap-2">
      <h3 className="font-semibold">{indexNames[symbol]}</h3>
      <span className="text-xs text-secondary">{badge}</span>
    </div>
    {rows.length ? <div ref={ref} className="h-56 w-full" aria-label={indexNames[symbol] + '日K与波浪连线'} /> : <p className="p-6 text-sm text-muted">区间内缺少正式指数日线</p>}
  </section>
}
