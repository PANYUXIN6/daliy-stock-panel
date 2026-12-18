import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { BookMarked, Pencil, Plus, RefreshCw, Trash2, X } from 'lucide-react'
import {
  api,
  type MemoryCard,
  type MemoryCardCreate,
  type MemoryCardUpdate,
  type StageId,
} from '@/lib/api'
import { cn } from '@/lib/cn'
import { QK } from '@/lib/queryKeys'
import { STAGE_IDS, STAGE_META } from '@/lib/recapPipelineStore'
import { toast } from '@/components/Toast'

export interface MemoryPlaybookDrawerProps {
  open: boolean
  isAdmin: boolean
  onClose: () => void
}

interface MemoryFormDraft {
  stage: StageId
  title: string
  condition: string
  principle: string
  source_note: string
  enabled: boolean
}

function emptyDraft(stage: StageId = 'index_style'): MemoryFormDraft {
  return {
    stage,
    title: '',
    condition: '',
    principle: '',
    source_note: '',
    enabled: true,
  }
}

function cardToDraft(card: MemoryCard): MemoryFormDraft {
  return {
    stage: card.stage,
    title: card.title,
    condition: card.condition,
    principle: card.principle,
    source_note: card.source_note ?? '',
    enabled: card.enabled,
  }
}

