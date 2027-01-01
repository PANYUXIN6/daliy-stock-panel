import { useEffect, useRef } from 'react'
import * as echarts from 'echarts/core'
import { LineChart } from 'echarts/charts'
import { GridComponent, TooltipComponent, LegendComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'

echarts.use([LineChart, GridComponent, TooltipComponent, LegendComponent, CanvasRenderer])
import type { PaperCompareRow } from '@/lib/api'
import { fmtMoney, normalizeBase } from './shared'

const COMPARE_COLORS = ['#3B82F6', '#F59E0B', '#10B981', '#EF4444', '#8B5CF6', '#06B6D4', '#EC4899', '#84CC16']

function usePaperEChart() {
  const elRef = useRef<HTMLDivElement>(null)
  const chartRef = useRef<echarts.ECharts | null>(null)

  useEffect(() => {
    if (!elRef.current) return
    chartRef.current = echarts.init(elRef.current, undefined, { renderer: 'canvas' })
    const onResize = () => chartRef.current?.resize()
    window.addEventListener('resize', onResize)
    const observer = new MutationObserver(() => {
      const darkNow = document.documentElement.classList.contains('dark')
      const axisColor = darkNow ? '#8E8E96' : '#52525B'
      const splitColor = darkNow ? '#353539' : '#E4E4E7'
      chartRef.current?.setOption({
        xAxis: { axisLine: { lineStyle: { color: splitColor } }, axisLabel: { color: axisColor } },
        yAxis: { axisLabel: { color: axisColor }, splitLine: { lineStyle: { color: splitColor } } },
      })
    })
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ['class'] })
    return () => {
      window.removeEventListener('resize', onResize)
      observer.disconnect()
      chartRef.current?.dispose()
      chartRef.current = null
    }
  }, [])

  return { elRef, chartRef }
}

export function NavChart({ nav }: { nav: Array<{ date: string; nav: number; benchmark_close?: number }> }) {
  const { elRef, chartRef } = usePaperEChart()

  useEffect(() => {
    const chart = chartRef.current
    if (!chart) return
    const dark = document.documentElement.classList.contains('dark')
    const axisColor = dark ? '#8E8E96' : '#52525B'
    const splitColor = dark ? '#353539' : '#E4E4E7'
    chart.setOption({
      grid: { left: 56, right: 16, top: 16, bottom: 28 },
      tooltip: { trigger: 'axis', valueFormatter: (v: number) => fmtMoney(v) },
      xAxis: { type: 'category', data: nav.map(n => n.date), axisLine: { lineStyle: { color: splitColor } }, axisLabel: { color: axisColor, fontSize: 10 } },
      yAxis: { type: 'value', scale: true, axisLabel: { color: axisColor, fontSize: 10, formatter: (v: number) => fmtMoney(v, 0) }, splitLine: { lineStyle: { color: splitColor } } },
      series: [
        { name: '虚拟账户', type: 'line', data: normalizeBase(nav.map(n => n.nav)), showSymbol: false, lineStyle: { color: '#8B5CF6', width: 2 }, areaStyle: { color: 'rgba(139, 92, 246, 0.08)' } },
        ...(nav.some(n => n.benchmark_close) ? [{ name: '沪深300', type: 'line' as const, data: normalizeBase(nav.map(n => n.benchmark_close)), showSymbol: false, lineStyle: { color: dark ? '#8E8E96' : '#52525B', width: 1.5, type: 'dashed' as const } }] : []),
      ],
      legend: { top: 0, right: 0, textStyle: { color: axisColor, fontSize: 10 }, itemWidth: 14 },
    })
  }, [nav, chartRef])

  return <div ref={elRef} className="h-48 w-full" />
}

export function CompareChart({ rows }: { rows: PaperCompareRow[] }) {
  const { elRef, chartRef } = usePaperEChart()

  useEffect(() => {
    const chart = chartRef.current
    if (!chart) return
    const dark = document.documentElement.classList.contains('dark')
    const axisColor = dark ? '#8E8E96' : '#52525B'
    const splitColor = dark ? '#353539' : '#E4E4E7'
    chart.setOption({
      grid: { left: 52, right: 16, top: 30, bottom: 26 },
      tooltip: { trigger: 'axis', valueFormatter: (v: number) => v?.toFixed(4) },
      xAxis: { type: 'time', axisLine: { lineStyle: { color: splitColor } }, axisLabel: { color: axisColor, fontSize: 10 } },
      yAxis: { type: 'value', scale: true, axisLabel: { color: axisColor, fontSize: 10, formatter: (v: number) => v.toFixed(2) }, splitLine: { lineStyle: { color: splitColor } } },
      legend: { top: 0, right: 0, textStyle: { color: axisColor, fontSize: 10 }, itemWidth: 14 },
      series: rows.map((r, i) => ({
        name: r.name,
        type: 'line' as const,
        showSymbol: r.nav.length <= 1,
        symbolSize: 7,
        data: r.nav.map(n => [n.date, Number((n.nav / (r.nav[0]?.nav || 1)).toFixed(4))]),
        lineStyle: { color: COMPARE_COLORS[i % COMPARE_COLORS.length], width: 2 },
        itemStyle: { color: COMPARE_COLORS[i % COMPARE_COLORS.length] },
      })),
    })
  }, [rows, chartRef])

  return <div ref={elRef} className="h-56 w-full" />
}

export function NavSpark({ nav }: { nav: Array<{ date: string; nav: number }> }) {
  const pts = nav.map(n => n.nav).filter(v => v > 0).slice(-30)
  if (pts.length < 2) return <span className="block text-center text-[11px] text-muted">—</span>
  const w = 84, h = 24, pad = 2
  const min = Math.min(...pts)
  const max = Math.max(...pts)
  const span = max - min || 1
  const step = (w - pad * 2) / (pts.length - 1)
  const up = pts[pts.length - 1] >= pts[0]
  const d = pts
    .map((v, i) => `${(pad + i * step).toFixed(1)},${(h - pad - ((v - min) / span) * (h - pad * 2)).toFixed(1)}`)
    .join(' ')
  return (
    <svg width={w} height={h} className="mx-auto block" aria-hidden>
      <polyline points={d} fill="none" stroke={up ? '#F04438' : '#12B76A'} strokeWidth="1.5" strokeLinejoin="round" strokeLinecap="round" />
    </svg>
  )
}
