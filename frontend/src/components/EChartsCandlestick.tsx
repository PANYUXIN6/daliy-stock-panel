import { useEffect, useRef, useCallback, useMemo } from 'react'
import { chartTheme, getTheme, useTheme } from '@/lib/theme'
import { fmtPct, pricePrecision } from '@/lib/format'
import * as echarts from 'echarts'
import type { ECharts, EChartsOption } from 'echarts'
import type { BoxOscillation, PriceGap } from '@/lib/api'
import { buildBullBearLineSeries, BULL_BEAR_UP, BULL_BEAR_DOWN } from '@/lib/bullBearLine'

export interface OHLC {
  date: string
  open: number
  high: number
  low: number
  close: number
  volume?: number
  ma5?: number | null
  ma10?: number | null
  ma20?: number | null
  ma60?: number | null
  bull_bear_line?: number | null
  macd_dif?: number | null
  macd_dea?: number | null
  macd_hist?: number | null
  rsi_6?: number | null
  rsi_14?: number | null
  rsi_24?: number | null
  kdj_k?: number | null
  kdj_d?: number | null
  kdj_j?: number | null
  boll_upper?: number | null
  boll_lower?: number | null
}

export interface ChartMarker {
  date: string
  kind: 'buy' | 'sell' | 'neutral'
  label?: string
  /** 标记的悬浮说明，纯文本，支持换行。 */
  description?: string
  /** 若为 true，标记放在蜡烛上方（如涨停连板标签）。 */
  above?: boolean
  /** 自定义标签颜色，覆盖默认的 kind 对应色。 */
  color?: string
  symbol?: 'arrow' | 'diamond'
  offset?: number
}

export interface ChartRange {
  start: string
  end: string
  label?: string
  color?: string
}

export interface ChartPriceLine {
  value: number
  label?: string
  color?: string
  start?: string
  end?: string
}

export interface StockInfo {
  name?: string
  total_shares?: number
  float_shares?: number
  /** 扩展数据（key: configId__fieldName），来自 klineDaily 的 ext_columns */
  ext?: Record<string, unknown>
}

export interface VolumeCompareConfig {
  enabled: boolean
  days: number
}

interface SubChartContext {
  compact: boolean
  volumeCompare: VolumeCompareConfig
}

/** 子图定义 */
export interface SubChartDef {
  key: string
  label: string
  /** 子图固定高度 px */
  height: number
  /** 构建 series 数组 */
  buildSeries: (data: OHLC[], context: SubChartContext) => any[]
  /** 构建信息栏文字 (当前数据行 -> 显示内容) */
  buildInfo: (d: OHLC | null) => { label: string; color: string; value: string }[]
  /** Y 轴特殊配置 */
  yAxisConfig?: Record<string, any>
}

// ===== 成交量 N 日均量 =====
function volMaN(data: OHLC[], n: number): (number | null)[] {
  const result: (number | null)[] = []
  for (let i = 0; i < data.length; i++) {
    if (i < n - 1) { result.push(null); continue }
    let sum = 0
    for (let j = i - n + 1; j <= i; j++) sum += data[j].volume ?? 0
    result.push(sum / n)
  }
  return result
}

function fmtVol(v: number | null | undefined): string {
  if (v == null) return '—'
  if (v >= 1e8) return (v / 1e8).toFixed(2) + '亿'
  if (v >= 1e4) return (v / 1e4).toFixed(0) + '万'
  return v.toFixed(0)
}

function volumeRatioAt(data: OHLC[], index: number, days: number): number | null {
  const window = Math.max(1, Math.min(20, Math.round(days)))
  if (index < window) return null
  let sum = 0
  for (let offset = 1; offset <= window; offset++) {
    const volume = data[index - offset]?.volume
    if (volume == null || !Number.isFinite(volume)) return null
    sum += volume
  }
  const average = sum / window
  const current = data[index]?.volume
  if (current == null || !Number.isFinite(current) || average <= 0) return null
  return current / average
}

function fmtVolumeRatio(value: number | null, digits = 2): string {
  return value == null ? '—' : `${value.toFixed(digits)}x`
}

export const SUB_CHARTS: SubChartDef[] = [
  {
    key: 'vol',
    label: '成交量',
    height: 84,
    yAxisConfig: { min: 0 },
    buildSeries: (data, context) => {
      const ma5Data = volMaN(data, 5)
      const ma10Data = volMaN(data, 10)
      const compareDays = context.volumeCompare.days
      return [
        {
          name: '成交量',
          type: 'bar',
          data: data.map((d, index) => {
            const ratio = volumeRatioAt(data, index, compareDays)
            return {
              value: d.volume ?? 0,
              volumeRatioLabel: ratio == null ? '' : fmtVolumeRatio(ratio, 1),
              itemStyle: {
                color: d.close >= d.open ? 'rgba(240,68,56,0.6)' : 'rgba(18,183,106,0.6)',
              },
            }
          }),
          barWidth: '60%',
          label: {
            show: context.volumeCompare.enabled && !context.compact,
            position: 'top',
            distance: 2,
            color: CT().text,
            fontSize: 8,
            fontFamily: 'JetBrains Mono, monospace',
            formatter: (params: any) => params.data?.volumeRatioLabel ?? '',
          },
          labelLayout: { hideOverlap: true },
          animation: false,
        },
        {
          name: 'VOL5',
          type: 'line',
          data: ma5Data,
          smooth: true, symbol: 'none', animation: false,
          lineStyle: { width: 1, color: '#FACC15' },
          itemStyle: { color: '#FACC15' },
        },
        {
          name: 'VOL10',
          type: 'line',
          data: ma10Data,
          smooth: true, symbol: 'none', animation: false,
          lineStyle: { width: 1, color: '#8B5CF6' },
          itemStyle: { color: '#8B5CF6' },
        },
      ]
    },
    buildInfo: (d) => {
      if (!d) return []
      return [
        { label: '量', color: d.close >= d.open ? '#C74040' : '#2D9B65', value: fmtVol(d.volume) },
      ]
    },
  },
  {
    key: 'macd',
    label: 'MACD',
    height: 72,
    buildSeries: (data) => [
      {
        name: 'DIF',
        type: 'line',
        data: data.map(d => d.macd_dif != null ? Number(d.macd_dif) : '-'),
        smooth: true, symbol: 'none', animation: false,
        lineStyle: { width: 1, color: '#FACC15' },
        itemStyle: { color: '#FACC15' },
      },
      {
        name: 'DEA',
        type: 'line',
        data: data.map(d => d.macd_dea != null ? Number(d.macd_dea) : '-'),
        smooth: true, symbol: 'none', animation: false,
        lineStyle: { width: 1, color: '#8B5CF6' },
        itemStyle: { color: '#8B5CF6' },
      },
      {
        name: 'MACD',
        type: 'bar',
        data: data.map(d => {
          const v = d.macd_hist
          if (v == null) return '-'
          return {
            value: Number(v),
            itemStyle: { color: Number(v) >= 0 ? 'rgba(240,68,56,0.6)' : 'rgba(18,183,106,0.6)' },
          }
        }),
        barWidth: '40%',
        animation: false,
      },
    ],
    buildInfo: (d) => {
      if (!d) return []
      return [
        { label: 'DIF', color: '#FACC15', value: d.macd_dif != null ? d.macd_dif.toFixed(3) : '—' },
        { label: 'DEA', color: '#8B5CF6', value: d.macd_dea != null ? d.macd_dea.toFixed(3) : '—' },
        { label: 'MACD', color: d.macd_hist != null && d.macd_hist >= 0 ? '#C74040' : '#2D9B65', value: d.macd_hist != null ? d.macd_hist.toFixed(3) : '—' },
      ]
    },
  },
  {
    key: 'rsi',
    label: 'RSI',
    height: 72,
    yAxisConfig: { min: 0, max: 100 },
    buildSeries: (data) => [
      {
        name: 'RSI6',
        type: 'line',
        data: data.map(d => d.rsi_6 != null ? Number(d.rsi_6) : '-'),
        smooth: true, symbol: 'none', animation: false,
        lineStyle: { width: 1, color: '#FACC15' },
        itemStyle: { color: '#FACC15' },
      },
      {
        name: 'RSI14',
        type: 'line',
        data: data.map(d => d.rsi_14 != null ? Number(d.rsi_14) : '-'),
        smooth: true, symbol: 'none', animation: false,
        lineStyle: { width: 1, color: '#3B82F6' },
        itemStyle: { color: '#3B82F6' },
      },
      {
        name: 'RSI24',
        type: 'line',
        data: data.map(d => d.rsi_24 != null ? Number(d.rsi_24) : '-'),
        smooth: true, symbol: 'none', animation: false,
        lineStyle: { width: 1, color: '#8B5CF6' },
        itemStyle: { color: '#8B5CF6' },
      },
    ],
    buildInfo: (d) => {
      if (!d) return []
      return [
        { label: 'RSI6', color: '#FACC15', value: d.rsi_6 != null ? d.rsi_6.toFixed(1) : '—' },
        { label: 'RSI14', color: '#3B82F6', value: d.rsi_14 != null ? d.rsi_14.toFixed(1) : '—' },
        { label: 'RSI24', color: '#8B5CF6', value: d.rsi_24 != null ? d.rsi_24.toFixed(1) : '—' },
      ]
    },
  },
  {
    key: 'kdj',
    label: 'KDJ',
    height: 72,
    buildSeries: (data) => [
      {
        name: 'K',
        type: 'line',
        data: data.map(d => d.kdj_k != null ? Number(d.kdj_k) : '-'),
        smooth: true, symbol: 'none', animation: false,
        lineStyle: { width: 1, color: '#FACC15' },
        itemStyle: { color: '#FACC15' },
      },
      {
        name: 'D',
        type: 'line',
        data: data.map(d => d.kdj_d != null ? Number(d.kdj_d) : '-'),
        smooth: true, symbol: 'none', animation: false,
        lineStyle: { width: 1, color: '#3B82F6' },
        itemStyle: { color: '#3B82F6' },
      },
      {
        name: 'J',
        type: 'line',
        data: data.map(d => d.kdj_j != null ? Number(d.kdj_j) : '-'),
        smooth: true, symbol: 'none', animation: false,
        lineStyle: { width: 1, color: '#8B5CF6' },
        itemStyle: { color: '#8B5CF6' },
      },
    ],
    buildInfo: (d) => {
      if (!d) return []
      return [
        { label: 'K', color: '#FACC15', value: d.kdj_k != null ? d.kdj_k.toFixed(1) : '—' },
        { label: 'D', color: '#3B82F6', value: d.kdj_d != null ? d.kdj_d.toFixed(1) : '—' },
        { label: 'J', color: '#8B5CF6', value: d.kdj_j != null ? d.kdj_j.toFixed(1) : '—' },
      ]
    },
  },
]

