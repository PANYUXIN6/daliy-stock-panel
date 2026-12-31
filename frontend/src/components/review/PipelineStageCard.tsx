import { useState } from 'react'
import {
  AlertTriangle,
  BookMarked,
  CheckCircle2,
  ChevronDown,
  Database,
  Layers,
  RefreshCw,
  RotateCcw,
} from 'lucide-react'
import type { InjectedMemorySnapshot, RecapDayScorecard, SkippedMemory, StageId, UpstreamTag } from '@/lib/api'
import { cn } from '@/lib/cn'
import { STAGE_META, type PipelineStageRuntime } from '@/lib/recapPipelineStore'
import {
  resolveBranchItemScorecard,
  resolveCoreItemScorecard,
  resolveStageScorecard,
  SCORECARD_STATUS_META,
  Stage3WhiteboxPanels,
} from './StageWhiteboxPanels'

export interface PipelineStageCardProps {
  stage: StageId
  data: PipelineStageRuntime
  scorecard?: RecapDayScorecard | null
  isAdmin: boolean
  aiAvailable: boolean
  aiDisabledReason?: string | null
  canRerun: boolean
  rerunDisabledReason?: string | null
  isRunningAny: boolean
  auditExpanded?: boolean
  onAuditExpandedChange?: (expanded: boolean) => void
  onRerun?: (stage: StageId) => void
  onOpenStock?: (symbol: string) => void
  highlighted?: boolean
}

function fmtElapsed(ms: number | null): string | null {
  if (ms == null || Number.isNaN(ms)) return null
  if (ms < 1000) return `${Math.round(ms)}ms`
  return `${(ms / 1000).toFixed(1)}s`
}

function branchTagCls(tag: string): string {
  if (tag.includes('真主线')) return 'border-emerald-500/30 bg-emerald-500/10 text-emerald-400'
  if (tag.includes('证伪')) return 'border-danger/30 bg-danger/10 text-danger'
  return 'border-warning/30 bg-warning/10 text-warning'
}

function formatCellValue(value: unknown): string {
  if (value === null || value === undefined) return '—'
  if (typeof value === 'boolean') return value ? '是' : '否'
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) return '—'
    return Number.isInteger(value) ? String(value) : String(Number(value.toFixed(4)))
  }
  if (typeof value === 'string') return value || '—'
  if (Array.isArray(value)) {
    if (value.length === 0) return '[]'
    if (value.every(v => v == null || typeof v !== 'object')) return value.join('、')
    return JSON.stringify(value)
  }
  return JSON.stringify(value)
}

