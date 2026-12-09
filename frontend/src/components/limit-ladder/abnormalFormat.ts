import type { AbnormalWindowMetric, LadderAbnormalHeadroom } from '@/lib/api'

export function isGemBoard(boardOrSymbol?: string | null): boolean {
  if (!boardOrSymbol) return false
  return boardOrSymbol === '创业板' || /^(300|301|302)/.test(boardOrSymbol)
}

export function fmtSignedPct(v: number | null | undefined, digits = 2): string {
  if (v == null || !Number.isFinite(v)) return '—'
  return `${v >= 0 ? '+' : ''}${(v * 100).toFixed(digits)}%`
}

export function formatAbnormalRule(
  rule: string | null | undefined,
  boardOrSymbol?: string | null,
  sameDirThreshold?: number | null,
): string {
  const gem = isGemBoard(boardOrSymbol)
  if (rule === '10d') return '10日100%'
  if (rule === '30d') return '30日200%'
  if (rule === 'same_dir_10d') {
    const threshold = sameDirThreshold && sameDirThreshold > 0 ? sameDirThreshold : (gem ? 3 : 4)
    return `10日${threshold}次同向`
  }
  if (rule === '3d') return gem ? '3日30%' : '3日20%'
  if (rule === 'turnover_3d') return '3日换手'
  return '—'
}

export function formatRuleList(
  rules: readonly string[] | null | undefined,
  boardOrSymbol?: string | null,
  sameDirThreshold?: number | null,
): string {
  if (!rules || rules.length === 0) return ''
  return rules
    .map(r => formatAbnormalRule(r, boardOrSymbol, sameDirThreshold))
    .filter(label => label !== '—')
    .join(' / ')
}

export function deviationValueClass(metric?: AbnormalWindowMetric | null): string {
  if (!metric || metric.value == null || !Number.isFinite(metric.value)) return 'text-muted'
  const c = metric.closeness ?? 0
  if (metric.value > 0 && c >= 1.0) return 'text-rose-600 dark:text-rose-400 font-semibold'
  if (metric.value > 0 && c >= 0.8) return 'text-amber-600 dark:text-amber-300 font-semibold'
  if (metric.value < 0) return 'text-emerald-600 dark:text-emerald-400'
  return 'text-foreground'
}

export function buildAbnormalTooltip(params: {
  boardOrSymbol?: string | null
  headroom?: LadderAbnormalHeadroom | null
  windows?: Record<string, AbnormalWindowMetric> | null
}): string | undefined {
  const { boardOrSymbol, headroom, windows } = params
  const parts: string[] = []
  if (headroom?.severe_cap_pct != null) {
    const prefix = headroom.mode === 'today' ? '今日安全涨幅' : '明日安全涨幅'
    const rule = formatAbnormalRule(headroom.binding_window ?? '10d', boardOrSymbol, headroom.same_dir_threshold)
    const price = headroom.severe_trigger_price != null ? `（触发价 ${headroom.severe_trigger_price.toFixed(2)}元）` : ''
    parts.push(`${prefix} ${fmtSignedPct(headroom.severe_cap_pct)}${price}`)
    parts.push(`触发规则 ${rule}`)
  }
  const w10 = windows?.['10d']
  const w30 = windows?.['30d']
  if (w10?.value != null) parts.push(`10日偏离 ${fmtSignedPct(w10.value)} / 100%`)
  if (w30?.value != null) parts.push(`30日偏离 ${fmtSignedPct(w30.value)} / 200%`)
  return parts.length > 0 ? parts.join(' ｜ ') : undefined
}
