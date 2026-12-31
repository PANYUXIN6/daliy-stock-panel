import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api, type BoxOscillation, type KlinePeriod } from '@/lib/api'
import { cnToday, isCnTradingHours, shiftCnDate } from '@/lib/format'
import { QK } from '@/lib/queryKeys'

export const KLINE_PERIOD_LABELS: Record<KlinePeriod, string> = { daily: '日K', weekly: '周K', monthly: '月K' }
export const BOX_LEVEL_LABELS = { short: '小箱体', medium: '中箱体', long: '大箱体' } as const
export const BOX_ACTIVITY_LABELS = { active: '活跃', weakening: '证据减弱', historical: '历史参考' } as const
export type BoxLevelFilter = 'all' | BoxOscillation['level']
export type BoxStatusFilter = 'all' | BoxOscillation['status']
export type KlineDateRange = { start: string; end: string }

export function getKlineDefaultRange(): KlineDateRange {
  const end = cnToday()
  return { start: shiftCnDate(end, { months: -6 }), end }
}

/** 周月线保留足够的展示根数；历史回看始终保留调用方的观察截止日。 */
export function klineRangeForPeriod(range: KlineDateRange, period: KlinePeriod): KlineDateRange {
  if (period === 'daily') return range
  if (!range.end || Number.isNaN(new Date(`${range.end}T12:00:00Z`).getTime())) return range
  const start = shiftCnDate(range.end, { months: period === 'weekly' ? -60 : -180 })
  return { start: range.start < start ? range.start : start, end: range.end }
}

export function boxStatusLabel(box: BoxOscillation): string {
  const direction = box.breakout.direction === 'up' ? '向上' : '向下'
  if (box.status === 'broken') return `已${direction}突破`
  if (box.status === 'invalidated') return '结构失效'
  if (box.status === 'candidate') return '形成中候选'
  if (box.breakout.status === 'pending') return `${direction}突破待确认`
  if (box.breakout.status === 'returned') return '已形成 · 越界后回箱'
  return '已形成'
}

function distanceToBox(box: BoxOscillation, close: number): number {
  return Math.max(box.lower - close, close - box.upper, 0)
}

export function useBoxOscillation(symbol: string, range: KlineDateRange, startOverrides?: Partial<Record<KlinePeriod, string>>) {
  const [period, setPeriod] = useState<KlinePeriod>('daily')
  const [enabled, setEnabled] = useState(true)
  const [level, setLevel] = useState<BoxLevelFilter>('all')
  const [status, setStatus] = useState<BoxStatusFilter>('all')
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [showHistory, setShowHistory] = useState(false)
  const expandedRange = klineRangeForPeriod(range, period)
  const requestRange = { ...expandedRange, start: startOverrides?.[period] ?? expandedRange.start }
  const rangeError = !requestRange.start || !requestRange.end ? '请选择完整的起止日期'
    : requestRange.start > requestRange.end ? '起始日期不能晚于截止日期' : null
  const { data: quoteStatus } = useQuery({ queryKey: QK.quoteStatus, queryFn: api.quoteStatus, enabled: false })
  const isTrading = quoteStatus?.is_trading_hours ?? isCnTradingHours()
  const query = useQuery({
    queryKey: QK.klineBoxes(symbol, period, requestRange.start, requestRange.end),
    queryFn: ({ signal }) => period === 'daily'
      ? api.klineBoxes(symbol, period, requestRange, signal, { include_rows: false })
      : api.klineBoxes(symbol, period, requestRange, signal),
    enabled: !!symbol && !rangeError && (enabled || period !== 'daily'),
    staleTime: 30_000,
    refetchInterval: () => {
      const trading = quoteStatus?.is_trading_hours ?? isCnTradingHours()
      return isTrading && trading && requestRange.end >= cnToday() ? 30_000 : false
    },
  })
  const report = !rangeError && !query.isError && query.data?.symbol === symbol && query.data.period === period ? query.data : undefined
  const asOfClose = report?.as_of_close ?? report?.rows.find(row => row.date === report.as_of)?.close
  // 日线主图采用约三周的展示门槛，周月线沿用各自的识别长度。
  const minDisplayBars = report?.config?.min_display_bars ?? Math.max(period === 'daily' ? 15 : 3, report?.config?.min_bars ?? 0)
  const filteredBoxes = useMemo(() => (report?.boxes ?? [])
    .filter(box => box.start_date <= requestRange.end
      && (box.end_date >= requestRange.start || (box.confirmed_date != null && box.observed_until >= requestRange.start))
      && box.duration_bars >= minDisplayBars
      && (level === 'all' || box.level === level) && (status === 'all' || box.status === status))
    .sort((a, b) => (asOfClose == null ? 0 : distanceToBox(a, asOfClose) - distanceToBox(b, asOfClose))
      || a.width - b.width || b.start_date.localeCompare(a.start_date) || a.id.localeCompare(b.id)),
  [report, level, status, minDisplayBars, asOfClose, requestRange.start, requestRange.end])
  const visibleById = new Map(filteredBoxes.map(box => [box.id, box]))
  const nearestBox = report?.active_box_ids?.map(id => visibleById.get(id)).find(box => box != null)
  const selectedBox = filteredBoxes.find(box => box.id === selectedId) ?? nearestBox
    ?? filteredBoxes.find(box => box.confirmed_date != null) ?? filteredBoxes[0]
  const displayedBox = showHistory ? selectedBox : nearestBox
  const boxes = useMemo(() => enabled && displayedBox ? [displayedBox] : [], [enabled, displayedBox])
  const pendingBoxes = filteredBoxes.filter(box => box.status === 'confirmed' && box.breakout.status === 'pending')
  return { period, setPeriod, enabled, setEnabled, level, setLevel, status, setStatus, minDisplayBars,
    nearestBox, selectedBox, setSelectedId, boxes, filteredBoxes, report, query, requestRange, rangeError,
    showHistory, setShowHistory, pendingBoxes }
}

export type BoxOscillationView = ReturnType<typeof useBoxOscillation>