/** 主图叠加指标 (画在 K 线上方, 不占副图空间) */
export const OVERLAY_INDICATORS: { key: string; label: string }[] = [
  { key: 'boll', label: 'BOLL' },
  { key: 'bull_bear_line', label: '多空线' },
]

interface Props {
  assetType?: 'stock' | 'etf' | 'index'
  data: OHLC[]
  markers?: ChartMarker[]
  ranges?: ChartRange[]
  priceLines?: ChartPriceLine[]
  priceGaps?: PriceGap[]
  boxes?: BoxOscillation[]
  height?: number
  showMA?: boolean
  showInfoBar?: boolean
  showMarkers?: boolean
  onToggleMarkers?: () => void
  stockInfo?: StockInfo
  symbol?: string
  linkedPrice?: number | null
  onDateClick?: (date: string) => void
  onPriceDoubleClick?: (price: number, currentPrice: number) => void
  /** 默认可见蜡烛根数, 默认 60; 'all' = 初始适配显示全部返回数据 */
  visibleBars?: number | 'all'
  /** 已激活的子图 key 列表 (含 vol, 按点击顺序) */
  activeIndicators?: string[]
  /** 成交量柱相对前 N 个交易日均量的显示设置 */
  volumeCompare?: VolumeCompareConfig
  /** 加入自选日 (北京时间 YYYY-MM-DD); 有值且落在当前区间内时, 主图画一条「自选」竖虚线 */
  addedDate?: string | null
}

// 序列颜色 (双主题通用); 画布轴/网格/文字等主题相关色走 CT() 动态取
const THEME = {
  bull: '#C74040',
  bear: '#2D9B65',
  bullAlpha: 'rgba(240,68,56,0.7)',
  bearAlpha: 'rgba(18,183,106,0.7)',
  ma5: '#A1A1AA',
  ma10: '#3B82F6',
  ma20: '#F97316',
  ma60: '#8B5CF6',
  bg: 'transparent',
}

/** 当前主题的图表调色板 (buildOption/信息栏在渲染时调用; 主题切换由组件 effect 触发重建)。 */
const CT = () => chartTheme(getTheme())

/** 可见蜡烛超过此数量时，涨停/炸板标签切换为小圆点。 */
const COMPACT_THRESHOLD = 60

/** 加入自选日竖线颜色 (蓝色虚线, 与同花顺的标注观感一致) */
const ADDED_DATE_COLOR = '#3B82F6'

function bullBearInfoHTML(data: OHLC[], index: number, digits = 2): string {
  const value = data[index]?.bull_bear_line
  const previous = data[index - 1]?.bull_bear_line
  const color = value != null && previous != null && value < previous ? BULL_BEAR_DOWN : BULL_BEAR_UP
  const label = value != null && Number.isFinite(value) ? value.toFixed(digits) : '—'
  return `<span style="color:${color}">多空线:${label}</span>`
}

/** 子图上方信息栏高度 (px) */
const INFO_BAR_H = 16
/** 子图之间的间距 (px) */
const SUB_GAP_PX = 4

function buildSubInfoGraphics(
  data: OHLC[],
  infoIdx: number,
  activeIndicators: string[],
  subStartTop: number,
  volumeCompare: VolumeCompareConfig,
): any[] {
  const d = infoIdx >= 0 && infoIdx < data.length ? data[infoIdx] : null
  const graphics: any[] = []
  let curTop = subStartTop

  activeIndicators.forEach((key) => {
    const def = SUB_CHARTS.find(s => s.key === key)
    if (!def) return

    const items = def.buildInfo(d)
    if (def.key === 'vol' && d) {
      const calcVolMa = (n: number) => {
        if (infoIdx < n - 1) return null
        let sum = 0
        for (let j = infoIdx - n + 1; j <= infoIdx; j++) sum += data[j].volume ?? 0
        return sum / n
      }
      const vol5 = calcVolMa(5)
      const vol10 = calcVolMa(10)
      items.push({ label: 'VOL5', color: '#FACC15', value: fmtVol(vol5) })
      items.push({ label: 'VOL10', color: '#8B5CF6', value: fmtVol(vol10) })
      if (volumeCompare.enabled) {
        const ratio = volumeRatioAt(data, infoIdx, volumeCompare.days)
        items.push({
          label: `量比${volumeCompare.days}`,
          color: ratio != null && ratio >= 1 ? '#C74040' : '#2D9B65',
          value: fmtVolumeRatio(ratio),
        })
      }
    }

    // 每个元素加固定 id，确保 ECharts 增量更新时能正确匹配
    graphics.push({
      id: `sub-sep-${key}`,
      type: 'line',
      shape: { x1: 0, y1: curTop, x2: 2000, y2: curTop },
      style: { stroke: CT().border, lineWidth: 1 },
      silent: true, z: 0,
    })
    graphics.push({
      id: `sub-label-${key}`,
      type: 'text',
      style: {
        text: def.label,
        x: 4, y: curTop + 4,
        fill: '#8E8E96',
        fontSize: 10, fontFamily: 'JetBrains Mono, monospace',
        fontWeight: 'bold',
      },
      silent: true, z: 10,
    })

    const richTextParts: string[] = []
    const rich: Record<string, any> = {}
    items.forEach((item, idx) => {
      const styleKey = `s${idx}`
      richTextParts.push(`{${styleKey}|${item.label}:${item.value}}`)
      rich[styleKey] = {
        fill: item.color,
        fontSize: 10,
        fontFamily: 'JetBrains Mono, monospace',
      }
    })
    graphics.push({
      id: `sub-val-${key}`,
      type: 'text',
      right: 24,
      style: {
        text: richTextParts.join(`{gap|  }`),
        y: curTop + 3,
        rich: {
          gap: { fill: 'transparent', fontSize: 10 },
          ...rich,
        },
        fontSize: 10,
        fontFamily: 'JetBrains Mono, monospace',
        textAlign: 'right',
        textVerticalAlign: 'top',
      },
      silent: true, z: 10,
    })

    curTop += INFO_BAR_H + def.height + SUB_GAP_PX
  })

  return graphics
}

function markerTooltip(description?: string) {
  if (!description) return undefined
  return {
    trigger: 'item' as const,
    confine: true,
    backgroundColor: CT().tooltipBg,
    borderColor: CT().border,
    borderWidth: 1,
    textStyle: { color: CT().tooltipText, fontSize: 12, lineHeight: 20 },
    formatter: () => echarts.format.encodeHTML(description).replace(/\n/g, '<br/>'),
  }
}

