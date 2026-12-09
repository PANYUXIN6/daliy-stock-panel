import type React from 'react'
import type { AbnormalBadge, LimitLadderStock, LimitLadderTier } from '@/lib/api'
import { routeCapUsable } from '@/lib/capability-labels'
import { storage } from '@/lib/storage'
import { useCapabilityMatrix } from '@/lib/useSharedQueries'
import type { ExtColumnDisplayConfig } from '@/lib/watchlist-columns'
import { fmtSignedPct, formatAbnormalRule } from '@/components/limit-ladder/abnormalFormat'

export interface ExtFieldItem {
  field?: string
  display?: ExtColumnDisplayConfig
}

export interface BrokenFailedConfig {
  brokenMinBoards?: number
  failedMinBoards?: number
  brokenCount?: boolean
  failedCount?: boolean
  brokenShow?: boolean
  failedShow?: boolean
}

export interface ExtFieldConfig {
  concept?: ExtFieldItem
  industry?: ExtFieldItem
  bf?: BrokenFailedConfig
  showConceptStats?: boolean
  showIndustryStats?: boolean
  showConceptGroupStats?: boolean
  showIndustryGroupStats?: boolean
}

export type Direction = 'up' | 'down'
export type FilterKey = 'limit_up' | 'broken' | 'failed' | 'limit_down' | 'recovery' | 'main' | 'chinext'

export const DEFAULT_BF: BrokenFailedConfig = {
  brokenMinBoards: 0,
  failedMinBoards: 0,
  brokenCount: true,
  failedCount: true,
  brokenShow: true,
  failedShow: true,
}

export function loadExtFields(): ExtFieldConfig {
  const raw = storage.limitLadderExtFields.get({}) as any
  if (!raw) return {}
  if (typeof raw.concept === 'string') {
    return {
      concept: raw.concept ? { field: raw.concept, display: { displayMode: 'tag', separator: raw.conceptSep } } : undefined,
      industry: raw.industry ? { field: raw.industry, display: { displayMode: 'tag', separator: raw.industrySep } } : undefined,
    }
  }
  return raw
}

export function resolveExtFields(fields: ExtFieldConfig, showConcept: boolean, showIndustry: boolean): ExtFieldConfig {
  return {
    concept: showConcept ? fields.concept : undefined,
    industry: showIndustry ? fields.industry : undefined,
    showConceptGroupStats: fields.showConceptGroupStats,
    showIndustryGroupStats: fields.showIndustryGroupStats,
  }
}

export function buildExtColumnsParam(fields: ExtFieldConfig): string | undefined {
  const parts = [fields.concept?.field, fields.industry?.field].filter(Boolean)
  return parts.length > 0 ? parts.join(',') : undefined
}

export function getExtTags(stock: LimitLadderStock, item?: ExtFieldItem): string[] {
  if (!item?.field) return []
  const key = item.field.replace('.', '__')
  const v = (stock as unknown as Record<string, unknown>)[key]
  if (v == null) return []
  const str = String(v)
  if (!str) return []

  const cfg = item.display
  if (cfg?.displayMode === 'text') return [str]

  const sep = cfg?.separator?.trim() || null
  const tags = sep
    ? str.split(sep).map(s => s.trim()).filter(Boolean)
    : str.split(/[、,，;；-]/).map(s => s.trim()).filter(Boolean)

  const maxTags = cfg?.maxTags ?? 0
  const sliced = maxTags > 0 ? tags.slice(0, maxTags) : tags
  const hiddenIndices = maxTags > 0 ? cfg?.hiddenIndices : undefined
  return hiddenIndices?.length ? sliced.filter((_, i) => !hiddenIndices.includes(i)) : sliced
}

export function fmtSealVol(v: number): string {
  if (v >= 1e8) return (v / 1e8).toFixed(2) + '亿'
  if (v >= 1e4) return (v / 1e4).toFixed(1) + '万'
  return v.toLocaleString()
}

export function fmtSealAmount(v: number): string {
  if (v >= 1e8) return (v / 1e8).toFixed(2) + '亿'
  if (v >= 1e4) return (v / 1e4).toFixed(0) + '万'
  return v.toFixed(0)
}

export function boardTag(symbol: string): { label: string; cls: string } | null {
  if (/^(300|301|302)/.test(symbol)) return { label: '创', cls: 'text-[#f97316] bg-[#f97316]/12 border-[#f97316]/25' }
  return null
}

export function fmtAbnormalBadge(badge: AbnormalBadge, symbol: string, sameDirThreshold?: number | null): { text: string; cls: string } {
  if (badge.code === 'next_day_warning' && badge.cap_pct != null) {
    const rule = formatAbnormalRule(badge.binding_window ?? '10d', symbol, sameDirThreshold)
    return {
      text: `安全 ${fmtSignedPct(badge.cap_pct, 1)} · ${rule}`,
      cls: 'text-amber-700 bg-amber-500/15 border-amber-500/30 dark:text-amber-300',
    }
  }
  if (badge.code === 'breakthrough') {
    return { text: '破局', cls: 'text-rose-700 bg-rose-500/15 border-rose-500/30 dark:text-rose-300' }
  }
  if (badge.code === 'tripped_severe') {
    return { text: '踩线', cls: 'text-amber-700 bg-amber-500/15 border-amber-500/30 dark:text-amber-300' }
  }
  if (badge.code === 'dodge_severe' || badge.code === 'dodge_same_dir') {
    return { text: badge.label, cls: 'text-purple-700 bg-purple-500/15 border-purple-500/30 dark:text-purple-300' }
  }
  return { text: badge.label, cls: 'text-sky-700 bg-sky-500/15 border-sky-500/30 dark:text-sky-300' }
}

