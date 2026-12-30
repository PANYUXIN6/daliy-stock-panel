import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { AlertTriangle, BookMarked, Pencil, Plus, RefreshCw, Sparkles, Trash2, X } from 'lucide-react'
import {
  api,
  type MemoryCard,
  type MemoryCardCreate,
  type MemoryCardUpdate,
  type StageId,
  type VerificationStatus,
} from '@/lib/api'
import { cn } from '@/lib/cn'
import { QK } from '@/lib/queryKeys'
import { STAGE_IDS, STAGE_META } from '@/lib/recapPipelineStore'
import { toast } from '@/components/Toast'
import { DistillDraftModal } from './DistillDraftModal'

export interface MemoryPlaybookDrawerProps {
  open: boolean
  isAdmin: boolean
  aiAvailable?: boolean
  aiDisabledReason?: string | null
  onOpenDistill?: () => void
  onClose: () => void
}

const VERIFICATION_STATUS_META: Record<
  VerificationStatus,
  { label: string; badgeCls: string }
> = {
  unassessed: {
    label: '未验证',
    badgeCls: 'border-border bg-elevated text-secondary',
  },
  pending: {
    label: '待验证',
    badgeCls: 'border-amber-500/35 bg-amber-500/10 text-amber-400',
  },
  verified: {
    label: '已验证',
    badgeCls: 'border-emerald-500/35 bg-emerald-500/10 text-emerald-400',
  },
  deprecated: {
    label: '已弃用',
    badgeCls: 'border-danger/30 bg-danger/10 text-danger',
  },
}

const VERIFICATION_STATUS_OPTIONS: readonly VerificationStatus[] = [
  'unassessed',
  'pending',
  'verified',
  'deprecated',
]

function MemoryStatsBadge({ card, vStatus }: { card: MemoryCard; vStatus: VerificationStatus }) {
  const stats = card.memory_stats
  if (!stats || stats.evaluated_days <= 0) return null
  const pct = stats.hit_rate !== null && Number.isFinite(stats.hit_rate)
    ? Math.round(stats.hit_rate * 100)
    : null
  if (
    stats.decided_days >= 10
    && stats.hit_rate !== null
    && stats.hit_rate >= 0.6
    && (vStatus === 'pending' || vStatus === 'unassessed')
  ) {
    return (
      <span
        data-memory-stats="promote"
        className="inline-flex items-center rounded-full border border-emerald-500/35 bg-emerald-500/10 px-2 py-0.5 text-[10px] font-medium text-emerald-400"
        title={`当前版本 v${stats.revision}：共评 ${stats.evaluated_days} 日，命中 ${stats.hits} / 证伪 ${stats.misses} / 中性 ${stats.neutrals}`}
      >
        实证胜率 {pct}%（{stats.decided_days} 次）· 建议标记已验证
      </span>
    )
  }
  if (stats.decided_days >= 10 && stats.hit_rate !== null && stats.hit_rate < 0.45) {
    return (
      <span
        data-memory-stats="warning"
        className="inline-flex items-center rounded-full border border-danger/40 bg-danger/10 px-2 py-0.5 text-[10px] font-medium text-danger"
        title={`当前版本 v${stats.revision}：共评 ${stats.evaluated_days} 日，命中 ${stats.hits} / 证伪 ${stats.misses} / 中性 ${stats.neutrals}（策略 A 不自动停用，请管理员决定）`}
      >
        实证胜率偏低 {pct}%（{stats.decided_days} 次）· 建议修订或停用
      </span>
    )
  }
  return (
    <span
      data-memory-stats="neutral"
      className="inline-flex items-center rounded-full border border-border bg-elevated px-2 py-0.5 text-[10px] text-secondary"
      title={`当前版本 v${stats.revision}：命中 ${stats.hits} / 证伪 ${stats.misses} / 中性 ${stats.neutrals}`}
    >
      近 {stats.evaluated_days} 日已评 · 决胜 {stats.decided_days} 次{pct !== null && stats.decided_days > 0 ? `（${pct}%）` : ''}
    </span>
  )
}