function buildBoxOscillationSeries(boxes: BoxOscillation[] | undefined, dates: string[], dateIndexMap: Map<string, number>) {
  if (!boxes?.length || !dates.length) return []
  const areas: any[] = []
  const lines: any[] = []
  const points: any[] = []
  const references: any[] = []
  const periodLabels = { daily: '日 K', weekly: '周 K', monthly: '月 K' }
  const levelLabels = { short: '小箱体', medium: '中箱体', long: '大箱体' }
  const statusLabels = { candidate: '形成中', confirmed: '已形成', broken: '已突破', invalidated: '已失效' }
  const breakoutLabels = { none: '尚未越界', pending: '突破待确认', confirmed: '突破已确认', returned: '已回箱' }
  const colors = getTheme() === 'dark'
    ? { short: '#38BDF8', medium: '#2DD4BF', long: '#A78BFA' }
    : { short: '#0284C7', medium: '#0D9488', long: '#7C3AED' }
  const fills = { short: 'rgba(56,189,248,0.07)', medium: 'rgba(45,212,191,0.07)', long: 'rgba(167,139,250,0.07)' }

  for (const box of boxes) {
    if (box.upper <= box.lower || box.start_date > dates[dates.length - 1]) continue
    if (box.observed_until < dates[0]) continue

    const color = box.status === 'invalidated' ? CT().text : colors[box.level]
    const precision = box.lower.toFixed(2) === box.upper.toFixed(2) ? 4 : 2
    const title = `${periodLabels[box.period]} · ${levelLabels[box.level]}`
    const description = [
      title,
      `状态：${statusLabels[box.status]}`,
      `上下沿：${box.lower.toFixed(precision)}–${box.upper.toFixed(precision)}`,
      `宽度：${box.width.toFixed(precision)}（${box.width_pct.toFixed(2)}%）`,
      `结构跨度：${box.duration_bars} 根${periodLabels[box.period]}，不代表连续活跃`,
      `独立试探：上沿 ${box.upper_touches.length} 次 / 下沿 ${box.lower_touches.length} 次`,
      `结构起点：${box.start_date}`,
      `首次确认：${box.confirmed_date ?? '尚未确认'}`,
      `观察截止：${box.observed_until}`,
      `箱体终点：${box.end_date}`,
      `突破状态：${breakoutLabels[box.breakout.status]}${box.breakout.direction ? `（${box.breakout.direction === 'up' ? '向上' : '向下'}）` : ''}`,
      ...(box.breakout.first_date ? [`本轮越界：${box.breakout.first_date}`] : []),
      ...(box.breakout.confirmed_date ? [`突破确认：${box.breakout.confirmed_date}`] : []),
      ...(box.missing_conditions.length ? [`尚缺条件：${box.missing_conditions.join('、')}`] : []),
      ...(box.parent_id ? ['嵌套：此箱体位于另一箱体内部，突破状态单独判断。'] : []),
    ].join('\n')

    const addSegment = (start: string, end: string) => {
      const lineStyle = { color, type: 'solid', width: 1.5, opacity: 0.9 }
      const tooltip = markerTooltip(`${description}\n活跃区段：${start}–${end}；只填充当时有近期往返证据的区间。`)
      areas.push([
        {
          name: title, xAxis: start, yAxis: box.lower,
          itemStyle: { color: fills[box.level], borderColor: color, borderWidth: 1, borderType: lineStyle.type },
          label: { show: false }, tooltip,
        },
        { xAxis: end, yAxis: box.upper },
      ])
      for (const value of [box.lower, box.upper]) {
        lines.push([
          { xAxis: start, yAxis: value },
          { xAxis: end, yAxis: value, lineStyle, label: { show: false }, tooltip },
        ])
      }
    }

    // 旧响应缺少区段时只显示参考，不把结构成立自动解释成全程活跃。
    for (const segment of box.active_segments ?? []) {
      const until = segment.end_date ?? box.activity?.as_of ?? box.observed_until
      const start = dates.find(date => date >= segment.start_date)
      const end = [...dates].reverse().find(date => date <= until)
      if (start && end && start <= end) addSegment(start, end)
    }

    if (box.status !== 'confirmed' || box.activity?.state !== 'active' || box.breakout.status === 'pending') {
      const historyStart = dates.find(date => date >= box.start_date)
      const historyEnd = [...dates].reverse().find(date => date <= box.observed_until)
      if (historyStart && historyEnd && historyStart <= historyEnd) {
        for (const [side, value] of [['下沿', box.lower], ['上沿', box.upper]] as const) {
          // markLine要求两个端点同时在dataZoom内，会丢失从窗口外延伸的历史边界。
          // 使用有日期的普通线段，随可见K一起裁剪，保持参考线可见。
          references.push({
            id: `box-reference:${box.id}:${side}`, name: `箱体历史${side}`, type: 'line',
            data: dates.map(date => date >= historyStart && date <= historyEnd ? value : null),
            symbol: 'none', connectNulls: false, animation: false, xAxisIndex: 0, yAxisIndex: 0,
            lineStyle: { color, type: 'dotted', width: 1, opacity: 0.5 },
            tooltip: markerTooltip(`${title} · ${box.status === 'candidate' ? '形成中候选' : '历史边界参考'}\n${description}\n虚线不表示箱体仍在延续；历史区间，非当前震荡。`),
          })
        }
      }
    }

    for (const [side, touches] of [['上沿', box.upper_touches], ['下沿', box.lower_touches]] as const) {
      for (const touch of touches) {
        if (!dateIndexMap.has(touch.date)) continue
        points.push({
          name: touch.date, coord: [touch.date, touch.price],
          symbol: touch.confirmed_date ? 'circle' : 'emptyCircle', symbolSize: 6,
          itemStyle: { color }, label: { show: false },
          tooltip: markerTooltip(`${title} · ${side}独立试探\n发生日期：${touch.date}\n触点价格：${touch.price.toFixed(precision)}\n触点确认：${touch.confirmed_date ?? '等待后续 K 线确认'}`),
        })
      }
    }
    if (box.confirmed_date && dateIndexMap.has(box.confirmed_date)) {
      points.push({
        name: box.confirmed_date, coord: [box.confirmed_date, box.upper], symbol: 'diamond', symbolSize: 9,
        symbolOffset: [0, -8], itemStyle: { color },
        label: { show: true, formatter: '形成', position: 'top', color, fontSize: 10 },
        tooltip: markerTooltip(`${title} · 首次确认\n${description}\n形成事件只从此日可用。`),
      })
    }
    for (const event of box.events) {
      if (!dateIndexMap.has(event.date)) continue
      const up = event.direction === 'up'
      const eventLabel = event.type === 'returned' ? '回箱' : event.type === 'breakout_confirmed' ? '突破确认' : '突破待确认'
      const eventColor = event.type === 'returned' ? color : up ? THEME.bull : THEME.bear
      points.push({
        name: event.date, coord: [event.date, up ? box.upper : box.lower],
        symbol: event.type === 'returned' ? 'diamond' : 'triangle', symbolSize: 9,
        symbolRotate: up ? 0 : 180, symbolOffset: [0, up ? -10 : 10], itemStyle: { color: eventColor },
        label: { show: event.type === 'breakout_confirmed', formatter: eventLabel, position: up ? 'top' : 'bottom', color: eventColor, fontSize: 10 },
        emphasis: { label: { show: true } },
        tooltip: markerTooltip(`${title} · ${eventLabel}\n事件日期：${event.date}\n方向：${up ? '向上' : '向下'}\n${description}`),
      })
    }
    for (const visit of box.revisits ?? []) {
      if (!dateIndexMap.has(visit.date)) continue
      const upper = visit.boundary === 'upper'
      const label = visit.kind === 'entered' ? '再入原区间' : `回访${upper ? '上' : '下'}沿`
      points.push({
        name: visit.date, coord: [visit.date, upper ? box.upper : box.lower],
        symbol: 'emptyDiamond', symbolSize: 9, symbolOffset: [0, upper ? -10 : 10],
        itemStyle: { color }, label: { show: false, formatter: label, position: upper ? 'top' : 'bottom', color, fontSize: 10 },
        emphasis: { label: { show: true } },
        tooltip: markerTooltip(`${title} · ${label}\n回访日期：${visit.date}\n原箱体于 ${box.breakout.confirmed_date} 突破结束；本次回访不会恢复其震荡状态。`),
      })
    }
  }

  if (!areas.length && !lines.length && !points.length && !references.length) return []
  return [{
    id: 'box-oscillation-overlay', name: '箱体区域', type: 'line', data: [], symbol: 'none', animation: false,
    xAxisIndex: 0, yAxisIndex: 0,
    markArea: { silent: false, data: areas, animation: false },
    markLine: { silent: false, symbol: 'none', data: lines, animation: false },
    markPoint: { data: points, animation: false, labelLayout: { hideOverlap: true } },
  }, ...references]
}