function MemoryForm({
  mode,
  draft,
  pending,
  onChange,
  onSubmit,
  onCancel,
}: {
  mode: 'create' | 'edit'
  draft: MemoryFormDraft
  pending: boolean
  onChange: (next: MemoryFormDraft) => void
  onSubmit: () => void
  onCancel: () => void
}) {
  const valid = Boolean(draft.title.trim() && draft.condition.trim() && draft.principle.trim())
  return (
    <div className="space-y-3 rounded-card border border-accent/35 bg-elevated/40 p-3.5">
      <div className="flex items-center justify-between">
        <span className="text-xs font-semibold text-foreground">
          {mode === 'create' ? '新增长期记忆卡' : '编辑记忆卡'}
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
      </div>
      <label className="block space-y-1 text-[11px]">
        <span className="text-secondary">标题（≤60字）</span>
        <input
          type="text"
          maxLength={60}
          value={draft.title}
          onChange={e => onChange({ ...draft, title: e.target.value })}
          placeholder="精炼规则标题"
          className="w-full rounded-btn border border-border bg-base px-2.5 py-1.5 text-xs text-foreground focus:border-accent/50 focus:outline-none"
        />
      </label>
      <label className="block space-y-1 text-[11px]">
        <span className="text-secondary">适用前提（≤300字）</span>
        <textarea
          rows={2}
          maxLength={300}
          value={draft.condition}
          onChange={e => onChange({ ...draft, condition: e.target.value })}
          placeholder="什么盘面或数据条件下适用本规则"
          className="w-full resize-y rounded-btn border border-border bg-base px-2.5 py-1.5 text-xs text-foreground focus:border-accent/50 focus:outline-none"
        />
      </label>
      <label className="block space-y-1 text-[11px]">
        <span className="text-secondary">判断准则（≤500字）</span>
        <textarea
          rows={3}
          maxLength={500}
          value={draft.principle}
          onChange={e => onChange({ ...draft, principle: e.target.value })}
          placeholder="具体的定性、证伪或观察准则"
          className="w-full resize-y rounded-btn border border-border bg-base px-2.5 py-1.5 text-xs text-foreground focus:border-accent/50 focus:outline-none"
        />
      </label>
      <div className="flex items-center justify-between pt-1">
        <label className="inline-flex cursor-pointer items-center gap-2 text-xs text-secondary">
          <input
            type="checkbox"
            checked={draft.enabled}
            onChange={e => onChange({ ...draft, enabled: e.target.checked })}
            className="rounded border-border accent-accent"
          />
          立即启用注入
        </label>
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

export function MemoryPlaybookDrawer({ open, isAdmin, onClose }: MemoryPlaybookDrawerProps) {
  const qc = useQueryClient()
  const [formMode, setFormMode] = useState<'closed' | 'create' | 'edit'>('closed')
  const [editingId, setEditingId] = useState<string | null>(null)
  const [draft, setDraft] = useState<MemoryFormDraft>(() => emptyDraft())

  // 打开/关闭抽屉时彻底重置临时表单，隔离新建态与编辑态
  useEffect(() => {
    if (!open) {
      setFormMode('closed')
      setEditingId(null)
      setDraft(emptyDraft())
    }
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
      setEditingId(null)
      setDraft(emptyDraft())
      toast('已新增记忆卡', 'success')
    },
  })

  const updateMut = useMutation({
    mutationFn: ({ id, patch }: { id: string; patch: MemoryCardUpdate }) =>
      api.recapMemoryUpdate(id, patch),
    onSuccess: (_data, vars) => {
      invalidateMemories()
      if (vars.id === editingId && formMode === 'edit') {
        setFormMode('closed')
        setEditingId(null)
        setDraft(emptyDraft())
      }
      toast('已更新记忆卡', 'success')
    },
  })

  const deleteMut = useMutation({
    mutationFn: (id: string) => api.recapMemoryDelete(id),
    onSuccess: (_data, id) => {
      invalidateMemories()
      if (id === editingId) {
        setFormMode('closed')
        setEditingId(null)
        setDraft(emptyDraft())
      }
      toast('已删除记忆卡', 'success')
    },
  })

  if (!open) return null

  const cards = query.data?.cards ?? []
  const isMutating = createMut.isPending || updateMut.isPending || deleteMut.isPending

  const openCreate = (stage: StageId = 'index_style') => {
    setEditingId(null)
    setDraft(emptyDraft(stage))
    setFormMode('create')
  }

  const openEdit = (card: MemoryCard) => {
    setEditingId(card.id)
    setDraft(cardToDraft(card))
    setFormMode('edit')
  }

  const closeForm = () => {
    setFormMode('closed')
    setEditingId(null)
    setDraft(emptyDraft())
  }

  const submitForm = () => {
    const payload: MemoryCardCreate = {
      stage: draft.stage,
      title: draft.title.trim(),
      condition: draft.condition.trim(),
      principle: draft.principle.trim(),
      source_note: draft.source_note.trim(),
      enabled: draft.enabled,
    }
    if (formMode === 'create') {
      createMut.mutate(payload)
    } else if (formMode === 'edit' && editingId) {
      updateMut.mutate({ id: editingId, patch: payload })
    }
  }

  return (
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
              按环节注入已启用记忆卡；每次研判自动冻结快照，修改不影响历史归档
            </p>
          </div>
          <div className="flex shrink-0 items-center gap-1.5">
            {isAdmin && (
              <button
                type="button"
                onClick={() => openCreate()}
                className="inline-flex items-center gap-1 rounded-btn bg-accent px-2.5 py-1.5 text-xs font-medium text-white hover:bg-accent/90"
              >
                <Plus className="h-3.5 w-3.5" />
                新增记忆卡
              </button>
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
              draft={draft}
              pending={createMut.isPending || updateMut.isPending}
              onChange={setDraft}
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
                        {stageCards.map(card => (
                          <div
                            key={card.id}
                            className={cn(
                              'rounded-card border p-3 transition-colors',
                              card.enabled
                                ? 'border-border bg-base/40'
                                : 'border-border/50 bg-base/20 opacity-70',
                            )}
                          >
                            <div className="flex flex-wrap items-start justify-between gap-2">
                              <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                                <span className="font-mono text-[10px] font-semibold text-accent">#{card.id}</span>
                                <span className="text-xs font-medium text-foreground">{card.title}</span>
                                {!isAdmin && (
                                  <span className={cn(
                                    'rounded-full px-1.5 py-0.5 text-[9px]',
                                    card.enabled
                                      ? 'border border-emerald-500/30 bg-emerald-500/10 text-emerald-400'
                                      : 'border border-border bg-elevated text-muted',
                                  )}>
                                    {card.enabled ? '已启用' : '已停用'}
                                  </span>
                                )}
                              </div>
                              {isAdmin && (
                                <div className="flex shrink-0 items-center gap-1.5">
                                  <button
                                    type="button"
                                    role="switch"
                                    aria-checked={card.enabled}
                                    aria-label={`切换记忆卡 ${card.id} 启停状态`}
                                    disabled={isMutating}
                                    onClick={() => updateMut.mutate({ id: card.id, patch: { enabled: !card.enabled } })}
                                    className={cn(
                                      'relative inline-flex h-4 w-7 shrink-0 items-center rounded-full transition-colors disabled:opacity-50',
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
                                    aria-label={`编辑 ${card.id}`}
                                  >
                                    <Pencil className="h-3.5 w-3.5" />
                                  </button>
                                  <button
                                    type="button"
                                    disabled={isMutating}
                                    onClick={() => deleteMut.mutate(card.id)}
                                    className="rounded p-1 text-muted hover:bg-elevated hover:text-danger disabled:opacity-50"
                                    title="删除"
                                    aria-label={`删除 ${card.id}`}
                                  >
                                    <Trash2 className="h-3.5 w-3.5" />
                                  </button>
                                </div>
                              )}
                            </div>
                            <p className="mt-1.5 text-[11px] leading-relaxed text-muted">
                              <span className="text-secondary">适用前提：</span>{card.condition}
                            </p>
                            <p className="mt-1 text-[11px] leading-relaxed text-secondary">
                              <span className="text-muted">判断准则：</span>{card.principle}
                            </p>
                            {card.source_note && (
                              <div className="mt-1.5 text-[10px] text-muted">来源：{card.source_note}</div>
                            )}
                          </div>
                        ))}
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
  )
}
