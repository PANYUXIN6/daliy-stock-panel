import { AlertTriangle, Clock, Newspaper } from 'lucide-react'
import type {
  BranchCatalystEntry,
  BranchVerdict,
  RecapDayScorecard,
  ScorecardBranchVerdict,
  ScorecardCoreVerdict,
  ScorecardVerdictStatus,
  SealSequenceItem,
  Stage3NewsCatalyst,
  StageId,
  StageOutputBase,
  StockWarning,
} from '@/lib/api'
import { cn } from '@/lib/cn'

export const SCORECARD_STATUS_META: Record<ScorecardVerdictStatus, { label: string; cls: string }> = {
  hit: { label: '已验证命中', cls: 'border-emerald-500/35 bg-emerald-500/10 text-emerald-400' },
  miss: { label: '事后证伪', cls: 'border-danger/40 bg-danger/10 text-danger' },
  neutral: { label: '中性', cls: 'border-border bg-elevated text-secondary' },
  pending: { label: '待到期', cls: 'border-amber-500/35 bg-amber-500/10 text-amber-400' },
}

const FROZEN_VERDICT_LABELS: Record<string, string> = {
  bullish: '偏多',
  range_structural: '震荡结构',
  defensive_bearish: '偏空防御',
  multi_wave: '进异动多波',
  bypass_group: '绕异动抱团',
  contracting: '生态收缩退潮',
  positive_karwei: '正向卡位',
  negative_warning: '负向预警',
}

export interface StageScorecardBadge {
  window: 'D+1' | 'D+3'
  status: ScorecardVerdictStatus
  dueDate?: string
  detail?: string
}

export interface StageScorecardMismatch {
  label: string
  title: string
}

export interface StageScorecardResolution {
  badges: StageScorecardBadge[]
  mismatch: StageScorecardMismatch | null
}

export type BranchItemScorecardResolution =
  | { kind: 'matched'; entry: ScorecardBranchVerdict }
  | { kind: 'mismatched'; entry: ScorecardBranchVerdict; label: string; title: string }
  | { kind: 'none' }

export type CoreItemScorecardResolution =
  | { kind: 'matched'; entry: ScorecardCoreVerdict }
  | { kind: 'mismatched'; entry: ScorecardCoreVerdict; label: string; title: string }
  | { kind: 'none' }

function formatVerdictLabel(verdict?: string | null, verdictTag?: string | null): string {
  const tag = verdictTag?.trim()
  if (tag) return tag
  const v = verdict?.trim()
  if (v) return FROZEN_VERDICT_LABELS[v] ?? v
  return '原结论'
}

function formatWindowSummary(d1?: ScorecardVerdictStatus, d3?: ScorecardVerdictStatus): string {
  const parts: string[] = []
  if (d1 && SCORECARD_STATUS_META[d1]) parts.push(`D+1 ${SCORECARD_STATUS_META[d1].label}`)
  if (d3 && SCORECARD_STATUS_META[d3]) parts.push(`D+3 ${SCORECARD_STATUS_META[d3].label}`)
  return parts.join(' / ')
}

function isScalarVerdictConsistent(
  currentVerdict: string | null | undefined,
  frozenVerdict: string | null | undefined,
  currentTag: string | null | undefined,
  frozenTag: string | null | undefined,
): boolean {
  const curV = currentVerdict?.trim() || null
  const frzV = frozenVerdict?.trim() || null
  if (curV && frzV) return curV === frzV
  const curT = currentTag?.trim() || null
  const frzT = frozenTag?.trim() || null
  if (curT && frzT) return curT === frzT
  return true
}

function normalizePolarity(polarity?: string | null): string {
  return polarity?.trim() || 'negative_warning'
}