export const STATUS_STYLE: Record<string, { bg: string; bar: string; nameCls: string; codeCls: string; badge: string; badgeText: string | ((d: Direction) => string); cardStyle?: React.CSSProperties; hoverShadow?: string }> = {
  limit_up: {
    bg: '',
    bar: 'border-l-2 border-bull/50',
    nameCls: 'text-rose-900 dark:text-rose-50 text-[13px]',
    codeCls: 'text-muted/80',
    badge: '',
    badgeText: '',
    cardStyle: {
      background: 'linear-gradient(105deg, hsl(4 60% 45% / 0.14) 0%, hsl(6 50% 30% / 0.09) 40%, hsl(220 15% 12% / 0.0) 100%)',
      boxShadow: 'inset 1px 0 0 hsl(4 80% 55% / 0.12), 0 0 10px -4px hsl(4 80% 50% / 0.10)',
    },
    hoverShadow: 'inset 1px 0 0 hsl(4 80% 55% / 0.30), 0 0 18px -4px hsl(4 80% 50% / 0.28)',
  },
  limit_down: {
    bg: '',
    bar: 'border-l-2 border-bear/50',
    nameCls: 'text-emerald-900 dark:text-green-50 text-[13px]',
    codeCls: 'text-muted/80',
    badge: '',
    badgeText: '',
    cardStyle: {
      background: 'linear-gradient(105deg, hsl(152 60% 45% / 0.14) 0%, hsl(150 50% 30% / 0.09) 40%, hsl(220 15% 12% / 0.0) 100%)',
      boxShadow: 'inset 1px 0 0 hsl(152 80% 45% / 0.12), 0 0 10px -4px hsl(152 80% 45% / 0.10)',
    },
    hoverShadow: 'inset 1px 0 0 hsl(152 80% 45% / 0.30), 0 0 18px -4px hsl(152 80% 45% / 0.28)',
  },
  broken: { bg: 'opacity-75', bar: 'border-l border-purple-400/30', nameCls: 'text-foreground/70 text-xs', codeCls: 'text-muted/60', badge: 'text-purple-400', badgeText: d => d === 'down' ? '撬' : '炸' },
  recovery: { bg: 'opacity-75', bar: 'border-l border-purple-400/30', nameCls: 'text-foreground/70 text-xs', codeCls: 'text-muted/60', badge: 'text-purple-400', badgeText: '撬' },
  failed: { bg: 'opacity-75', bar: 'border-l border-muted/25', nameCls: 'text-foreground/70 text-xs', codeCls: 'text-muted/60', badge: 'text-muted/80', badgeText: d => d === 'down' ? '止' : '断' },
}

export function useSealedDegrade(asOf: string, latestDate: string | undefined, sealedReady: boolean | undefined, sealedCounts?: { real: number; fake: number; pending: number }) {
  const matrix = useCapabilityMatrix()
  const hasDepth = routeCapUsable(matrix.data, 'depth5') === true
  const isHistorical = !!asOf && !!latestDate && asOf < latestDate
  const degraded = !hasDepth || isHistorical || !sealedReady
  return { degraded, hasDepth, isHistorical, sealedReady, sealedCounts }
}

export const STATUS_TABS_UP: { key: FilterKey; label: string }[] = [
  { key: 'limit_up', label: '涨停' },
  { key: 'broken', label: '炸板' },
  { key: 'failed', label: '断板' },
]

export const STATUS_TABS_DOWN: { key: FilterKey; label: string }[] = [
  { key: 'limit_down', label: '跌停' },
  { key: 'recovery', label: '翘板' },
  { key: 'failed', label: '止跌' },
]

export function statusTabs(direction: Direction) {
  return direction === 'down' ? STATUS_TABS_DOWN : STATUS_TABS_UP
}

export const BOARD_TABS: { key: FilterKey; label: string }[] = [
  { key: 'main', label: 'A主板' },
  { key: 'chinext', label: '创业板' },
]

export function matchFilter(stock: LimitLadderStock, key: FilterKey): boolean {
  const s = stock.symbol
  const n = (stock.name ?? '').toUpperCase()
  switch (key) {
    case 'limit_up': return stock.status === 'limit_up' || !stock.status
    case 'limit_down': return stock.status === 'limit_down'
    case 'broken': return stock.status === 'broken'
    case 'recovery': return stock.status === 'recovery'
    case 'failed': return stock.status === 'failed'
    case 'main': return !/^(300|301|302|688|689)/.test(s) && !/\.BJ$/.test(s) && !n.includes('ST')
    case 'chinext': return /^(300|301|302)/.test(s)
  }
}