function getVerificationStatus(card: MemoryCard): VerificationStatus {
  return card.verification_status ?? 'unassessed'
}

interface MemoryFormDraft {
  stage: StageId
  title: string
  condition: string
  principle: string
  invalidation_condition: string
  verification_status: VerificationStatus
  source_note: string
}

function emptyDraft(stage: StageId = 'index_style'): MemoryFormDraft {
  return {
    stage,
    title: '',
    condition: '',
    principle: '',
    invalidation_condition: '',
    verification_status: 'pending',
    source_note: '',
  }
}

function cardToDraft(card: MemoryCard): MemoryFormDraft {
  return {
    stage: card.stage,
    title: card.title,
    condition: card.condition,
    principle: card.principle,
    invalidation_condition: card.invalidation_condition ?? '',
    verification_status: getVerificationStatus(card),
    source_note: card.source_note ?? '',
  }
}

function hasSubstantiveLogicChange(original: MemoryCard, draft: MemoryFormDraft): boolean {
  return (
    draft.stage !== original.stage
    || draft.condition.trim() !== original.condition.trim()
    || draft.principle.trim() !== original.principle.trim()
    || draft.invalidation_condition.trim() !== (original.invalidation_condition ?? '').trim()
  )
}

function MemoryForm({
  mode,
  originalCard,
  draft,
  error,
  pending,
  onChange,
  onSubmit,
  onCancel,
}: {
  mode: 'create' | 'edit'
  originalCard: MemoryCard | null
  draft: MemoryFormDraft
  error: string | null
  pending: boolean
  onChange: (next: MemoryFormDraft) => void
  onSubmit: () => void
  onCancel: () => void
}) {
  const valid = Boolean(draft.title.trim() && draft.condition.trim() && draft.principle.trim())
  const originalStatus = originalCard ? getVerificationStatus(originalCard) : 'pending'
  const showVerifiedRevertNotice = Boolean(
    mode === 'edit'
    && originalCard
    && originalStatus === 'verified'
    && draft.verification_status !== 'deprecated'
    && hasSubstantiveLogicChange(originalCard, draft),
  )
  const showDeprecatedNotice = mode === 'edit' && draft.verification_status === 'deprecated'
  const nextRevision = (originalCard?.revision ?? 1) + 1

  return (
    <div className="space-y-3 rounded-card border border-accent/35 bg-elevated/40 p-3.5">
      <div className="flex items-center justify-between">
        <span className="text-xs font-semibold text-foreground">
          {mode === 'create' ? '新增记忆' : '编辑记忆'}
        </span>
        <button
          type="button"
          onClick={onCancel}
          className="rounded p-1 text-muted hover:bg-elevated hover:text-foreground"
          aria-label="关闭表单"
        >
          <X className="h-3.5 w-3.5" />
        </button>
      </div>
      <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
        <label className="space-y-1 text-[11px]">
          <span className="text-secondary">所属环节</span>
          <select
            value={draft.stage}
            onChange={e => onChange({ ...draft, stage: e.target.value as StageId })}
            className="w-full rounded-btn border border-border bg-base px-2.5 py-1.5 text-xs text-foreground focus:border-accent/50 focus:outline-none"
          >
            {STAGE_IDS.map(id => (
              <option key={id} value={id}>0{STAGE_META[id].index}. {STAGE_META[id].label}</option>
            ))}
          </select>
        </label>
        {mode === 'edit' ? (
          <label className="space-y-1 text-[11px]">
            <span className="text-secondary">验证状态</span>
            <select
              value={draft.verification_status}
              onChange={e => onChange({ ...draft, verification_status: e.target.value as VerificationStatus })}
              className="w-full rounded-btn border border-border bg-base px-2.5 py-1.5 text-xs text-foreground focus:border-accent/50 focus:outline-none"
            >
              {VERIFICATION_STATUS_OPTIONS.map(status => (
                <option key={status} value={status}>{VERIFICATION_STATUS_META[status].label}</option>
              ))}
            </select>
          </label>
        ) : (
          <label className="space-y-1 text-[11px]">
            <span className="text-secondary">来源备注（可选，≤120字）</span>
            <input
              type="text"
              maxLength={120}
              value={draft.source_note}
              onChange={e => onChange({ ...draft, source_note: e.target.value })}
              placeholder="例如：2026-10 复盘偏差总结"
              className="w-full rounded-btn border border-border bg-base px-2.5 py-1.5 text-xs text-foreground focus:border-accent/50 focus:outline-none"
            />
          </label>
        )}
      </div>
      <label className="block space-y-1 text-[11px]">
        <span className="text-secondary">标题（≤60字）</span>
        <input
          type="text"
          maxLength={60}
          value={draft.title}
          onChange={e => onChange({ ...draft, title: e.target.value })}
          placeholder="精炼复盘思路标题"
          className="w-full rounded-btn border border-border bg-base px-2.5 py-1.5 text-xs text-foreground focus:border-accent/50 focus:outline-none"
        />
      </label>
      <label className="block space-y-1 text-[11px]">
        <span className="text-secondary">适用场景（≤300字）</span>
        <textarea
          rows={2}
          maxLength={300}
          value={draft.condition}
          onChange={e => onChange({ ...draft, condition: e.target.value })}
          placeholder="什么盘面或市场结构下适用这条复盘思路"
          className="w-full resize-y rounded-btn border border-border bg-base px-2.5 py-1.5 text-xs text-foreground focus:border-accent/50 focus:outline-none"
        />
      </label>
      <label className="block space-y-1 text-[11px]">
        <span className="text-secondary">复盘思路（≤500字）</span>
        <textarea
          rows={3}
          maxLength={500}
          value={draft.principle}
          onChange={e => onChange({ ...draft, principle: e.target.value })}
          placeholder="具体的定性、分层判断或操作思路"
          className="w-full resize-y rounded-btn border border-border bg-base px-2.5 py-1.5 text-xs text-foreground focus:border-accent/50 focus:outline-none"
        />
      </label>
      <label className="block space-y-1 text-[11px]">
        <span className="text-secondary">反证条件（可选，≤300字）</span>
        <textarea
          rows={2}
          maxLength={300}
          value={draft.invalidation_condition}
          onChange={e => onChange({ ...draft, invalidation_condition: e.target.value })}
          placeholder="出现哪些盘面特征时应否定本条判断（选填）"
          className="w-full resize-y rounded-btn border border-border bg-base px-2.5 py-1.5 text-xs text-foreground focus:border-accent/50 focus:outline-none"
        />
      </label>
      {mode === 'edit' && (
        <label className="block space-y-1 text-[11px]">
          <span className="text-secondary">来源备注（可选，≤120字）</span>
          <input
            type="text"
            maxLength={120}
            value={draft.source_note}
            onChange={e => onChange({ ...draft, source_note: e.target.value })}
            placeholder="例如：2026-10 复盘偏差总结"
            className="w-full rounded-btn border border-border bg-base px-2.5 py-1.5 text-xs text-foreground focus:border-accent/50 focus:outline-none"
          />
        </label>
      )}
      {showVerifiedRevertNotice && (
        <div
          role="status"
          className="flex items-start gap-2 rounded-btn border border-warning/40 bg-warning/10 px-2.5 py-2 text-[11px] leading-relaxed text-warning"
        >
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <span>
            已验证记忆卡修改判断逻辑后，保存将递增版本至 v{nextRevision}、验证状态回落为「待验证」并自动停用（未启用），确认无误后再重新启用。
          </span>
        </div>
      )}
      {showDeprecatedNotice && (
        <div
          role="status"
          className="flex items-start gap-2 rounded-btn border border-border bg-base/60 px-2.5 py-2 text-[11px] leading-relaxed text-secondary"
        >
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-muted" />
          <span>设为「已弃用」后将自动停用（未启用），且不可再次启用。</span>
        </div>
      )}
      {error && (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-btn border border-danger/35 bg-danger/10 px-2.5 py-2 text-[11px] leading-relaxed text-danger"
        >
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <span className="break-words">{error}</span>
        </div>
      )}
      <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
        <span className="text-[11px] text-muted">
          {mode === 'create'
            ? '新增后默认「待验证 · 未启用」，可在列表中随时开启'
            : `当前版本 v${originalCard?.revision ?? 1}`}
        </span>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={onCancel}
            disabled={pending}
            className="rounded-btn bg-elevated px-3 py-1.5 text-xs text-secondary hover:text-foreground disabled:opacity-50"
          >
            取消
          </button>
          <button
            type="button"
            onClick={onSubmit}
            disabled={!valid || pending}
            className="rounded-btn bg-accent px-3.5 py-1.5 text-xs font-medium text-white hover:bg-accent/90 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {pending ? '保存中…' : mode === 'create' ? '确认新增' : '保存修改'}
          </button>
        </div>
      </div>
    </div>
  )
}