function buildLinkedPriceMarkLine(linkedPrice: number | null | undefined, digits: number) {
  return {
    silent: true,
    symbol: 'none',
    animation: false,
    data: linkedPrice != null ? [{
      yAxis: linkedPrice,
      lineStyle: { color: '#3B82F6', type: 'dashed', width: 1, opacity: 0.7 },
      label: {
        show: true,
        formatter: linkedPrice.toFixed(digits),
        position: 'insideEndTop',
        color: '#3B82F6',
        fontSize: 10,
        fontFamily: 'JetBrains Mono, monospace',
        backgroundColor: CT().tooltipBg,
        borderColor: '#3B82F6',
        borderWidth: 1,
        padding: [1, 4],
        borderRadius: 2,
      },
      symbol: 'none',
    }] : [],
  }
}

function buildOption(
  data: OHLC[],
  dates: string[],
  dateIndexMap: Map<string, number>,
  markers: ChartMarker[] | undefined,
  ranges: ChartRange[] | undefined,
  priceLines: ChartPriceLine[] | undefined,
  showMA: boolean,
  compact: boolean,
  activeIndicators: string[],
  containerHeight: number,
  infoIdx: number,
  linkedPrice: number | null | undefined,
  volumeCompare: VolumeCompareConfig,
  addedDate: string | null | undefined,
  priceGaps: PriceGap[] | undefined,
  boxes: BoxOscillation[] | undefined,
  digits = 2,
): EChartsOption {
  const candleData = data.map(d => [d.open, d.close, d.low, d.high])

  const hasMA = showMA && data.some(d => d.ma5 != null || d.ma10 != null || d.ma20 != null || d.ma60 != null)

  const markPointData: any[] = []
  if (markers && markers.length > 0) {
    for (const m of markers) {
      const idx = dateIndexMap.get(m.date)
      if (idx == null) continue
      const d = data[idx]
      const isBuy = m.kind === 'buy'
      const isSell = m.kind === 'sell'
      const tooltip = markerTooltip(m.description)

      if (m.above) {
        const dotColor = m.color ?? (isBuy ? '#FACC15' : CT().text)
        if (compact) {
          markPointData.push({
            name: m.date, coord: [m.date, d.high], tooltip,
            symbol: 'circle', symbolSize: 4, symbolOffset: [0, -10],
            itemStyle: { color: dotColor, cursor: 'pointer' },
            label: { show: false }, z: 100, zlevel: 10,
          })
        } else {
          markPointData.push({
            name: m.date, coord: [m.date, d.high], tooltip,
            symbol: 'circle', symbolSize: 12, symbolOffset: [0, -2],
            itemStyle: { color: 'transparent' },
            label: {
              show: true, formatter: m.label ?? '', position: 'top', distance: 0,
              color: dotColor, fontSize: 10, fontWeight: 'normal',
              fontFamily: 'JetBrains Mono, monospace',
            },
            z: 100, zlevel: 10,
          })
        }
      } else {
        markPointData.push({
          name: m.date, tooltip,
          coord: [m.date, isBuy ? d.low : d.high],
          symbol: m.symbol ?? 'arrow', symbolSize: 12,
          symbolRotate: isBuy ? 0 : 180,
          symbolOffset: [0, m.offset ?? (isBuy ? '60%' : '-60%')],
          itemStyle: { color: m.color ?? (isBuy ? THEME.bull : isSell ? THEME.bear : CT().text) },
          label: {
            show: !!m.label, formatter: m.label ?? '',
            position: isBuy ? 'bottom' : 'top', distance: 8,
            color: CT().text, fontSize: 10,
            fontFamily: 'JetBrains Mono, monospace',
          },
        })
      }
    }
  }

  // ====== 布局计算 ======
  const left = 60
  const right = 20
  const topPad = 8
  const candleBottomPad = 22

  let subTotalH = 0
  const activeSubDefs: SubChartDef[] = []
  activeIndicators.forEach(key => {
    const def = SUB_CHARTS.find(s => s.key === key)
    if (!def) return
    activeSubDefs.push(def)
    subTotalH += INFO_BAR_H + def.height
  })
  if (activeSubDefs.length > 0) subTotalH += activeSubDefs.length * SUB_GAP_PX

  const candleAvail = Math.max(containerHeight - topPad - candleBottomPad - subTotalH, 100)

  const grids: any[] = []
  const xAxes: any[] = []
  const yAxes: any[] = []
  const series: any[] = []
  const xAxisIndices: number[] = []

  // 只有实际展示的箱体参与缩放；历史参考未开启时不会压缩当前价格视图。
  const priceLineValues = [...(priceLines ?? []).map(line => line.value), ...(boxes ?? []).flatMap(box => [box.lower, box.upper])]
    .filter(value => Number.isFinite(value) && value > 0)
  const axisMin = priceLineValues.length > 0
    ? ({ min, max }: { min: number; max: number }) => {
        const nextMin = Math.min(min, ...priceLineValues)
        const nextMax = Math.max(max, ...priceLineValues)
        return nextMin - Math.max((nextMax - nextMin) * 0.03, nextMax * 0.001)
      }
    : undefined
  const axisMax = priceLineValues.length > 0
    ? ({ min, max }: { min: number; max: number }) => {
        const nextMin = Math.min(min, ...priceLineValues)
        const nextMax = Math.max(max, ...priceLineValues)
        return nextMax + Math.max((nextMax - nextMin) * 0.03, nextMax * 0.001)
      }
    : undefined

  // ===== grid 0: K线主图 =====
  grids.push({ left, right, top: topPad, height: candleAvail })
  xAxes.push({
    type: 'category', data: dates, boundaryGap: true,
    axisLine: { lineStyle: { color: CT().border } },
    axisLabel: { color: CT().text, fontSize: 10, fontFamily: 'JetBrains Mono, monospace' },
    axisTick: { show: false },
    splitLine: { show: false },
  })
  yAxes.push({
    scale: true,
    min: axisMin,
    max: axisMax,
    // 上下各留 3% 边距: 防止最高/最低点的蜡烛贴边, 涨停/炸板标签被遮挡
    boundaryGap: [0.03, 0.03],
    splitArea: { show: false },
    axisLine: { show: false }, axisTick: { show: false },
    splitLine: { lineStyle: { color: CT().grid } },
    axisLabel: { color: CT().text, fontSize: 10, fontFamily: 'JetBrains Mono, monospace', formatter: (value: number) => value.toFixed(digits) },
    axisPointer: { label: { precision: digits } },
  })
  xAxisIndices.push(0)

  const markAreaData = (ranges ?? [])
    .filter(r => dateIndexMap.has(r.start) && dateIndexMap.has(r.end))
    .map(r => ([
      {
        name: r.label ?? '',
        xAxis: r.start,
        itemStyle: { color: r.color ?? 'rgba(59,130,246,0.08)' },
        label: {
          show: !!r.label,
          position: 'insideTop',
          distance: 8,
          color: CT().tooltipText,
          backgroundColor: CT().tooltipBg,
          borderColor: 'rgba(59,130,246,0.35)',
          borderWidth: 1,
          borderRadius: 4,
          padding: [2, 6],
          fontSize: 10,
          fontFamily: 'JetBrains Mono, monospace',
        },
      },
      { xAxis: r.end },
    ]))

  const markLineData: any[] = (priceLines ?? [])
    .filter(line => Number.isFinite(line.value))
    .map(line => {
      const lineStyle = {
        color: line.color ?? CT().text,
        type: 'dashed' as const,
        width: 1,
        opacity: 0.92,
      }
      const label = {
        show: !!line.label,
        formatter: line.label ?? '',
        position: 'insideEndTop' as const,
        color: line.color ?? CT().text,
        backgroundColor: CT().tooltipBg,
        borderRadius: 4,
        padding: [2, 6],
        fontSize: 10,
        fontFamily: 'JetBrains Mono, monospace',
      }
      if (line.start && line.end && dateIndexMap.has(line.start) && dateIndexMap.has(line.end)) {
        return [
          { xAxis: line.start, yAxis: line.value },
          { xAxis: line.end, yAxis: line.value, lineStyle, label, symbol: 'none' },
        ]
      }
      return { yAxis: line.value, lineStyle, label, symbol: 'none' }
    })

  series.push({
    name: 'K', type: 'candlestick', data: candleData,
    animation: false,
    itemStyle: {
      color: THEME.bull, color0: THEME.bear,
      borderColor: THEME.bull, borderColor0: THEME.bear,
      cursor: 'pointer',
    },
    markPoint: markPointData.length > 0 ? { data: markPointData, animation: false } : undefined,
    markArea: markAreaData.length > 0 ? { silent: true, data: markAreaData } : undefined,
    markLine: markLineData.length > 0 ? { silent: true, symbol: 'none', data: markLineData, animation: false } : undefined,
  })
  // 独立静默序列承载分时联动价位线，悬停更新走增量 setOption 避免整图重绘
  series.push({
    id: '__linked-price',
    name: '__linked-price',
    type: 'line',
    data: [],
    silent: true,
    animation: false,
    tooltip: { show: false },
    markLine: buildLinkedPriceMarkLine(linkedPrice, digits),
  })

  const gapAreas = (priceGaps ?? []).filter(gap => gap.date <= dates[dates.length - 1] && gap.upper > gap.lower).map(gap => {
    const up = gap.direction === 'up'
    const label = up ? '向上缺口' : '向下缺口'
    const precision = gap.lower.toFixed(2) === gap.upper.toFixed(2) ? 4 : 2
    const range = `${gap.lower.toFixed(precision)}–${gap.upper.toFixed(precision)}`
    const color = up ? (getTheme() === 'dark' ? '#FACC15' : '#D97706') : (getTheme() === 'dark' ? '#38BDF8' : '#0284C7')
    const description = `${label}\n形成日期：${gap.date}\n未回补区间：${range}\n原始区间：${gap.original_lower.toFixed(precision)}–${gap.original_upper.toFixed(precision)}\n部分回补收窄，完全回补后隐藏；按日线最高/最低价判断。`
    return [{
      name: `${label} ${range}`,
      xAxis: gap.date < dates[0] ? dates[0] : gap.date, yAxis: gap.lower,
      itemStyle: {
        color: up ? 'rgba(250,204,21,0.12)' : 'rgba(56,189,248,0.12)',
        borderColor: color, borderWidth: 1, borderType: 'dashed',
      },
      label: { show: false }, tooltip: markerTooltip(description),
    }, { xAxis: 'max', yAxis: gap.upper }]
  })
  if (gapAreas.length) series.push({
    name: '缺口区域', type: 'line', data: [], animation: false, symbol: 'none',
    markArea: { silent: false, data: gapAreas, animation: false },
  })

  series.push(...buildBoxOscillationSeries(boxes, dates, dateIndexMap))

  if (hasMA) {
    const maLine = (key: keyof OHLC, color: string, name: string) => ({
      name, type: 'line',
      data: data.map(d => (d[key] != null ? Number(d[key]) : '-')),
      smooth: true, symbol: 'none', animation: false,
      silent: true,
      lineStyle: { width: 1, color }, itemStyle: { color },
    })
    series.push(maLine('ma5', THEME.ma5, 'MA5'))
    series.push(maLine('ma10', THEME.ma10, 'MA10'))
    series.push(maLine('ma20', THEME.ma20, 'MA20'))
    series.push(maLine('ma60', THEME.ma60, 'MA60'))
  }

  if (activeIndicators.includes('bull_bear_line')) {
    series.push(buildBullBearLineSeries(data.map(row => row.bull_bear_line)))
  }

  // 加入自选日标注: 蓝色竖虚线从该根K线的下沿连到主图底端的「自选」标签。
  // 用 custom series 而非 markLine: 两端要贴网格底边, 而 y 轴随 dataZoom 动态定界,
  // 静态 option 里算不出底边价格; markLine 的坐标是数据坐标, 越界值会让整条线被丢弃。
  //
  // 加入日不一定有K线 (周末/节假日加入, 或当天数据尚未落盘), 此时回落到 <= 加入日的
  // 最近交易日 —— 与「加入以来」的基准日同口径, 竖线所在那天的收盘价正是基准价。
  // 仍落在当前区间外 (例如半年前加入) 才不画, 由弹窗工具栏「自选于 …」文字兜底。
  const addedIdx = (() => {
    if (!addedDate) return undefined
    const exact = dateIndexMap.get(addedDate)
    if (exact != null) return exact
    let last: number | undefined  // dates 升序, 取最后一个 <= addedDate 的类目
    for (let i = 0; i < dates.length; i += 1) {
      if (dates[i] > addedDate) break
      last = i
    }
    return last
  })()
  if (addedIdx != null && data[addedIdx]) {
    // 标签内留白四边各 4px (两个汉字 @10px ≈ 20x10 → 框 28x18);
    // 整个框再离图表下边框留 8px margin
    const BADGE_PAD = 4
    const BADGE_W = 20 + BADGE_PAD * 2
    const BADGE_H = 10 + BADGE_PAD * 2
    const BADGE_MARGIN_BOTTOM = 8
    series.push({
      name: 'addedDateMark',
      type: 'custom',
      xAxisIndex: 0, yAxisIndex: 0,
      silent: true, animation: false, z: 3,
      data: [[addedIdx, data[addedIdx].low]],
      renderItem: (params: any, api: any) => {
        const cs = params.coordSys
        const [x, lowY] = api.coord([api.value(0), api.value(1)])
        const badgeTop = cs.y + cs.height - BADGE_H - BADGE_MARGIN_BOTTOM
        return {
          type: 'group',
          children: [
            {
              type: 'line',
              // 该根K线下沿低于标签时 (贴底的长下影) 夹到标签顶, 避免线段反向
              shape: { x1: x, y1: Math.min(lowY, badgeTop), x2: x, y2: badgeTop },
              style: { stroke: ADDED_DATE_COLOR, lineWidth: 1, lineDash: [4, 3] },
            },
            {
              type: 'rect',
              shape: { x: x - BADGE_W / 2, y: badgeTop, width: BADGE_W, height: BADGE_H, r: 2 },
              style: { fill: CT().tooltipBg, stroke: ADDED_DATE_COLOR, lineWidth: 1 },
            },
            {
              type: 'text',
              style: {
                text: '自选', x, y: badgeTop + BADGE_H / 2, fill: ADDED_DATE_COLOR,
                font: '10px JetBrains Mono, monospace',
                textAlign: 'center', textVerticalAlign: 'middle',
              },
            },
          ],
        }
      },
    })
  }

  // BOLL 布林带 — 需在 activeIndicators 中激活
  const showBOLL = activeIndicators.includes('boll') && data.some(d => d.boll_upper != null || d.boll_lower != null)
  if (showBOLL) {
    const bollLine = (key: keyof OHLC, color: string, name: string) => ({
      name, type: 'line',
      data: data.map(d => (d[key] != null ? Number(d[key]) : '-')),
      smooth: true, symbol: 'none', animation: false,
      silent: true,
      lineStyle: { width: 1, color, type: 'dashed' as const }, itemStyle: { color },
    })
    series.push(bollLine('boll_upper', '#E879F9', 'BOLL上'))
    series.push(bollLine('boll_lower', '#E879F9', 'BOLL下'))
  }

  // ===== 子图区域 =====
  let curTop = topPad + candleAvail + candleBottomPad

  activeSubDefs.forEach((def, i) => {
    const gridIdx = i + 1
    const xAxisIdx = i + 1
    const yAxisIdx = i + 1

    const chartTop = curTop + INFO_BAR_H
    grids.push({
      left, right,
      top: chartTop,
      height: def.height,
      show: true,
      borderColor: CT().grid,
      borderWidth: 1,
    })

    xAxes.push({
      type: 'category', gridIndex: gridIdx, data: dates, boundaryGap: true,
      axisLine: { show: false }, axisLabel: { show: false },
      axisTick: { show: false }, splitLine: { show: false },
      axisPointer: { label: { show: false } },
    })

    const isFixedRange = !!def.yAxisConfig
    yAxes.push({
      scale: !isFixedRange,
      ...(isFixedRange ? def.yAxisConfig : {}),
      gridIndex: gridIdx,
      splitNumber: 2,
      axisLine: { show: false }, axisTick: { show: false },
      splitLine: { lineStyle: { color: CT().grid } },
      axisLabel: {
        show: true, color: CT().text, fontSize: 9,
        fontFamily: 'JetBrains Mono, monospace',
      },
    })

    xAxisIndices.push(xAxisIdx)

    const subSeries = def.buildSeries(data, { compact, volumeCompare })
    subSeries.forEach((s: any) => {
      series.push({ ...s, xAxisIndex: xAxisIdx, yAxisIndex: yAxisIdx })
    })

    curTop += INFO_BAR_H + def.height + SUB_GAP_PX
  })

  // 子图信息栏 graphic
  const subStartTop = topPad + candleAvail + candleBottomPad
  const infoGraphics = buildSubInfoGraphics(data, infoIdx, activeIndicators, subStartTop, volumeCompare)

  return {
    animation: false,
    backgroundColor: THEME.bg,
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'cross', crossStyle: { color: CT().crosshair } },
      backgroundColor: 'transparent',
      borderWidth: 0,
      textStyle: { fontSize: 0 },
      formatter: () => '',
    },
    axisPointer: {
      link: [{ xAxisIndex: 'all' }],
      label: {
        backgroundColor: CT().crosshairLabelBg,
        fontFamily: 'JetBrains Mono, monospace',
        fontSize: 10,
      },
    },
    graphic: infoGraphics.length > 0 ? infoGraphics : undefined,
    grid: grids,
    xAxis: xAxes,
    yAxis: yAxes,
    dataZoom: [
      {
        type: 'inside',
        xAxisIndex: xAxisIndices,
        start: 0,
        end: 100,
        moveOnMouseMove: true,
        zoomOnMouseWheel: true,
      },
    ],
    series,
  }
}


