import { AlertTriangle, Clock, Newspaper } from 'lucide-react'
import type {
  BranchCatalystEntry,
  RecapDayScorecard,
  ScorecardVerdictStatus,
  SealSequenceItem,
  Stage3NewsCatalyst,
  StageId,
} from '@/lib/api'
import { cn } from '@/lib/cn'

export const SCORECARD_STATUS_META: Record<ScorecardVerdictStatus, { label: string; cls: string }> = {
  hit: { label: '已验证命中', cls: 'border-emerald-500/35 bg-emerald-500/10 text-emerald-400' },
  miss: { label: '事后证伪', cls: 'border-danger/40 bg-danger/10 text-danger' },
  neutral: { label: '中性', cls: 'border-border bg-elevated text-secondary' },
  pending: { label: '待到期', cls: 'border-amber-500/35 bg-amber-500/10 text-amber-400' },
}

export function aggregateScorecardStatuses(statuses: ScorecardVerdictStatus[]): ScorecardVerdictStatus | null {
  if (statuses.length === 0) return null
  if (statuses.every(s => s === 'pending')) return 'pending'
  let hits = 0
  let misses = 0
  for (const s of statuses) {
    if (s === 'hit') hits += 1
    else if (s === 'miss') misses += 1
  }
  if (hits > misses) return 'hit'
  if (misses > hits) return 'miss'
  return 'neutral'
}

export function resolveStageScorecardBadges(
  stage: StageId,
  scorecard?: RecapDayScorecard | null,
): Array<{ window: 'D+1' | 'D+3'; status: ScorecardVerdictStatus; dueDate?: string; detail?: string }> {
  if (!scorecard?.stages) return []
  const badges: Array<{ window: 'D+1' | 'D+3'; status: ScorecardVerdictStatus; dueDate?: string; detail?: string }> = []
  if (stage === 'index_style' || stage === 'abnormal_ecology') {
    const entry = scorecard.stages[stage]
    if (!entry) return []
    if (entry.d1) badges.push({ window: 'D+1', status: entry.d1, dueDate: scorecard.d1_due_date })
    if (entry.d3) badges.push({ window: 'D+3', status: entry.d3, dueDate: scorecard.d3_due_date })
    return badges
  }
  if (stage === 'branch_verdict') {
    const items = scorecard.stages.branch_verdict ?? []
    if (items.length === 0) return []
    const d1 = aggregateScorecardStatuses(items.map(i => i.d1))
    const d3 = aggregateScorecardStatuses(items.map(i => i.d3))
    const summarize = (list: ScorecardVerdictStatus[]) =>
      `命中 ${list.filter(s => s === 'hit').length} / 证伪 ${list.filter(s => s === 'miss').length} / 中性 ${list.filter(s => s === 'neutral').length}`
    if (d1) badges.push({ window: 'D+1', status: d1, dueDate: scorecard.d1_due_date, detail: summarize(items.map(i => i.d1)) })
    if (d3) badges.push({ window: 'D+3', status: d3, dueDate: scorecard.d3_due_date, detail: summarize(items.map(i => i.d3)) })
    return badges
  }
  const coreItems = scorecard.stages.core_expectation ?? []
  if (coreItems.length === 0) return []
  const d1 = aggregateScorecardStatuses(coreItems.map(i => i.d1))
  if (d1) {
    const list = coreItems.map(i => i.d1)
    badges.push({
      window: 'D+1',
      status: d1,
      dueDate: scorecard.d1_due_date,
      detail: `命中 ${list.filter(s => s === 'hit').length} / 证伪 ${list.filter(s => s === 'miss').length} / 中性 ${list.filter(s => s === 'neutral').length}`,
    })
  }
  return badges
}

const CATALYST_CATEGORY_META: Record<string, { label: string; cls: string }> = {
  earnings_positive: { label: '业绩预增', cls: 'border-emerald-500/35 bg-emerald-500/10 text-emerald-400' },
  business_catalyst: { label: '业务催化', cls: 'border-accent/35 bg-accent/10 text-accent' },
  abnormal_clarification: { label: '异动澄清', cls: 'border-amber-500/35 bg-amber-500/10 text-amber-400' },
  negative_supply: { label: '减持/利空', cls: 'border-danger/35 bg-danger/10 text-danger' },
  regulatory_halt: { label: '停牌核查', cls: 'border-danger/45 bg-danger/15 text-danger' },
}