function DataSliceTable({ slice }: { slice: Record<string, unknown> | null }) {
  if (!slice || Object.keys(slice).length === 0) {
    return <p className="py-3 text-xs text-muted">暂无本环节数据切片</p>
  }

  const scalarRows: Array<{ key: string; value: unknown }> = []
  const arrayTables: Array<{ key: string; rows: Record<string, unknown>[]; cols: string[] }> = []

  const flatten = (obj: Record<string, unknown>, prefix = '') => {
    for (const [k, v] of Object.entries(obj)) {
      const fullKey = prefix ? `${prefix}.${k}` : k
      if (Array.isArray(v) && v.length > 0 && v.every(item => item && typeof item === 'object' && !Array.isArray(item))) {
        const rows = v as Record<string, unknown>[]
        const colSet = new Set<string>()
        for (const r of rows) for (const ck of Object.keys(r)) colSet.add(ck)
        arrayTables.push({ key: fullKey, rows, cols: [...colSet] })
      } else if (v && typeof v === 'object' && !Array.isArray(v)) {
        const entries = Object.entries(v as Record<string, unknown>)
        if (entries.length === 0) scalarRows.push({ key: fullKey, value: '{}' })
        else flatten(v as Record<string, unknown>, fullKey)
      } else {
        scalarRows.push({ key: fullKey, value: v })
      }
    }
  }
  flatten(slice)

  return (
    <div className="space-y-3">
      {scalarRows.length > 0 && (
        <div className="overflow-x-auto rounded-btn border border-border/60">
          <table className="w-full border-collapse text-left text-[11px]">
            <thead>
              <tr className="border-b border-border/60 bg-elevated/50 text-[10px] text-muted">
                <th className="px-2.5 py-1.5 font-medium">指标字段</th>
                <th className="px-2.5 py-1.5 font-medium">数值</th>
              </tr>
            </thead>
            <tbody>
              {scalarRows.map(row => (
                <tr key={row.key} className="border-b border-border/30 last:border-b-0">
                  <td className="px-2.5 py-1.5 font-mono text-[10px] text-secondary break-all">{row.key}</td>
                  <td className="px-2.5 py-1.5 font-mono text-[11px] text-foreground tabular-nums break-words">
                    {formatCellValue(row.value)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {arrayTables.map(tbl => (
        <div key={tbl.key} className="space-y-1">
          <div className="font-mono text-[10px] font-medium text-secondary">{tbl.key} ({tbl.rows.length})</div>
          <div className="overflow-x-auto rounded-btn border border-border/60">
            <table className="w-full border-collapse text-left text-[11px]">
              <thead>
                <tr className="border-b border-border/60 bg-elevated/50 text-[10px] text-muted">
                  {tbl.cols.map(col => (
                    <th key={col} className="whitespace-nowrap px-2 py-1 font-mono font-medium">{col}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {tbl.rows.map((r, idx) => (
                  <tr key={idx} className="border-b border-border/30 last:border-b-0">
                    {tbl.cols.map(col => (
                      <td key={col} className="whitespace-nowrap px-2 py-1 font-mono text-[10px] text-foreground tabular-nums">
                        {formatCellValue(r[col])}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      ))}
    </div>
  )
}

function UpstreamAndMemoriesPanel({
  upstreamTags,
  memories,
  skippedMemories,
  citedIds,
}: {
  upstreamTags: UpstreamTag[]
  memories: InjectedMemorySnapshot[]
  skippedMemories: SkippedMemory[]
  citedIds: Set<string>
}) {
  return (
    <div className="space-y-3">
      <div>
        <div className="mb-1.5 flex items-center gap-1.5 text-[11px] font-medium text-foreground">
          <Layers className="h-3.5 w-3.5 text-accent" />
          <span>上游结论标签</span>
          <span className="font-mono text-[10px] text-muted">({upstreamTags.length})</span>
        </div>
        {upstreamTags.length === 0 ? (
          <p className="rounded-btn border border-border/50 bg-base/40 px-2.5 py-2 text-[11px] text-muted">
            首环节无上游输入，独立基于当日客观切片研判
          </p>
        ) : (
          <div className="space-y-1.5">
            {upstreamTags.map(tag => (
              <div key={tag.stage} className="rounded-btn border border-border/60 bg-base/40 px-2.5 py-2 text-[11px]">
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="text-[10px] text-muted">{STAGE_META[tag.stage]?.label ?? tag.stage}</span>
                  <span className="rounded-full border border-accent/30 bg-accent/10 px-2 py-0.5 text-[10px] font-medium text-accent">
                    {tag.verdict_tag}
                  </span>
                </div>
                {tag.summary_80c && (
                  <p className="mt-1 leading-relaxed text-secondary">{tag.summary_80c}</p>
                )}
              </div>
            ))}
          </div>
        )}
      </div>

      <div>
        <div className="mb-1.5 flex items-center gap-1.5 text-[11px] font-medium text-foreground">
          <BookMarked className="h-3.5 w-3.5 text-accent" />
          <span>当次记忆卡使用情况</span>
          <span className="font-mono text-[10px] text-muted">
            ({memories.length}{skippedMemories.length > 0 ? ` 参与 / ${skippedMemories.length} 跳过` : ''})
          </span>
        </div>
        {memories.length === 0 && skippedMemories.length === 0 ? (
          <p className="rounded-btn border border-border/50 bg-base/40 px-2.5 py-2 text-[11px] text-muted">
            本环节未注入已启用的长期记忆卡
          </p>
        ) : (
          <div className="space-y-1.5">
            {memories.map(card => {
              const cited = citedIds.has(card.id)
              const isDegraded = card.injection_status === 'degraded'
              const revision = card.revision ?? 1
              const missingData = card.missing_data ?? []
              const runtimeConstraint = card.runtime_constraint?.trim() ?? ''
              const invalidation = card.invalidation_condition?.trim() ?? ''
              return (
                <div
                  key={card.id}
                  className={cn(
                    'rounded-btn border px-2.5 py-2 text-[11px]',
                    isDegraded
                      ? 'border-warning/40 bg-warning/5'
                      : cited
                        ? 'border-accent/40 bg-accent/10'
                        : 'border-border/60 bg-base/40',
                  )}
                >
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="font-mono text-[10px] font-semibold text-accent">#{card.id}</span>
                    <span className="font-medium text-foreground">{card.title}</span>
                    {revision > 1 && (
                      <span className="rounded border border-border bg-elevated px-1 py-0.5 font-mono text-[9px] text-secondary">
                        v{revision}
                      </span>
                    )}
                    <div className="ml-auto flex flex-wrap items-center gap-1">
                      {isDegraded ? (
                        <span className="rounded-full border border-warning/40 bg-warning/15 px-1.5 py-0.5 text-[9px] font-medium text-warning">
                          部分数据缺失
                        </span>
                      ) : (
                        <span className="rounded-full border border-emerald-500/30 bg-emerald-500/10 px-1.5 py-0.5 text-[9px] font-medium text-emerald-400">
                          完整参与
                        </span>
                      )}
                      {cited && (
                        <span className="rounded-full border border-accent/40 bg-accent/15 px-1.5 py-0.5 text-[9px] font-medium text-accent">
                          已被 AI 引用
                        </span>
                      )}
                    </div>
                  </div>
                  <p className="mt-1 text-[10px] leading-relaxed text-muted">
                    <span className="text-secondary">适用场景：</span>{card.condition}
                  </p>
                  <p className="mt-0.5 text-[10px] leading-relaxed text-secondary">
                    <span className="text-muted">复盘思路：</span>{card.principle}
                  </p>
                  {invalidation && (
                    <p className="mt-0.5 text-[10px] leading-relaxed text-secondary">
                      <span className="text-muted">反证条件：</span>{invalidation}
                    </p>
                  )}
                  {isDegraded && (missingData.length > 0 || runtimeConstraint) && (
                    <div className="mt-1.5 space-y-0.5 rounded border border-warning/30 bg-warning/10 px-2 py-1.5 text-[10px] leading-relaxed text-warning">
                      {missingData.length > 0 && (
                        <div><span className="font-medium">缺失数据：</span>{missingData.join('、')}</div>
                      )}
                      {runtimeConstraint && (
                        <div><span className="font-medium">结论限制：</span>{runtimeConstraint}</div>
                      )}
                    </div>
                  )}
                </div>
              )
            })}
            {skippedMemories.map(item => {
              const revision = item.revision ?? 1
              const missingData = item.missing_data ?? []
              return (
                <div
                  key={item.id}
                  className="rounded-btn border border-border/50 bg-base/25 px-2.5 py-2 text-[11px]"
                >
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="font-mono text-[10px] font-semibold text-muted">#{item.id}</span>
                    <span className="font-medium text-secondary">{item.title}</span>
                    {revision > 1 && (
                      <span className="rounded border border-border bg-elevated px-1 py-0.5 font-mono text-[9px] text-muted">
                        v{revision}
                      </span>
                    )}
                    <span className="ml-auto rounded-full border border-border bg-elevated px-1.5 py-0.5 text-[9px] font-medium text-secondary">
                      因数据不足跳过
                    </span>
                  </div>
                  {missingData.length > 0 && (
                    <p className="mt-1 text-[10px] leading-relaxed text-muted">
                      <span className="text-secondary">缺失数据：</span>{missingData.join('、')}
                    </p>
                  )}
                  {item.reason && (
                    <p className="mt-0.5 text-[10px] leading-relaxed text-muted">
                      <span className="text-secondary">跳过原因：</span>{item.reason}
                    </p>
                  )}
                </div>
              )
            })}
          </div>
        )}
      </div>
    </div>
  )
}

export function PipelineStageCard({
  stage,
  data,
  scorecard,
  isAdmin,
  aiAvailable,
  aiDisabledReason,
  canRerun,
  rerunDisabledReason,
  isRunningAny,
  auditExpanded,
  onAuditExpandedChange,
  onRerun,
  onOpenStock,
  highlighted = false,
}: PipelineStageCardProps) {
  const [internalExpanded, setInternalExpanded] = useState(false)
  const isExpanded = auditExpanded ?? internalExpanded
  const setExpanded = (next: boolean) => {
    if (auditExpanded === undefined) setInternalExpanded(next)
    onAuditExpandedChange?.(next)
  }

  const meta = STAGE_META[stage]
  const output = data.output
  const citedIds = new Set(output?.cited_memory_ids ?? [])
  const skippedMemories = data.skipped_memories ?? []
  const elapsed = fmtElapsed(data.elapsed_ms)
  const { badges: scorecardBadges, mismatch: scorecardMismatch } = data.status === 'done'
    ? resolveStageScorecard(stage, scorecard, output)
    : { badges: [], mismatch: null }
  const frozenBranchItems = scorecard?.stages.branch_verdict ?? null
  const frozenCoreItems = scorecard?.stages.core_expectation ?? null
  const hasAuditContent = Boolean(
    (data.data_slice && Object.keys(data.data_slice).length > 0)
    || data.upstream_tags.length > 0
    || data.injected_memories_snapshot.length > 0
    || skippedMemories.length > 0,
  )

  const rerunDisabled = isRunningAny || !aiAvailable || !canRerun
  const rerunTitle = !aiAvailable
    ? (aiDisabledReason || '请先配置 AI API Key')
    : !canRerun
      ? (rerunDisabledReason || '上游环节尚未完成归档，暂不可单步重跑')
      : isRunningAny
        ? '流水线运行中，请稍候'
        : `仅重跑「${meta.label}」`

  return (
    <section
      id={`recap-stage-${stage}`}
      data-stage={stage}
      className={cn(
        'overflow-hidden rounded-card border bg-surface/80 transition-colors',
        highlighted ? 'border-accent/60 ring-1 ring-accent/30' : 'border-border',
      )}
    >
      {/* 顶栏 */}
      <div className="flex flex-wrap items-center gap-2 border-b border-border/70 bg-gradient-to-r from-accent/[0.04] to-transparent px-4 py-3">
        <span className="grid h-6 w-6 shrink-0 place-items-center rounded bg-accent/15 font-mono text-[11px] font-bold text-accent">
          0{meta.index}
        </span>
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-xs font-semibold text-foreground">{meta.label}</h3>
            {data.status === 'running' && (
              <span className="inline-flex items-center gap-1 rounded-full border border-accent/30 bg-accent/10 px-2 py-0.5 text-[10px] text-accent">
                <RefreshCw className="h-2.5 w-2.5 animate-spin" />
                研判中…
              </span>
            )}
            {data.status === 'done' && output?.verdict_tag && (
              <span className="inline-flex items-center gap-1 rounded-full border border-accent/35 bg-accent/10 px-2.5 py-0.5 text-[11px] font-medium text-accent">
                <CheckCircle2 className="h-3 w-3 shrink-0" />
                {output.verdict_tag}
              </span>
            )}
            {data.status === 'error' && (
              <span className="inline-flex items-center gap-1 rounded-full border border-danger/40 bg-danger/10 px-2 py-0.5 text-[10px] font-medium text-danger">
                <AlertTriangle className="h-3 w-3 shrink-0" />
                执行失败
              </span>
            )}
            {data.stale_upstream && (
              <span
                className="inline-flex items-center gap-1 rounded-full border border-warning/40 bg-warning/10 px-2 py-0.5 text-[10px] font-medium text-warning"
                title="上游环节已重跑，本步结论可能已过期，建议重跑本步"
              >
                <AlertTriangle className="h-3 w-3 shrink-0" />
                上游已更新
              </span>
            )}
            {(output?.cited_memory_ids ?? []).map(memId => (
              <button
                key={memId}
                type="button"
                onClick={() => setExpanded(true)}
                className="inline-flex items-center gap-1 rounded-full border border-purple-500/30 bg-purple-500/10 px-2 py-0.5 font-mono text-[10px] font-medium text-purple-300 transition-colors hover:bg-purple-500/20"
                title="点击展开查看冻结记忆卡快照"
              >
                命中 #{memId}
              </button>
            ))}
            {scorecardBadges.map(badge => {
              const sMeta = SCORECARD_STATUS_META[badge.status]
              const tip = [
                badge.dueDate ? `${badge.window} 到期日 ${badge.dueDate}` : badge.window,
                badge.detail,
              ].filter(Boolean).join(' · ')
              return (
                <span
                  key={badge.window}
                  data-scorecard-badge={`${stage}-${badge.window}`}
                  title={tip}
                  className={cn('inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-medium', sMeta.cls)}
                >
                  <span className="font-mono">{badge.window}</span>
                  <span>{sMeta.label}</span>
                </span>
              )
            })}
            {scorecardMismatch && (
              <span
                data-scorecard-mismatch={stage}
                title={scorecardMismatch.title}
                className="inline-flex items-center gap-1 rounded-full border border-border/70 bg-elevated/60 px-2 py-0.5 text-[10px] text-muted"
              >
                {scorecardMismatch.label}
              </span>
            )}
          </div>
        </div>

        <div className="ml-auto flex items-center gap-2">
          {elapsed && data.status === 'done' && (
            <span className="font-mono text-[10px] text-muted tabular-nums">{elapsed}</span>
          )}
          {isAdmin && onRerun && (
            <button
              type="button"
              onClick={() => onRerun(stage)}
              disabled={rerunDisabled}
              title={rerunTitle}
              className="inline-flex items-center gap-1 rounded-btn border border-border bg-elevated px-2.5 py-1 text-[11px] text-secondary transition-colors hover:border-accent/40 hover:text-foreground disabled:cursor-not-allowed disabled:opacity-50"
            >
              <RotateCcw className="h-3 w-3" />
              仅重跑本步
            </button>
          )}
        </div>
      </div>

      {/* 主体结论 */}
      <div className="space-y-3 px-4 py-3">
        {data.status === 'running' && !output && (
          <div className="flex items-center gap-2 py-2 text-xs text-secondary">
            <RefreshCw className="h-3.5 w-3.5 animate-spin text-accent" />
            <span>
              {data.data_slice ? '已载入客观数据切片与冻结记忆卡，正在独立上下文研判…' : '正在提取本环节客观数据切片…'}
            </span>
          </div>
        )}

        {data.status === 'error' && (
          <div className="flex items-start gap-2 rounded-btn border border-danger/30 bg-danger/10 px-3 py-2.5 text-xs text-danger">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
            <div className="min-w-0 flex-1">
              <div className="font-medium">本环节研判未完成</div>
              <div className="mt-0.5 break-words text-[11px] opacity-90">{data.error || '请稍后重试或单步重跑'}</div>
            </div>
          </div>
        )}

        {data.status === 'idle' && !output && (
          <p className="text-xs text-muted">{meta.description}</p>
        )}

        {output && (
          <>
            <p className="text-[13px] leading-relaxed font-medium text-foreground">{output.summary_80c}</p>
            {output.key_points.length > 0 && (
              <ul className="space-y-1 text-xs leading-relaxed text-secondary">
                {output.key_points.map((pt, idx) => (
                  <li key={idx} className="flex items-start gap-2">
                    <span className="mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full bg-accent/70" />
                    <span className="min-w-0 flex-1 break-words">{pt}</span>
                  </li>
                ))}
              </ul>
            )}

            {output.branch_verdicts && output.branch_verdicts.length > 0 && (
              <div className="grid gap-2 pt-1 sm:grid-cols-2">
                {output.branch_verdicts.map(bv => {
                  const bScore = resolveBranchItemScorecard(bv, frozenBranchItems)
                  return (
                    <div key={bv.sector_id} data-branch-verdict={bv.sector_id} className="rounded-btn border border-border/60 bg-elevated/35 px-3 py-2 text-xs">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-medium text-foreground">{bv.sector_name}</span>
                        <span className={cn('rounded-full border px-2 py-0.5 text-[10px] font-medium', branchTagCls(bv.tag))}>
                          {bv.tag}
                        </span>
                        {bScore.kind === 'matched' && (
                          <span
                            data-branch-scorecard-badge={`${bv.sector_id}-D+1`}
                            className={cn('rounded-full border px-1.5 py-0.5 font-mono text-[9px] font-medium', SCORECARD_STATUS_META[bScore.entry.d1].cls)}
                          >
                            D+1 {SCORECARD_STATUS_META[bScore.entry.d1].label}
                          </span>
                        )}
                        {bScore.kind === 'matched' && (
                          <span
                            data-branch-scorecard-badge={`${bv.sector_id}-D+3`}
                            className={cn('rounded-full border px-1.5 py-0.5 font-mono text-[9px] font-medium', SCORECARD_STATUS_META[bScore.entry.d3].cls)}
                          >
                            D+3 {SCORECARD_STATUS_META[bScore.entry.d3].label}
                          </span>
                        )}
                        {bScore.kind === 'mismatched' && (
                          <span
                            data-branch-scorecard-mismatch={bv.sector_id}
                            title={bScore.title}
                            className="rounded-full border border-border/70 bg-elevated/60 px-1.5 py-0.5 text-[9px] text-muted"
                          >
                            {bScore.label}
                          </span>
                        )}
                      </div>
                      <p className="mt-1 text-[11px] leading-relaxed text-secondary">{bv.reason}</p>
                    </div>
                  )
                })}
              </div>
            )}

            {output.stock_warnings && output.stock_warnings.length > 0 && (
              <div className="grid gap-2 pt-1 sm:grid-cols-2">
                {output.stock_warnings.map(sw => {
                  const cScore = resolveCoreItemScorecard(sw, frozenCoreItems)
                  const isPositive = sw.polarity === 'positive_karwei'
                  const normSym = sw.symbol.trim().toUpperCase()
                  return (
                    <div key={sw.symbol} data-core-warning={normSym} className="rounded-btn border border-border/60 bg-elevated/35 px-3 py-2 text-xs">
                      <div className="flex flex-wrap items-center gap-1.5">
                        {onOpenStock ? (
                          <button
                            type="button"
                            onClick={() => onOpenStock(sw.symbol)}
                            className="font-medium text-foreground transition-colors hover:text-accent"
                          >
                            {sw.name}
                            <span className="ml-1 font-mono text-[10px] text-muted">{sw.symbol}</span>
                          </button>
                        ) : (
                          <span className="font-medium text-foreground">
                            {sw.name}
                            <span className="ml-1 font-mono text-[10px] text-muted">{sw.symbol}</span>
                          </span>
                        )}
                        <span className={cn(
                          'rounded-full border px-2 py-0.5 text-[10px] font-medium',
                          isPositive
                            ? 'border-emerald-500/35 bg-emerald-500/10 text-emerald-400'
                            : 'border-danger/35 bg-danger/10 text-danger',
                        )}>
                          {sw.tag}
                        </span>
                        {cScore.kind === 'matched' && (
                          <span
                            data-core-scorecard-badge={`${normSym}-D+1`}
                            className={cn('rounded-full border px-1.5 py-0.5 font-mono text-[9px] font-medium', SCORECARD_STATUS_META[cScore.entry.d1].cls)}
                          >
                            D+1 {SCORECARD_STATUS_META[cScore.entry.d1].label}
                          </span>
                        )}
                        {cScore.kind === 'mismatched' && (
                          <span
                            data-core-scorecard-mismatch={normSym}
                            title={cScore.title}
                            className="rounded-full border border-border/70 bg-elevated/60 px-1.5 py-0.5 text-[9px] text-muted"
                          >
                            {cScore.label}
                          </span>
                        )}
                      </div>
                      <p className="mt-1 text-[11px] leading-relaxed text-secondary">{sw.reason}</p>
                    </div>
                  )
                })}
              </div>
            )}
          </>
        )}
      </div>

      {/* 白盒证据与输入折叠区 */}
      <div className="border-t border-border/60">
        <button
          type="button"
          aria-expanded={isExpanded}
          onClick={() => setExpanded(!isExpanded)}
          className="flex w-full items-center justify-between px-4 py-2 text-left text-[11px] text-secondary transition-colors hover:bg-elevated/40 hover:text-foreground"
        >
          <span className="inline-flex items-center gap-1.5 font-medium">
            <Database className="h-3.5 w-3.5 text-accent" />
            {isExpanded ? '收起白盒证据与输入' : '展开白盒证据与输入'}
            {hasAuditContent && (
              <span className="font-mono text-[10px] font-normal text-muted">
                · 记忆快照 {data.injected_memories_snapshot.length} 张
                {skippedMemories.length > 0 ? ` · 跳过 ${skippedMemories.length} 张` : ''}
                {' '}· 上游 {data.upstream_tags.length} 项
              </span>
            )}
          </span>
          <ChevronDown className={cn('h-3.5 w-3.5 text-muted transition-transform', isExpanded && 'rotate-180')} />
        </button>

        {isExpanded && (
          <div className="grid grid-cols-1 gap-4 border-t border-border/50 bg-base/30 px-4 py-3 lg:grid-cols-2">
            <div className="min-w-0">
              <div className="mb-1.5 flex items-center gap-1.5 text-[11px] font-medium text-foreground">
                <Database className="h-3.5 w-3.5 text-accent" />
                <span>原始数据切片 (data_slice)</span>
              </div>
              {stage === 'branch_verdict' && <Stage3WhiteboxPanels slice={data.data_slice} />}
              <DataSliceTable slice={data.data_slice} />
            </div>
            <div className="min-w-0">
              <UpstreamAndMemoriesPanel
                upstreamTags={data.upstream_tags}
                memories={data.injected_memories_snapshot}
                skippedMemories={skippedMemories}
                citedIds={citedIds}
              />
            </div>
          </div>
        )}
      </div>
    </section>
  )
}