const EMPTY_INDICATORS: string[] = []
const DEFAULT_VOLUME_COMPARE: VolumeCompareConfig = { enabled: true, days: 1 }

export function EChartsCandlestick({
  assetType,
  data,
  markers,
  ranges,
  priceLines,
  priceGaps,
  boxes,
  height = 480,
  showMA = true,
  showInfoBar = true,
  showMarkers: showMarkersProp = true,
  onToggleMarkers: _onToggleMarkers,
  stockInfo,
  symbol: _symbol,
  linkedPrice,
  onDateClick,
  onPriceDoubleClick,
  visibleBars = 60,
  activeIndicators = EMPTY_INDICATORS,
  volumeCompare = DEFAULT_VOLUME_COMPARE,
  addedDate,
}: Props) {
  const digits = pricePrecision(assetType)
  const hoverSurfaceRef = useRef<HTMLDivElement>(null)
  const containerRef = useRef<HTMLDivElement>(null)
  const chartRef = useRef<ECharts | null>(null)
  const dataRef = useRef(data)
  dataRef.current = data
  const onDateClickRef = useRef(onDateClick)
  onDateClickRef.current = onDateClick
  const onPriceDoubleClickRef = useRef(onPriceDoubleClick)
  onPriceDoubleClickRef.current = onPriceDoubleClick
  const linkedPriceRef = useRef(linkedPrice)
  linkedPriceRef.current = linkedPrice
  const prevLinkedPriceRef = useRef<number | null | undefined>(linkedPrice)
  // 主题: buildOption/信息栏内部通过 CT() 动态取调色板, 这里只负责切换时触发重建
  const theme = useTheme()

  // --- 全部用 ref，避免高频交互触发 React 重渲染 ---
  const infoIdxRef = useRef<number>(data.length - 1)
  const compactRef = useRef(false)
  const userZoomRef = useRef<{ start: number; end: number } | null>(null)
  // dataZoom 监听只在图表创建时注册一次, 直接调用会一直执行「创建那次渲染」的 updateCompactPresentation:
  // 它的 data/dateIndexMap/markers 停在旧标的, 会把上一只的买卖标记 merge 回新标的图上。
  // 与 dataRef/getInfoBarHTMLRef 同法, 经 ref 取最新一次渲染的函数。
  const updateCompactPresentationRef = useRef<() => void>(() => {})
  // 竖虚线(crosshair)是否可见: 控制信息栏「至今」字段的显隐。鼠标移出图表区即 false。
  const hoverActiveRef = useRef(false)

  // 需要在闭包中访问最新值的变量 — 先声明占位，后面赋值
  const activeIndicatorsRef = useRef(activeIndicators)
  activeIndicatorsRef.current = activeIndicators
  const volumeCompareRef = useRef(volumeCompare)
  volumeCompareRef.current = volumeCompare
  const chartHeightRef = useRef(300)
  const subTotalHRef = useRef(0)
  const getInfoBarHTMLRef = useRef<() => string>(() => '')

  // 强制刷新信息栏 DOM 的回调
  const infoBarRef = useRef<HTMLDivElement>(null)
  const triggerInfoBarUpdate = useRef(() => {
    const idx = infoIdxRef.current
    const curData = dataRef.current
    const d = idx >= 0 && idx < curData.length ? curData[idx] : null
    if (!d) return
    const chart = chartRef.current
    if (!chart) return
    const subStartTop = chartHeightRef.current - subTotalHRef.current
    const infoGraphics = buildSubInfoGraphics(
      curData,
      idx,
      activeIndicatorsRef.current,
      subStartTop,
      volumeCompareRef.current,
    )
    if (infoGraphics.length > 0) {
      chart.setOption({ graphic: infoGraphics }, { lazyUpdate: true })
    }
  }).current

  // 计算子图总高度
  const activeSubDefs = activeIndicators
    .map(key => SUB_CHARTS.find(s => s.key === key))
    .filter((d): d is SubChartDef => !!d)

  let subTotalH = 0
  activeSubDefs.forEach(def => { subTotalH += INFO_BAR_H + def.height })
  if (activeSubDefs.length > 0) subTotalH += activeSubDefs.length * SUB_GAP_PX

  const mainInfoBarH = showInfoBar ? 40 : 0
  const minCandleH = 120

  const chartHeight = Math.max(height - mainInfoBarH, 8 + minCandleH + 14 + subTotalH)
  chartHeightRef.current = chartHeight
  subTotalHRef.current = subTotalH

  // 预计算 date→index Map (O(1) 查找)
  const dates = useMemo(() => data.map(d => d.date), [data])
  const dateIndexMap = useMemo(() => {
    const m = new Map<string, number>()
    dates.forEach((d, i) => m.set(d, i))
    return m
  }, [dates])

  // dataZoom 初始范围: 'all' = 显示整段数据, 否则取末尾 visibleBars 根
  const initialZoom = useMemo(() => {
    const start = visibleBars === 'all'
      ? 0
      : Math.max(0, 100 - (visibleBars / Math.max(data.length, 1)) * 100)
    return { start, end: 100 }
  }, [visibleBars, data.length])

  // ===== 信息栏 HTML 内容 (基于 infoIdxRef.current) =====
  const getInfoBarHTML = useCallback(() => {
    let idx = infoIdxRef.current
    let d = idx >= 0 && idx < data.length ? data[idx] : null
    // fallback: 如果当前 idx 无数据，取最后一根 K 线
    if (!d && data.length > 0) {
      idx = data.length - 1
      d = data[idx]
    }
    if (!d) return ''
    const prev = idx > 0 ? data[idx - 1] : null
    const chg = prev ? d.close - prev.close : 0
    const isUp = chg >= 0
    const clr = isUp ? THEME.bull : THEME.bear
    const floatShares = stockInfo?.float_shares
    const turnoverRate = floatShares && d.volume ? (d.volume * 100 / floatShares * 100) : null

    let html = `<div style="display:flex;align-items:center;gap:6px;padding:0 8px;font:11px 'JetBrains Mono',monospace;select:none;min-height:20px;flex-wrap:wrap">`
    html += `<span style="color:${CT().text}">${d.date}</span>`
    html += `<span style="color:${CT().text}">开</span>`
    html += `<span style="color:${d.open >= d.close ? THEME.bear : THEME.bull}">${d.open.toFixed(digits)}</span>`
    html += `<span style="color:${CT().text}">高</span>`
    html += `<span style="color:${THEME.bull}">${d.high.toFixed(digits)}</span>`
    html += `<span style="color:${CT().text}">低</span>`
    html += `<span style="color:${THEME.bear}">${d.low.toFixed(digits)}</span>`
    html += `<span style="color:${CT().text}">收</span>`
    html += `<span style="color:${clr};font-weight:600">${d.close.toFixed(digits)}</span>`
    // 涨跌幅 (收盘后, 换手前; 和收间隔一些距离)
    if (prev) {
      const chgPct = (chg / prev.close * 100)
      html += `<span style="color:${clr};margin-left:8px">${isUp ? '+' : ''}${chgPct.toFixed(2)}%</span>`
    }
    if (turnoverRate != null) {
      html += `<span style="color:${CT().text}">换手</span>`
      html += `<span style="color:${CT().text}">${turnoverRate.toFixed(2)}%</span>`
    }
    // 至今: 仅当竖虚线(crosshair)在图上且鼠标悬停某根 K 线时显示。
    // 最新价取最后一根K线收盘 (后端 _maybe_inject_live_candle 盘中注入实时价, 收盘后即最近收盘)。
    // 基准取该K线昨收(前一日收盘), 与同花顺及全市场涨幅口径一致; 数据第一根K线无昨收则跳过。
    if (hoverActiveRef.current && prev && Number.isFinite(prev.close) && prev.close > 0) {
      const latestPrice = data[data.length - 1].close
      if (Number.isFinite(latestPrice)) {
        const sinceRatio = (latestPrice - prev.close) / prev.close
        const sinceClr = sinceRatio >= 0 ? THEME.bull : THEME.bear
        html += `<span style="color:${CT().text}">至今</span>`
        html += `<span style="color:${sinceClr}">${fmtPct(sinceRatio)}</span>`
        // 周期数: 从该K线(含)到最新一根K线共多少根; 悬停最后一根时为 1
        html += `<span style="color:${CT().text}">周期 ${data.length - idx}</span>`
      }
    }
    html += `</div>`

    // 第二行: 均线与主图指标
    if (showMA || activeIndicators.includes('bull_bear_line')) {
      html += `<div style="display:flex;align-items:center;gap:10px;padding:0 8px;font:11px 'JetBrains Mono',monospace;select:none;min-height:20px;flex-wrap:wrap">`
      if (showMA) {
        if (d.ma5 != null) html += `<span style="color:${THEME.ma5}">MA5:${Number(d.ma5).toFixed(digits)}</span>`
        if (d.ma10 != null) html += `<span style="color:${THEME.ma10}">MA10:${Number(d.ma10).toFixed(digits)}</span>`
        if (d.ma20 != null) html += `<span style="color:${THEME.ma20}">MA20:${Number(d.ma20).toFixed(digits)}</span>`
        if (d.ma60 != null) html += `<span style="color:${THEME.ma60}">MA60:${Number(d.ma60).toFixed(digits)}</span>`
        if (d.boll_upper != null && activeIndicators.includes('boll')) {
          html += `<span style="color:#E879F9">BOLL:${Number(d.boll_upper).toFixed(digits)}/${Number(d.ma20).toFixed(digits)}/${Number(d.boll_lower).toFixed(digits)}</span>`
        }
      }
      if (activeIndicators.includes('bull_bear_line')) html += bullBearInfoHTML(data, idx, digits)
      html += `</div>`
    }

    return html
  }, [data, stockInfo, showMA, activeIndicators, digits])
  getInfoBarHTMLRef.current = getInfoBarHTML

  // data/symbol 变化时重置 infoIdx:
  // symbol(_symbol) 进依赖是必要的——预取切股到同长度邻股时 data.length 不变,
  // 但悬停上下文来自上一只股票, 必须清掉 hoverActiveRef 以免「至今/周期」残留显示。
  // (同一股的实时刷新 symbol 不变, 不触发, 悬停位置与「至今」保持实时)
  useEffect(() => {
    infoIdxRef.current = data.length - 1
    compactRef.current = false
    userZoomRef.current = null
    // 新数据无悬停上下文, 隐藏「至今」; 下次鼠标移动时由 updateAxisPointer 重新置位
    hoverActiveRef.current = false
  }, [_symbol, data.length])

  // ===== 初始化 chart（仅挂载/卸载时创建与销毁，高度变更走 resize 避免闪烁重建） =====
  useEffect(() => {
    const el = containerRef.current
    const hoverEl = hoverSurfaceRef.current
    if (!el || !hoverEl) return

    const chart = echarts.init(el, undefined, { renderer: 'canvas' })
    chartRef.current = chart

    // 信息栏内容由本组件直接写 innerHTML; 悬停显隐与悬停 K 线变化共用这一处写入口
    const writeInfoBar = () => {
      const infoEl = infoBarRef.current
      if (!infoEl) return
      const html = getInfoBarHTMLRef.current()
      if (html) infoEl.innerHTML = html  // 只在有内容时更新
    }

    // 切换悬停态; 返回是否翻转, 翻转后由调用方重绘
    const setHoverActive = (active: boolean) => {
      if (active === hoverActiveRef.current) return false
      hoverActiveRef.current = active
      return true
    }

    // The outer chart surface stays under the pointer when the info bar wraps and
    // pushes the canvas down, so hover visibility cannot oscillate at that boundary.
    const handlePointerEnter = () => { if (setHoverActive(true)) writeInfoBar() }
    const handlePointerLeave = () => { if (setHoverActive(false)) writeInfoBar() }
    hoverEl.addEventListener('mouseenter', handlePointerEnter)
    hoverEl.addEventListener('mouseleave', handlePointerLeave)

    // 鼠标移动 → 只更新 ref + DOM，不触发 React re-render
    // 设计原则: 找不到有效数据时保持上次显示，永远不清空信息栏。
    chart.on('updateAxisPointer', (event: any) => {
      const axesInfo = event.axesInfo
      const d = dataRef.current
      // 竖虚线是否正落在某根有效 K 线上 (鼠标在图表数据区内)
      let foundIdx = -1
      if (axesInfo) {
        for (const info of Object.values(axesInfo)) {
          const val = (info as any)?.value
          if (val == null) continue
          const idx = typeof val === 'number' ? val : d.findIndex(x => x.date === val)
          if (idx >= 0 && idx < d.length) { foundIdx = idx; break }
        }
      }
      if (foundIdx < 0) return
      const idxChanged = infoIdxRef.current !== foundIdx
      if (idxChanged) infoIdxRef.current = foundIdx
      // 竖虚线命中 K 线即悬停成立: 切股后竖虚线重画而鼠标没离开图表区, 等不到 mouseenter, 靠这里复显
      const hoverResumed = setHoverActive(true)
      if (idxChanged || hoverResumed) writeInfoBar()
      // 更新子图 graphic (仅悬停 K 线变化时; 纯显隐切换不影响副图)
      if (idxChanged) triggerInfoBarUpdate()
    })

    chart.on('click', (params: any) => {
      if (params.componentType === 'markPoint' && params.name) {
        onDateClickRef.current?.(params.name)
        return
      }
      if (params.seriesName !== 'K' || params.dataIndex == null) return
      const d = dataRef.current
      const idx = params.dataIndex
      if (idx >= 0 && idx < d.length) {
        onDateClickRef.current?.(d[idx].date)
      }
    })

    const handlePriceDoubleClick = (event: { offsetX: number; offsetY: number }) => {
      const pixel: [number, number] = [event.offsetX, event.offsetY]
      if (!chart.containPixel({ gridIndex: 0 }, pixel)) return
      const coordinate = chart.convertFromPixel({ xAxisIndex: 0, yAxisIndex: 0 }, pixel)
      const price = Array.isArray(coordinate) ? Number(coordinate[1]) : NaN
      const currentPrice = dataRef.current[dataRef.current.length - 1]?.close
      if (Number.isFinite(price) && price > 0 && Number.isFinite(currentPrice) && currentPrice > 0) {
        onPriceDoubleClickRef.current?.(price, currentPrice)
      }
    }
    chart.getZr().on('dblclick', handlePriceDoubleClick)

    // dataZoom → 优先直读事件参数避免 chart.getOption() 深拷贝；缺失时再回退读取
    // compact 变化时需要增量更新 markPoint
    chart.on('dataZoom', (params?: any) => {
      const batchItem = params?.batch?.[0] ?? params
      let start = typeof batchItem?.start === 'number' ? batchItem.start : undefined
      let end = typeof batchItem?.end === 'number' ? batchItem.end : undefined
      if (start === undefined || end === undefined) {
        const opt = chart.getOption() as any
        const zoom = opt?.dataZoom?.[0]
        if (!zoom) return
        start = zoom.start
        end = zoom.end
      }
      userZoomRef.current = { start, end }

      const d = dataRef.current
      const total = d.length
      const visibleCount = Math.round(total * (end - start) / 100)
      const newCompact = visibleCount > COMPACT_THRESHOLD
      if (newCompact !== compactRef.current) {
        compactRef.current = newCompact
        updateCompactPresentationRef.current()
      }
    })

    const ro = new ResizeObserver(() => { chart.resize() })
    ro.observe(el)

    return () => {
      chart.off('updateAxisPointer')
      chart.off('click')
      chart.off('dataZoom')
      hoverEl.removeEventListener('mouseenter', handlePointerEnter)
      hoverEl.removeEventListener('mouseleave', handlePointerLeave)
      chart.getZr().off('dblclick', handlePriceDoubleClick)
      ro.disconnect()
      chart.dispose()
      chartRef.current = null
    }
  }, []) // eslint-disable-line react-hooks/exhaustive-deps

  // 副图增减导致高度变化时仅就地 resize，不销毁重建 ECharts 实例
  useEffect(() => {
    chartRef.current?.resize({ height: chartHeight })
  }, [chartHeight])

  // 缩放跨过紧凑阈值时，仅增量更新标签，不重建整张图。
  function updateCompactPresentation() {
    const chart = chartRef.current
    if (!chart) return
    const mkrs = showMarkersProp ? markers : undefined
    const compact = compactRef.current
    const seriesUpdates: any[] = []
    const markPointData: any[] = []
    for (const m of mkrs ?? []) {
      const idx = dateIndexMap.get(m.date)
      if (idx == null) continue
      const d = data[idx]
      const isBuy = m.kind === 'buy'
      const isSell = m.kind === 'sell'
      const tooltip = markerTooltip(m.description)
      if (m.above) {
        const dotColor = m.color ?? (isBuy ? '#FACC15' : CT().text)
        if (compact) {
          markPointData.push({
            name: m.date, coord: [m.date, d.high], tooltip,
            symbol: 'circle', symbolSize: 4, symbolOffset: [0, -10],
            itemStyle: { color: dotColor, cursor: 'pointer' },
            label: { show: false }, z: 100, zlevel: 10,
          })
        } else {
          markPointData.push({
            name: m.date, coord: [m.date, d.high], tooltip,
            symbol: 'circle', symbolSize: 12, symbolOffset: [0, -2],
            itemStyle: { color: 'transparent' },
            label: {
              show: true, formatter: m.label ?? '', position: 'top', distance: 0,
              color: dotColor, fontSize: 10, fontWeight: 'normal',
              fontFamily: 'JetBrains Mono, monospace',
            },
            z: 100, zlevel: 10,
          })
        }
      } else {
        markPointData.push({
          name: m.date, tooltip,
          coord: [m.date, isBuy ? d.low : d.high],
          symbol: m.symbol ?? 'arrow', symbolSize: 12,
          symbolRotate: isBuy ? 0 : 180,
          symbolOffset: [0, m.offset ?? (isBuy ? '60%' : '-60%')],
          itemStyle: { color: m.color ?? (isBuy ? THEME.bull : isSell ? THEME.bear : CT().text) },
          label: {
            show: !!m.label, formatter: m.label ?? '',
            position: isBuy ? 'bottom' : 'top', distance: 8,
            color: CT().text, fontSize: 10,
            fontFamily: 'JetBrains Mono, monospace',
          },
        })
      }
    }
    if (mkrs?.length) {
      seriesUpdates.push({
        name: 'K',
        markPoint: markPointData.length > 0 ? { data: markPointData, animation: false } : undefined,
      })
    }
    if (activeIndicatorsRef.current.includes('vol')) {
      seriesUpdates.push({
        name: '成交量',
        label: { show: volumeCompareRef.current.enabled && !compact },
      })
    }
    if (seriesUpdates.length > 0) chart.setOption({ series: seriesUpdates })
  }
  updateCompactPresentationRef.current = updateCompactPresentation

  // ===== 核心: 仅在数据/配置变更时全量 setOption =====
  useEffect(() => {
    const chart = chartRef.current
    if (!chart) return

    const option = buildOption(
      data, dates, dateIndexMap,
      showMarkersProp ? markers : undefined,
      ranges,
      priceLines,
      showMA, compactRef.current,
      activeIndicators, chartHeight,
      infoIdxRef.current,
      linkedPriceRef.current,
      volumeCompare,
      addedDate,
      priceGaps,
      boxes,
      digits,
    )

    chart.setOption(option, true)

    // 恢复用户缩放位置
    const zoom = userZoomRef.current
    if (zoom) {
      chart.dispatchAction({ type: 'dataZoom', start: zoom.start, end: zoom.end })
    } else {
      chart.dispatchAction({ type: 'dataZoom', start: initialZoom.start, end: initialZoom.end })
    }

    // 初始信息栏
    const infoEl = infoBarRef.current
    if (infoEl) {
      infoEl.innerHTML = getInfoBarHTML()
    }
  }, [data, markers, ranges, priceLines, priceGaps, boxes, showMA, showMarkersProp, activeIndicators, volumeCompare, addedDate, chartHeight, dates, dateIndexMap, initialZoom, getInfoBarHTML, theme, digits])

  // 分时联动价位线变化时仅增量更新独立序列，避免鼠标移动触发全量 buildOption + setOption(true)
  useEffect(() => {
    if (prevLinkedPriceRef.current === linkedPrice) return
    prevLinkedPriceRef.current = linkedPrice
    const chart = chartRef.current
    if (!chart) return
    chart.setOption({
      series: [{
        id: '__linked-price',
        markLine: buildLinkedPriceMarkLine(linkedPrice, digits),
      }],
    })
  }, [linkedPrice, digits])

  // 渲染信息栏容器 (内容由 JS 直接写入)
  const initialHTML = useMemo(() => {
    const idx = data.length - 1
    const d = idx >= 0 && idx < data.length ? data[idx] : null
    if (!d) return ''
    const floatShares = stockInfo?.float_shares
    const turnoverRate = floatShares && d.volume ? (d.volume * 100 / floatShares * 100) : null
    let html = `<div style="display:flex;align-items:center;gap:6px;padding:0 8px;font:11px 'JetBrains Mono',monospace;min-height:20px;flex-wrap:wrap">`
    html += `<span style="color:${CT().text}">${d.date}</span>`
    html += `<span style="color:${CT().text}">开</span>`
    html += `<span style="color:${d.open >= d.close ? THEME.bear : THEME.bull}">${d.open.toFixed(digits)}</span>`
    html += `<span style="color:${CT().text}">高</span>`
    html += `<span style="color:${THEME.bull}">${d.high.toFixed(digits)}</span>`
    html += `<span style="color:${CT().text}">低</span>`
    html += `<span style="color:${THEME.bear}">${d.low.toFixed(digits)}</span>`
    html += `<span style="color:${CT().text}">收</span>`
    const prevClose0 = data[idx-1]?.close ?? d.close
    const clr0 = d.close >= prevClose0 ? THEME.bull : THEME.bear
    html += `<span style="color:${clr0};font-weight:600">${d.close.toFixed(digits)}</span>`
    // 涨跌幅 (收盘后, 换手前; 和收间隔一些距离)
    if (idx > 0) {
      const chgPct0 = ((d.close - prevClose0) / prevClose0 * 100)
      html += `<span style="color:${clr0};margin-left:8px">${chgPct0 >= 0 ? '+' : ''}${chgPct0.toFixed(2)}%</span>`
    }
    if (turnoverRate != null) {
      html += `<span style="color:${CT().text}">换手</span>`
      html += `<span style="color:${CT().text}">${turnoverRate.toFixed(2)}%</span>`
    }
    html += `</div>`
    if (showMA || activeIndicators.includes('bull_bear_line')) {
      html += `<div style="display:flex;align-items:center;gap:10px;padding:0 8px;font:11px 'JetBrains Mono',monospace;min-height:20px;flex-wrap:wrap">`
      if (showMA) {
        if (d.ma5 != null) html += `<span style="color:${THEME.ma5}">MA5:${Number(d.ma5).toFixed(digits)}</span>`
        if (d.ma10 != null) html += `<span style="color:${THEME.ma10}">MA10:${Number(d.ma10).toFixed(digits)}</span>`
        if (d.ma20 != null) html += `<span style="color:${THEME.ma20}">MA20:${Number(d.ma20).toFixed(digits)}</span>`
        if (d.ma60 != null) html += `<span style="color:${THEME.ma60}">MA60:${Number(d.ma60).toFixed(digits)}</span>`
        if (d.boll_upper != null && activeIndicators.includes('boll')) {
          html += `<span style="color:#E879F9">BOLL:${Number(d.boll_upper).toFixed(digits)}/${Number(d.ma20).toFixed(digits)}/${Number(d.boll_lower).toFixed(digits)}</span>`
        }
      }
      if (activeIndicators.includes('bull_bear_line')) html += bullBearInfoHTML(data, idx, digits)
      html += `</div>`
    }
    return html
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  return (
    <div ref={hoverSurfaceRef} className="w-full">
      {/* 主图信息栏 — 内容由 JS 直接操作 innerHTML */}
      {showInfoBar && (
        <div ref={infoBarRef} style={{ backgroundColor: CT().infoBarBg }}
          dangerouslySetInnerHTML={{ __html: initialHTML }} />
      )}

      {/* ECharts canvas */}
      <div ref={containerRef} className="w-full" style={{ height: chartHeight }} />
    </div>
  )
}