export function MemoryPlaybookDrawer({
  open,
  isAdmin,
  aiAvailable = true,
  aiDisabledReason,
  onOpenDistill,
  onClose,
}: MemoryPlaybookDrawerProps) {
  const qc = useQueryClient()
  const [formMode, setFormMode] = useState<'closed' | 'create' | 'edit'>('closed')
  const [editingCard, setEditingCard] = useState<MemoryCard | null>(null)
  const [draft, setDraft] = useState<MemoryFormDraft>(() => emptyDraft())
  const [formError, setFormError] = useState<string | null>(null)
  const [internalDistillOpen, setInternalDistillOpen] = useState(false)

  // 打开/关闭抽屉时彻底重置临时表单，隔离新建态与编辑态
  useEffect(() => {
    setFormMode('closed')
    setEditingCard(null)
    setDraft(emptyDraft())
    setFormError(null)
    setInternalDistillOpen(false)
  }, [open])

  const query = useQuery({
    queryKey: QK.recapMemories(),
    queryFn: () => api.recapMemoriesList(),
    enabled: open,
  })

  const invalidateMemories = () => qc.invalidateQueries({ queryKey: QK.recapMemories() })

  const createMut = useMutation({
    mutationFn: (payload: MemoryCardCreate) => api.recapMemoryCreate(payload),
    onSuccess: () => {
      invalidateMemories()
      setFormMode('closed')
      setEditingCard(null)
      setDraft(emptyDraft())
      setFormError(null)
      toast('已新增记忆卡（待验证 · 未启用）', 'success')
    },
    onError: (err: unknown) => {
      setFormError(err instanceof Error ? err.message : '新增记忆卡失败，请重试')
    },
  })

  const updateMut = useMutation({
    mutationFn: ({ id, patch }: { id: string; patch: MemoryCardUpdate; fromForm?: boolean }) =>
      api.recapMemoryUpdate(id, patch),
    onSuccess: (_data, vars) => {
      invalidateMemories()
      if (vars.fromForm && vars.id === editingCard?.id && formMode === 'edit') {
        setFormMode('closed')
        setEditingCard(null)
        setDraft(emptyDraft())
        setFormError(null)
      }
      toast('已更新记忆卡', 'success')
    },
    onError: (err: unknown, vars) => {
      if (vars.fromForm) {
        setFormError(err instanceof Error ? err.message : '保存失败，请检查后重试')
      }
    },
  })

  const deleteMut = useMutation({
    mutationFn: (id: string) => api.recapMemoryDelete(id),
    onSuccess: (_data, id) => {
      invalidateMemories()
      if (id === editingCard?.id) {
        setFormMode('closed')
        setEditingCard(null)
        setDraft(emptyDraft())
        setFormError(null)
      }
      toast('已删除记忆卡', 'success')
    },
  })

  if (!open) return null

  const cards = query.data?.cards ?? []
  const isMutating = createMut.isPending || updateMut.isPending || deleteMut.isPending

  const openCreate = (stage: StageId = 'index_style') => {
    setEditingCard(null)
    setDraft(emptyDraft(stage))
    setFormError(null)
    setFormMode('create')
  }

  const openEdit = (card: MemoryCard) => {
    setEditingCard(card)
    setDraft(cardToDraft(card))
    setFormError(null)
    setFormMode('edit')
  }

  const closeForm = () => {
    setFormMode('closed')
    setEditingCard(null)
    setDraft(emptyDraft())
    setFormError(null)
  }

  const handleOpenDistill = () => {
    if (!aiAvailable) return
    if (onOpenDistill) {
      onOpenDistill()
    } else {
      setInternalDistillOpen(true)
    }
  }

  const submitForm = () => {
    setFormError(null)
    if (formMode === 'create') {
      const payload: MemoryCardCreate = {
        stage: draft.stage,
        title: draft.title.trim(),
        condition: draft.condition.trim(),
        principle: draft.principle.trim(),
        invalidation_condition: draft.invalidation_condition.trim(),
        verification_status: 'pending',
        enabled: false,
        source_note: draft.source_note.trim(),
      }
      createMut.mutate(payload)
    } else if (formMode === 'edit' && editingCard) {
      const patch: MemoryCardUpdate = {
        stage: draft.stage,
        title: draft.title.trim(),
        condition: draft.condition.trim(),
        principle: draft.principle.trim(),
        invalidation_condition: draft.invalidation_condition.trim(),
        verification_status: draft.verification_status,
        source_note: draft.source_note.trim(),
        ...(draft.verification_status === 'deprecated' ? { enabled: false } : {}),
        ...(editingCard.data_requirements !== undefined
          ? { data_requirements: editingCard.data_requirements }
          : {}),
      }
      updateMut.mutate({ id: editingCard.id, patch, fromForm: true })
    }
  }

  return (
    <>
      <div
        className="fixed inset-0 z-50 flex justify-end bg-black/50"
        onClick={onClose}
        role="dialog"
        aria-modal="true"
        aria-label="长期记忆卡库"
      >
      <div
        className="flex h-full w-full max-w-2xl flex-col border-l border-border bg-surface shadow-2xl"
        onClick={e => e.stopPropagation()}
      >
        <div className="flex items-center justify-between gap-2 border-b border-border px-4 py-3 sm:px-5">
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <BookMarked className="h-4 w-4 shrink-0 text-accent" />
              <h2 className="truncate text-sm font-semibold text-foreground">长期记忆卡库</h2>
              <span className="rounded-full border border-border bg-elevated px-2 py-0.5 text-[10px] text-secondary">
                {isAdmin ? '管理员可编辑' : '只读浏览'}
              </span>
            </div>
            <p className="mt-0.5 text-[11px] text-muted">
              沉淀可复用的复盘思路；启用的卡片将参与后续复盘，修改不影响历史归档
            </p>
          </div>
          <div className="flex shrink-0 items-center gap-1.5">
            {isAdmin && (
              <>
                <button
                  type="button"
                  onClick={handleOpenDistill}
                  disabled={!aiAvailable}
                  title={!aiAvailable ? (aiDisabledReason || '请先配置 AI API Key') : '从外部复盘文本提炼记忆卡草稿'}
                  className="inline-flex items-center gap-1 rounded-btn border border-border bg-elevated px-2.5 py-1.5 text-xs font-medium text-secondary hover:text-foreground disabled:cursor-not-allowed disabled:opacity-50"
                >
                  <Sparkles className="h-3.5 w-3.5 text-accent" />
                  AI 蒸馏
                </button>
                <button
                  type="button"
                  onClick={() => openCreate()}
                  className="inline-flex items-center gap-1 rounded-btn bg-accent px-2.5 py-1.5 text-xs font-medium text-white hover:bg-accent/90"
                >
                  <Plus className="h-3.5 w-3.5" />
                  新增记忆
                </button>
              </>
            )}
            <button
              type="button"
              onClick={onClose}
              className="rounded p-1.5 text-muted hover:bg-elevated hover:text-foreground"
              aria-label="关闭抽屉"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>
        <div className="flex-1 space-y-4 overflow-y-auto px-4 py-4 sm:px-5">
          {isAdmin && formMode !== 'closed' && (
            <MemoryForm
              mode={formMode}
              originalCard={formMode === 'edit' ? editingCard : null}
              draft={draft}
              error={formError}
              pending={createMut.isPending || updateMut.isPending}
              onChange={next => {
                setDraft(next)
                setFormError(null)
              }}
              onSubmit={submitForm}
              onCancel={closeForm}
            />
          )}

          {query.isLoading ? (
            <div className="flex items-center justify-center gap-2 py-12 text-xs text-muted">
              <RefreshCw className="h-4 w-4 animate-spin text-accent" />
              加载记忆卡库…
            </div>
          ) : query.isError ? (
            <div className="rounded-card border border-danger/30 bg-danger/10 p-4 text-xs text-danger">
              记忆卡加载失败，请稍后重试。
              <button
                type="button"
                onClick={() => void query.refetch()}
                className="ml-2 underline hover:opacity-80"
              >
                重试
              </button>
            </div>
          ) : (
            <div className="space-y-4">
              {STAGE_IDS.map(stage => {
                const stageCards = cards.filter(c => c.stage === stage)
                const enabledCount = stageCards.filter(c => c.enabled).length
                return (
                  <section key={stage} className="space-y-2">
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <span className="grid h-5 w-5 place-items-center rounded bg-accent/15 font-mono text-[10px] font-bold text-accent">
                          0{STAGE_META[stage].index}
                        </span>
                        <h3 className="text-xs font-semibold text-foreground">{STAGE_META[stage].label}</h3>
                        <span className="font-mono text-[10px] text-muted">
                          启用 {enabledCount}/{stageCards.length}
                        </span>
                      </div>
                      {isAdmin && (
                        <button
                          type="button"
                          onClick={() => openCreate(stage)}
                          className="inline-flex items-center gap-1 rounded-btn border border-border bg-elevated px-2 py-0.5 text-[10px] text-secondary hover:text-foreground"
                        >
                          <Plus className="h-3 w-3" />
                          在此环节新增
                        </button>
                      )}
                    </div>

                    {stageCards.length === 0 ? (
                      <div className="rounded-btn border border-dashed border-border/60 bg-base/30 px-3 py-3 text-[11px] text-muted">
                        该环节暂无记忆卡
                      </div>
                    ) : (
                      <div className="space-y-2">
                        {stageCards.map(card => {
                          const vStatus = getVerificationStatus(card)
                          const vMeta = VERIFICATION_STATUS_META[vStatus]
                          const isDeprecated = vStatus === 'deprecated'
                          const invalidation = card.invalidation_condition?.trim() ?? ''
                          const sourceNote = card.source_note?.trim() ?? ''
                          const revision = card.revision ?? 1
                          return (
                            <div
                              key={card.id}
                              className={cn(
                                'rounded-card border p-3 transition-colors',
                                card.enabled
                                  ? 'border-border bg-base/40'
                                  : 'border-border/50 bg-base/20 opacity-80',
                              )}
                            >
                              <div className="flex flex-wrap items-start justify-between gap-2">
                                <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                                  <span className="text-xs font-medium text-foreground">{card.title}</span>
                                  <span className={cn('rounded-full border px-1.5 py-0.5 text-[10px] font-medium', vMeta.badgeCls)}>
                                    {vMeta.label}
                                  </span>
                                  <span className={cn(
                                    'rounded-full border px-1.5 py-0.5 text-[10px] font-medium',
                                    card.enabled
                                      ? 'border-accent/35 bg-accent/10 text-accent'
                                      : 'border-border bg-elevated text-muted',
                                  )}>
                                    {card.enabled ? '已启用' : '未启用'}
                                  </span>
                                </div>
                                {isAdmin && (
                                  <div className="flex shrink-0 items-center gap-1.5">
                                    <button
                                      type="button"
                                      role="switch"
                                      aria-checked={card.enabled}
                                      aria-label={`切换记忆卡 ${card.title} 启停状态`}
                                      title={isDeprecated ? '已弃用卡片不可启用，请先编辑修改验证状态' : (card.enabled ? '停用记忆卡' : '启用记忆卡')}
                                      disabled={isMutating || isDeprecated}
                                      onClick={() => updateMut.mutate({ id: card.id, patch: { enabled: !card.enabled } })}
                                      className={cn(
                                        'relative inline-flex h-4 w-7 shrink-0 items-center rounded-full transition-colors disabled:cursor-not-allowed disabled:opacity-50',
                                        card.enabled ? 'bg-accent' : 'bg-border',
                                      )}
                                    >
                                      <span className={cn(
                                        'inline-block h-3 w-3 transform rounded-full bg-white transition-transform',
                                        card.enabled ? 'translate-x-3.5' : 'translate-x-0.5',
                                      )} />
                                    </button>
                                    <button
                                      type="button"
                                      disabled={isMutating}
                                      onClick={() => openEdit(card)}
                                      className="rounded p-1 text-muted hover:bg-elevated hover:text-foreground disabled:opacity-50"
                                      title="编辑"
                                      aria-label={`编辑 ${card.title}`}
                                    >
                                      <Pencil className="h-3.5 w-3.5" />
                                    </button>
                                    <button
                                      type="button"
                                      disabled={isMutating}
                                      onClick={() => deleteMut.mutate(card.id)}
                                      className="rounded p-1 text-muted hover:bg-elevated hover:text-danger disabled:opacity-50"
                                      title="删除"
                                      aria-label={`删除 ${card.title}`}
                                    >
                                      <Trash2 className="h-3.5 w-3.5" />
                                    </button>
                                  </div>
                                )}
                              </div>
                              {isAdmin && isDeprecated && (
                                <p className="mt-1 text-[10px] text-muted">
                                  已弃用卡片不可启用，如需恢复请先编辑修改验证状态
                                </p>
                              )}
                              <div className="mt-2 space-y-1 text-[11px] leading-relaxed">
                                <p className="text-secondary">
                                  <span className="font-medium text-foreground">适用场景：</span>{card.condition}
                                </p>
                                <p className="text-secondary">
                                  <span className="font-medium text-foreground">复盘思路：</span>{card.principle}
                                </p>
                                {invalidation && (
                                  <p className="text-secondary">
                                    <span className="font-medium text-foreground">反证条件：</span>{invalidation}
                                  </p>
                                )}
                              </div>
                              {(sourceNote || revision > 1 || (card.memory_stats && card.memory_stats.evaluated_days > 0)) && (
                                <div className="mt-2 flex flex-wrap items-center gap-2 border-t border-border/40 pt-1.5 text-[10px] text-muted">
                                  <MemoryStatsBadge card={card} vStatus={vStatus} />
                                  {sourceNote && <span>来源：{sourceNote}</span>}
                                  {revision > 1 && (
                                    <span className="rounded border border-border bg-elevated px-1.5 py-0.5 font-mono text-[9px] text-secondary">
                                      v{revision}
                                    </span>
                                  )}
                                </div>
                              )}
                            </div>
                          )
                        })}
                      </div>
                    )}
                  </section>
                )
              })}
            </div>
          )}
        </div>
      </div>
      </div>
      {isAdmin && !onOpenDistill && (
        <DistillDraftModal
          open={internalDistillOpen}
          isAdmin={isAdmin}
          aiAvailable={aiAvailable}
          aiDisabledReason={aiDisabledReason}
          onClose={() => setInternalDistillOpen(false)}
        />
      )}
    </>
  )
}