const COVERAGE_LABELS: Record<string, string> = {
  complete: '领涨公告覆盖完整',
  partial: '领涨公告部分覆盖',
  cached_only: '仅本地缓存/离线',
}

interface BranchSliceLike {
  sector_id?: string
  sector_name?: string
  seal_sequence?: SealSequenceItem[] | null
  prev_seal_sequence?: SealSequenceItem[] | null
}

function asTopBranches(slice: Record<string, unknown> | null): BranchSliceLike[] {
  const raw = slice?.top_branches
  if (!Array.isArray(raw)) return []
  return raw.filter((item): item is BranchSliceLike => Boolean(item && typeof item === 'object'))
}

function asNewsCatalyst(slice: Record<string, unknown> | null): Stage3NewsCatalyst | null {
  const raw = slice?.news_catalyst
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const obj = raw as Partial<Stage3NewsCatalyst>
  if (!obj.branches || typeof obj.branches !== 'object') return null
  return {
    coverage_status: obj.coverage_status ?? 'cached_only',
    ext_news_enabled: Boolean(obj.ext_news_enabled),
    branches: obj.branches as Record<string, BranchCatalystEntry>,
  }
}

function SealSequenceRow({ label, items }: { label: string; items: SealSequenceItem[] | null | undefined }) {
  return (
    <div className="rounded border border-border/50 bg-base/40 px-2 py-1.5 text-[10px]">
      <div className="mb-1 flex items-center gap-1 font-medium text-secondary">
        <Clock className="h-3 w-3 text-accent" />
        <span>{label}</span>
      </div>
      {items == null ? (
        <span className="text-muted">封板时序缺失</span>
      ) : items.length === 0 ? (
        <span className="text-muted">无首封记录</span>
      ) : (
        <div className="flex flex-wrap gap-1">
          {items.map((item, idx) => (
            <span
              key={`${item.symbol}-${idx}`}
              className={cn(
                'inline-flex items-center gap-1 rounded border px-1.5 py-0.5 font-mono',
                item.is_broken
                  ? 'border-warning/40 bg-warning/10 text-warning'
                  : 'border-border/70 bg-elevated/60 text-foreground',
              )}
              title={`${item.name} (${item.symbol}) 首封 ${item.first_seal_time}${item.open_board_count ? ` · 开板 ${item.open_board_count} 次` : ''}${item.is_broken ? ' · 炸板' : ''}`}
            >
              <span className="text-muted">#{idx + 1}</span>
              <span>{item.first_seal_time}</span>
              <span className="font-sans">{item.name}</span>
              {item.is_broken && <span className="font-sans text-[9px] text-warning">炸板</span>}
              {item.open_board_count != null && item.open_board_count > 0 && !item.is_broken && (
                <span className="font-sans text-[9px] text-muted">开{item.open_board_count}</span>
              )}
            </span>
          ))}
        </div>
      )}
    </div>
  )
}