function findFrozenBranchEntry(
  bv: BranchVerdict,
  frozenItems: ScorecardBranchVerdict[],
): ScorecardBranchVerdict | null {
  const bvId = bv.sector_id?.trim() || ''
  const bvName = bv.sector_name?.trim() || ''
  if (bvId) {
    const byId = frozenItems.find(item => (item.sector_id?.trim() || '') === bvId)
    if (byId) return byId
  }
  if (bvName) {
    const byName = frozenItems.find(item => (item.sector_name?.trim() || '') === bvName)
    if (byName) return byName
  }
  return null
}

function findCurrentBranchForFrozen(
  frozen: ScorecardBranchVerdict,
  currentBranches: BranchVerdict[],
): BranchVerdict | null {
  const fId = frozen.sector_id?.trim() || ''
  const fName = frozen.sector_name?.trim() || ''
  if (fId) {
    const byId = currentBranches.find(bv => (bv.sector_id?.trim() || '') === fId)
    if (byId) return byId
  }
  if (fName) {
    const byName = currentBranches.find(bv => (bv.sector_name?.trim() || '') === fName)
    if (byName) return byName
  }
  return null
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

export function resolveStageScorecard(
  stage: StageId,
  scorecard?: RecapDayScorecard | null,
  output?: StageOutputBase | null,
): StageScorecardResolution {
  if (!scorecard?.stages || !output) return { badges: [], mismatch: null }
  const badges: StageScorecardBadge[] = []

  if (stage === 'index_style' || stage === 'abnormal_ecology') {
    const entry = scorecard.stages[stage]
    if (!entry) return { badges: [], mismatch: null }
    const currentVerdict = stage === 'index_style' ? output.direction_bias : output.regime_preference
    if (!isScalarVerdictConsistent(currentVerdict, entry.verdict, output.verdict_tag, entry.verdict_tag)) {
      const frozenLabel = formatVerdictLabel(entry.verdict, entry.verdict_tag)
      const windowSummary = formatWindowSummary(entry.d1, entry.d3)
      const isSettled = (entry.d1 && entry.d1 !== 'pending') || (entry.d3 && entry.d3 !== 'pending')
      const prefix = isSettled ? '原冻结' : '原记录'
      const currentLabel = output.verdict_tag?.trim() || formatVerdictLabel(currentVerdict)
      return {
        badges: [],
        mismatch: {
          label: windowSummary
            ? `${prefix}「${frozenLabel}」· ${windowSummary}（当前重跑已变更）`
            : `${prefix}「${frozenLabel}」（当前重跑已变更）`,
          title: `${isSettled ? '历史核销台账已按首次到期结论冻结' : '核销台账记录为先前结论'}，当前重跑结论「${currentLabel}」与原记录不一致，不沿用原核销标签`,
        },
      }
    }
    if (entry.d1) badges.push({ window: 'D+1', status: entry.d1, dueDate: scorecard.d1_due_date })
    if (entry.d3) badges.push({ window: 'D+3', status: entry.d3, dueDate: scorecard.d3_due_date })
    return { badges, mismatch: null }
  }

  if (stage === 'branch_verdict') {
    const items = scorecard.stages.branch_verdict ?? []
    if (items.length === 0) return { badges: [], mismatch: null }
    const currentBranches = output.branch_verdicts ?? []
    let matchedCount = 0
    let entityMatchedForward = 0
    for (const item of items) {
      const cur = findCurrentBranchForFrozen(item, currentBranches)
      if (cur) {
        entityMatchedForward += 1
        if (cur.tag.trim() === item.tag.trim()) matchedCount += 1
      }
    }
    let reverseMatchedCount = 0
    let entityMatchedReverse = 0
    for (const cur of currentBranches) {
      const frozen = findFrozenBranchEntry(cur, items)
      if (frozen) {
        entityMatchedReverse += 1
        if (cur.tag.trim() === frozen.tag.trim()) reverseMatchedCount += 1
      }
    }
    const d1 = aggregateScorecardStatuses(items.map(i => i.d1))
    const d3 = aggregateScorecardStatuses(items.map(i => i.d3))
    const sameEntitySet = (
      currentBranches.length === items.length
      && entityMatchedForward === items.length
      && entityMatchedReverse === currentBranches.length
    )
    const isExactMatch = (
      sameEntitySet
      && matchedCount === items.length
      && reverseMatchedCount === currentBranches.length
    )
    if (!isExactMatch) {
      if (!sameEntitySet) {
        const windowSummary = formatWindowSummary(d1 ?? undefined, d3 ?? undefined)
        const label = matchedCount > 0 && matchedCount < items.length
          ? `原冻结分支（${items.length} 个）· ${matchedCount}/${items.length} 项仍一致（重跑名单已变更）`
          : windowSummary
            ? `原冻结分支（${items.length} 个）· ${windowSummary}（重跑名单已变更）`
            : `原冻结分支（${items.length} 个）· 重跑名单已变更`
        return {
          badges: [],
          mismatch: {
            label,
            title: matchedCount === items.length
              ? `历史核销台账仅对应原冻结的 ${items.length} 个分支，当前重跑分支名单为 ${currentBranches.length} 个，已隐藏整步汇总核销标签以避免误读`
              : `历史核销台账仅对应原冻结的 ${items.length} 个分支，当前重跑分支名单或定性标签已变更，已隐藏整步汇总核销标签以避免误读`,
          },
        }
      }
      return {
        badges: [],
        mismatch: {
          label: matchedCount === 0
            ? '原冻结分支核销已变更（重跑结论与冻结记录不一致）'
            : `部分原冻结分支核销已变更（${matchedCount}/${items.length} 项仍一致）`,
          title: '当前重跑的分支定性标签与历史核销记录不一致，已隐藏整步汇总核销标签以避免误读',
        },
      }
    }
    const summarize = (list: ScorecardVerdictStatus[]) =>
      `命中 ${list.filter(s => s === 'hit').length} / 证伪 ${list.filter(s => s === 'miss').length} / 中性 ${list.filter(s => s === 'neutral').length}`
    if (d1) badges.push({ window: 'D+1', status: d1, dueDate: scorecard.d1_due_date, detail: summarize(items.map(i => i.d1)) })
    if (d3) badges.push({ window: 'D+3', status: d3, dueDate: scorecard.d3_due_date, detail: summarize(items.map(i => i.d3)) })
    return { badges, mismatch: null }
  }

  const coreItems = scorecard.stages.core_expectation ?? []
  if (coreItems.length === 0) return { badges: [], mismatch: null }
  const currentWarnings = output.stock_warnings ?? []
  const currentBySymbol = new Map(
    currentWarnings.map(sw => [sw.symbol.trim().toUpperCase(), sw] as const),
  )
  const frozenBySymbol = new Map(
    coreItems.map(item => [item.symbol.trim().toUpperCase(), item] as const),
  )
  let matchedCount = 0
  let entityMatchedForward = 0
  for (const item of coreItems) {
    const cur = currentBySymbol.get(item.symbol.trim().toUpperCase())
    if (cur) {
      entityMatchedForward += 1
      if (normalizePolarity(cur.polarity) === normalizePolarity(item.polarity)) matchedCount += 1
    }
  }
  let reverseMatchedCount = 0
  let entityMatchedReverse = 0
  for (const sw of currentWarnings) {
    const frozen = frozenBySymbol.get(sw.symbol.trim().toUpperCase())
    if (frozen) {
      entityMatchedReverse += 1
      if (normalizePolarity(sw.polarity) === normalizePolarity(frozen.polarity)) reverseMatchedCount += 1
    }
  }
  const d1 = aggregateScorecardStatuses(coreItems.map(i => i.d1))
  const sameEntitySet = (
    currentWarnings.length === coreItems.length
    && currentBySymbol.size === currentWarnings.length
    && frozenBySymbol.size === coreItems.length
    && entityMatchedForward === coreItems.length
    && entityMatchedReverse === currentWarnings.length
  )
  const isExactMatch = (
    sameEntitySet
    && matchedCount === coreItems.length
    && reverseMatchedCount === currentWarnings.length
  )
  if (!isExactMatch) {
    if (!sameEntitySet) {
      const windowSummary = formatWindowSummary(d1 ?? undefined)
      const label = matchedCount > 0 && matchedCount < coreItems.length
        ? `原冻结名单（${coreItems.length} 只）· ${matchedCount}/${coreItems.length} 项仍一致（重跑名单已变更）`
        : windowSummary
          ? `原冻结名单（${coreItems.length} 只）· ${windowSummary}（重跑名单已变更）`
          : `原冻结名单（${coreItems.length} 只）· 重跑名单已变更`
      return {
        badges: [],
        mismatch: {
          label,
          title: matchedCount === coreItems.length
            ? `历史核销台账仅对应原冻结的 ${coreItems.length} 只个股，当前重跑名单为 ${currentWarnings.length} 只，已隐藏整步汇总核销标签以避免误读`
            : `历史核销台账仅对应原冻结的 ${coreItems.length} 只个股，当前重跑名单或极性已变更，已隐藏整步汇总核销标签以避免误读`,
        },
      }
    }
    return {
      badges: [],
      mismatch: {
        label: matchedCount === 0
          ? '原冻结个股核销已变更（重跑极性与冻结记录不一致）'
          : `部分原冻结个股核销已变更（${matchedCount}/${coreItems.length} 项仍一致）`,
        title: '当前重跑的个股极性与历史核销记录不一致，已隐藏整步汇总核销标签以避免误读',
      },
    }
  }
  if (d1) {
    const list = coreItems.map(i => i.d1)
    badges.push({
      window: 'D+1',
      status: d1,
      dueDate: scorecard.d1_due_date,
      detail: `命中 ${list.filter(s => s === 'hit').length} / 证伪 ${list.filter(s => s === 'miss').length} / 中性 ${list.filter(s => s === 'neutral').length}`,
    })
  }
  return { badges, mismatch: null }
}

export function resolveBranchItemScorecard(
  bv: BranchVerdict,
  frozenItems?: ScorecardBranchVerdict[] | null,
): BranchItemScorecardResolution {
  if (!frozenItems?.length) return { kind: 'none' }
  const entry = findFrozenBranchEntry(bv, frozenItems)
  if (!entry) return { kind: 'none' }
  if (entry.tag.trim() === bv.tag.trim()) return { kind: 'matched', entry }
  const frozenTag = entry.tag.trim() || '原结论'
  const summary = formatWindowSummary(entry.d1, entry.d3)
  return {
    kind: 'mismatched',
    entry,
    label: `原冻结「${frozenTag}」已变更`,
    title: `原冻结「${frozenTag}」${summary ? `（${summary}）` : ''}，当前重跑已变更为「${bv.tag}」，不再沿用原核销标签`,
  }
}

export function resolveCoreItemScorecard(
  sw: StockWarning,
  frozenItems?: ScorecardCoreVerdict[] | null,
): CoreItemScorecardResolution {
  if (!frozenItems?.length) return { kind: 'none' }
  const sym = sw.symbol.trim().toUpperCase()
  const entry = frozenItems.find(item => item.symbol.trim().toUpperCase() === sym)
  if (!entry) return { kind: 'none' }
  if (normalizePolarity(sw.polarity) === normalizePolarity(entry.polarity)) {
    return { kind: 'matched', entry }
  }
  const frozenPolarityLabel = formatVerdictLabel(normalizePolarity(entry.polarity))
  const currentPolarityLabel = formatVerdictLabel(normalizePolarity(sw.polarity))
  const summary = formatWindowSummary(entry.d1)
  return {
    kind: 'mismatched',
    entry,
    label: `原冻结「${frozenPolarityLabel}」已变更`,
    title: `原冻结「${frozenPolarityLabel}」${summary ? `（${summary}）` : ''}，当前重跑已变更为「${currentPolarityLabel}」，不再沿用原核销标签`,
  }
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