export function isStatusKey(key: FilterKey): boolean {
  return key === 'limit_up' || key === 'limit_down' || key === 'broken' || key === 'recovery' || key === 'failed'
}

export function filterTiers(tiers: LimitLadderTier[], keys: Set<FilterKey>, bf?: BrokenFailedConfig): LimitLadderTier[] {
  const cfg = { ...DEFAULT_BF, ...bf }
  if (keys.size === 0) return tiers
  const statusKeys = [...keys].filter(isStatusKey)
  const boardKeys = [...keys].filter(k => !isStatusKey(k))
  return tiers
    .map(t => ({
      ...t,
      stocks: t.stocks.filter(s => {
        const isBrokenLike = s.status === 'broken' || s.status === 'recovery'
        if (isBrokenLike && (cfg.brokenMinBoards ?? 0) > 0 && t.boards < (cfg.brokenMinBoards ?? 0)) return false
        if (s.status === 'failed' && (cfg.failedMinBoards ?? 0) > 0 && t.boards < (cfg.failedMinBoards ?? 0)) return false
        if (isBrokenLike && !cfg.brokenShow) return false
        if (s.status === 'failed' && !cfg.failedShow) return false
        const statusOk = statusKeys.length === 0 || statusKeys.some(k => matchFilter(s, k))
        if (!statusOk) return false
        const boardOk = boardKeys.length === 0 || boardKeys.some(k => matchFilter(s, k))
        return boardOk
      }),
    }))
    .map(t => ({ ...t, count: t.stocks.length }))
    .filter(t => t.count > 0)
}

export const DEFAULT_FILTERS = new Set<FilterKey>(['limit_up', 'main', 'chinext'])

export function loadFilterKeys(): Set<FilterKey> {
  const arr = storage.limitLadderBoard.get([])
  const allTabs = [...STATUS_TABS_UP, ...STATUS_TABS_DOWN, ...BOARD_TABS]
  const valid = arr.filter((k): k is FilterKey => allTabs.some(t => t.key === k))
  if (valid.length === 0) return new Set(DEFAULT_FILTERS)
  const hasBoard = valid.some(k => !isStatusKey(k))
  const normalized: FilterKey[] = hasBoard ? valid : [...valid, 'main', 'chinext']
  if (normalized.length !== arr.length) storage.limitLadderBoard.set(normalized)
  return new Set(normalized)
}

const TIER_COLORS: Record<number, string> = { 1: 'border-border', 2: 'border-yellow-600/40', 3: 'border-orange-500/50' }
const TIER_TEXT: Record<number, string> = { 1: 'text-muted', 2: 'text-yellow-500', 3: 'text-orange-400' }

export function tierBorder(n: number): string {
  for (let i = Math.min(n, 20); i >= 1; i--) if (TIER_COLORS[i]) return TIER_COLORS[i]
  return 'border-border'
}

export function tierTextCls(n: number): string {
  for (let i = Math.min(n, 20); i >= 1; i--) if (TIER_TEXT[i]) return TIER_TEXT[i]
  return 'text-muted'
}

export function tierLabel(n: number, direction: Direction): string {
  if (direction === 'down') return n === 1 ? '首跌' : `${n}连跌`
  return n === 1 ? '首板' : `${n}板`
}

export function sortLadderStocks(
  stocks: LimitLadderStock[],
  opts: {
    monitoredSymbols: Set<string>
    sealMode: 'vol' | 'amount'
    selectedTag: { fieldKey: 'concept' | 'industry'; tag: string } | null
    selectedPrimarySector: string | null
    extFields: ExtFieldConfig
  },
): LimitLadderStock[] {
  return [...stocks]
    .filter(s => {
      if (opts.selectedPrimarySector) {
        if (opts.selectedPrimarySector === '独立走强') return !s.primary_sector
        if (s.primary_sector !== opts.selectedPrimarySector && !s.secondary_sectors?.includes(opts.selectedPrimarySector)) return false
      }
      if (!opts.selectedTag) return true
      const item = opts.extFields[opts.selectedTag.fieldKey]
      if (!item) return true
      return getExtTags(s, item).includes(opts.selectedTag.tag)
    })
    .sort((a, b) => {
      const ma = opts.monitoredSymbols.has(a.symbol) ? 0 : 1
      const mb = opts.monitoredSymbols.has(b.symbol) ? 0 : 1
      if (ma !== mb) return ma - mb
      const ord = (s: string) => (s === 'limit_up' || s === 'limit_down' || !s) ? 0 : (s === 'broken' || s === 'recovery') ? 1 : 2
      const oa = ord(a.status ?? ''), ob = ord(b.status ?? '')
      if (oa !== ob) return oa - ob
      if (oa === 0) {
        const sealVal = (s: LimitLadderStock) => s.sealed_vol == null ? -1 : (opts.sealMode === 'amount' && s.close ? s.sealed_vol * 100 * s.close : s.sealed_vol)
        return sealVal(b) - sealVal(a)
      }
      return 0
    })
}