export function Stage3WhiteboxPanels({ slice }: { slice: Record<string, unknown> | null }) {
  const topBranches = asTopBranches(slice)
  const catalyst = asNewsCatalyst(slice)
  const nameById = new Map(
    topBranches.map(b => [String(b.sector_id ?? ''), String(b.sector_name ?? b.sector_id ?? '')]),
  )
  const hasSealData = topBranches.some(b => b.seal_sequence !== undefined || b.prev_seal_sequence !== undefined)
  const catalystEntries = catalyst
    ? (topBranches.length > 0
      ? topBranches
          .map(b => [String(b.sector_id ?? ''), catalyst.branches[String(b.sector_id ?? '')]] as const)
          .filter((pair): pair is readonly [string, BranchCatalystEntry] => Boolean(pair[0] && pair[1]))
      : Object.entries(catalyst.branches))
    : []

  if (!hasSealData && catalystEntries.length === 0) return null

  return (
    <div className="mb-3 space-y-3">
      {catalyst && catalystEntries.length > 0 && (
        <div data-stage3-catalysts className="space-y-2 rounded-btn border border-border/60 bg-base/40 p-2.5">
          <div className="flex flex-wrap items-center gap-1.5 text-[11px] font-medium text-foreground">
            <Newspaper className="h-3.5 w-3.5 text-accent" />
            <span>分支公告催化 (news_catalyst)</span>
            <span className={cn(
              'rounded-full border px-1.5 py-0.5 text-[9px] font-medium',
              catalyst.coverage_status === 'complete'
                ? 'border-emerald-500/35 bg-emerald-500/10 text-emerald-400'
                : 'border-warning/40 bg-warning/10 text-warning',
            )}>
              {COVERAGE_LABELS[catalyst.coverage_status] ?? catalyst.coverage_status}
            </span>
            {catalyst.ext_news_enabled && (
              <span className="rounded-full border border-accent/35 bg-accent/10 px-1.5 py-0.5 text-[9px] text-accent">
                含扩展快讯
              </span>
            )}
          </div>
          <div className="space-y-1.5">
            {catalystEntries.map(([sid, entry]) => {
              const branchName = nameById.get(sid) || sid
              return (
                <div key={sid} className="rounded border border-border/50 bg-surface/60 px-2.5 py-2 text-[11px]">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="font-medium text-foreground">{branchName}</span>
                    <span className="font-mono text-[10px] text-muted">
                      领涨覆盖 {entry.covered_leaders}/{entry.total_leaders}
                    </span>
                    {entry.status === 'has_items' && (
                      <span className="rounded-full border border-emerald-500/35 bg-emerald-500/10 px-1.5 py-0.5 text-[9px] font-medium text-emerald-400">
                        检出催化 {entry.items.length} 条
                      </span>
                    )}
                    {entry.status === 'no_recent_material_announcement' && (
                      <span className="rounded-full border border-border bg-elevated px-1.5 py-0.5 text-[9px] text-secondary">
                        近5日无重要公告
                      </span>
                    )}
                    {entry.status === 'fetch_unavailable' && (
                      <span className="inline-flex items-center gap-1 rounded-full border border-warning/45 bg-warning/10 px-1.5 py-0.5 text-[9px] font-medium text-warning">
                        <AlertTriangle className="h-2.5 w-2.5 shrink-0" />
                        公告抓取不可用（{entry.covered_leaders}/{entry.total_leaders} · 非无公告）
                      </span>
                    )}
                  </div>
                  {entry.status === 'has_items' && entry.items.length > 0 && (
                    <ul className="mt-1.5 space-y-1">
                      {entry.items.map((item, idx) => {
                        const catMeta = CATALYST_CATEGORY_META[item.category] ?? {
                          label: item.category,
                          cls: 'border-border bg-elevated text-secondary',
                        }
                        return (
                          <li key={`${item.symbol ?? sid}-${item.published_date}-${idx}`} className="flex flex-wrap items-center gap-1.5 text-[10px] leading-relaxed">
                            <span className={cn('shrink-0 rounded border px-1 py-0.5 text-[9px] font-medium', catMeta.cls)}>
                              {catMeta.label}
                            </span>
                            <span className="shrink-0 font-mono text-muted">{item.published_date}</span>
                            {(item.name || item.symbol) && (
                              <span className="shrink-0 font-medium text-secondary">{item.name ?? item.symbol}</span>
                            )}
                            <span className="min-w-0 flex-1 break-words text-foreground">{item.title}</span>
                          </li>
                        )
                      })}
                    </ul>
                  )}
                </div>
              )
            })}
          </div>
        </div>
      )}

      {hasSealData && (
        <div data-stage3-seal-sequence className="space-y-2 rounded-btn border border-border/60 bg-base/40 p-2.5">
          <div className="flex items-center gap-1.5 text-[11px] font-medium text-foreground">
            <Clock className="h-3.5 w-3.5 text-accent" />
            <span>分支首封先后时序（当日 vs 前日）</span>
          </div>
          <div className="space-y-2">
            {topBranches.map(br => {
              const sid = String(br.sector_id ?? br.sector_name ?? '')
              return (
                <div key={sid} className="space-y-1 rounded border border-border/50 bg-surface/60 p-2">
                  <div className="text-[11px] font-medium text-foreground">{br.sector_name || sid}</div>
                  <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
                    <SealSequenceRow label="当日首封序" items={br.seal_sequence} />
                    <SealSequenceRow label="前日首封序" items={br.prev_seal_sequence} />
                  </div>
                </div>
              )
            })}
          </div>
        </div>
      )}
    </div>
  )
}
