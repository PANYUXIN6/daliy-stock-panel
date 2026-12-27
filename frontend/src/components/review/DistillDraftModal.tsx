import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { AlertTriangle, Check, RefreshCw, Sparkles, Trash2, X } from 'lucide-react'
import {
  api,
  type MemoryCardCreate,
  type MemoryDraftCard,
  type StageId,
} from '@/lib/api'
import { cn } from '@/lib/cn'
import { QK } from '@/lib/queryKeys'
import { STAGE_IDS, STAGE_META } from '@/lib/recapPipelineStore'
import { toast } from '@/components/Toast'

const MAX_SOURCE_TEXT = 12_000

interface EditableDraft extends MemoryDraftCard {
  _key: string
  selected: boolean
}

export interface DistillDraftModalProps {
  open: boolean
  isAdmin: boolean
  aiAvailable: boolean
  aiDisabledReason?: string | null
  onClose: () => void
}

export function DistillDraftModal({
  open,
  isAdmin,
  aiAvailable,
  aiDisabledReason,
  onClose,
}: DistillDraftModalProps) {
  const qc = useQueryClient()
  const sessionRef = useRef(0)
  const distillAbortRef = useRef<AbortController | null>(null)
  const [sourceText, setSourceText] = useState('')
  const [sourceNote, setSourceNote] = useState('')
  const [drafts, setDrafts] = useState<EditableDraft[]>([])
  const [errorMsg, setErrorMsg] = useState<string | null>(null)
  const [isDistilling, setIsDistilling] = useState(false)
  const [isCommitting, setIsCommitting] = useState(false)

  const invalidateSession = useCallback(() => {
    sessionRef.current += 1
    distillAbortRef.current?.abort()
    distillAbortRef.current = null
    setIsDistilling(false)
    setIsCommitting(false)
  }, [])

  useEffect(() => {
    invalidateSession()
    if (!open) {
      setSourceText('')
      setSourceNote('')
      setDrafts([])
      setErrorMsg(null)
    }
    return () => {
      sessionRef.current += 1
      distillAbortRef.current?.abort()
      distillAbortRef.current = null
    }
  }, [open, invalidateSession])

  const handleClose = useCallback(() => {
    invalidateSession()
    onClose()
  }, [invalidateSession, onClose])

  const distillMut = useMutation({
    mutationFn: (vars: {
      session: number
      sourceText: string
      sourceNote?: string
      signal: AbortSignal
    }) => api.recapMemoriesDistill(vars.sourceText, vars.sourceNote, vars.signal),
    onSuccess: (res, vars) => {
      if (vars.session !== sessionRef.current) return
      const next = (res.drafts ?? []).map((item, idx) => ({
        ...item,
        invalidation_condition: item.invalidation_condition ?? '',
        _key: `${Date.now()}-${idx}`,
        selected: true,
      }))
      setDrafts(next)
      if (next.length === 0) {
        setErrorMsg('未提炼出有效记忆卡草稿，请补充更具体的复盘规则后重试')
      }
    },
    onError: (err: unknown, vars) => {
      if (vars.session !== sessionRef.current) return
      setErrorMsg(err instanceof Error ? err.message : '复盘蒸馏失败，请重试')
    },
    onSettled: (_data, _err, vars) => {
      if (vars.session !== sessionRef.current) return
      distillAbortRef.current = null
      setIsDistilling(false)
    },
  })

  const batchMut = useMutation({
    mutationFn: (vars: { session: number; cards: MemoryCardCreate[] }) =>
      api.recapMemoriesBatchCreate(vars.cards),
    onSuccess: (res, vars) => {
      qc.invalidateQueries({ queryKey: QK.recapMemories() })
      toast(`已入库 ${res.cards.length} 张记忆卡`, 'success')
      if (vars.session === sessionRef.current) {
        handleClose()
      }
    },
    onError: (err: unknown, vars) => {
      if (vars.session !== sessionRef.current) return
      setErrorMsg(err instanceof Error ? err.message : '批量写入失败，请重试')
    },
    onSettled: (_data, _err, vars) => {
      if (vars.session !== sessionRef.current) return
      setIsCommitting(false)
    },
  })

  if (!open || !isAdmin) return null

  const selectedDrafts = drafts.filter(d => d.selected)
  const canCommit = selectedDrafts.length > 0 && selectedDrafts.every(
    d => d.title.trim() && d.condition.trim() && d.principle.trim(),
  )

  const handleDistill = () => {
    const trimmedText = sourceText.trim()
    if (!aiAvailable || !trimmedText || isDistilling || isCommitting) return
    sessionRef.current += 1
    const session = sessionRef.current
    distillAbortRef.current?.abort()
    const ctrl = new AbortController()
    distillAbortRef.current = ctrl
    setDrafts([])
    setErrorMsg(null)
    setIsDistilling(true)
    distillMut.mutate({
      session,
      sourceText: trimmedText,
      sourceNote: sourceNote.trim() || undefined,
      signal: ctrl.signal,
    })
  }

  const updateDraft = (key: string, patch: Partial<EditableDraft>) => {
    setDrafts(prev => prev.map(item => (item._key === key ? { ...item, ...patch } : item)))
  }

  const removeDraft = (key: string) => {
    setDrafts(prev => prev.filter(item => item._key !== key))
  }

  const handleCommit = () => {
    if (!canCommit || isDistilling || isCommitting) return
    const payload: MemoryCardCreate[] = selectedDrafts.map(d => ({
      stage: d.stage,
      title: d.title.trim(),
      condition: d.condition.trim(),
      principle: d.principle.trim(),
      invalidation_condition: (d.invalidation_condition ?? '').trim(),
      verification_status: 'pending',
      source_note: d.source_note.trim(),
      enabled: false,
    }))
    const session = sessionRef.current
    setErrorMsg(null)
    setIsCommitting(true)
    batchMut.mutate({ session, cards: payload })
  }

  return (
    <div
      className="fixed inset-0 z-[60] flex items-center justify-center bg-black/55 p-2 sm:p-4"
      onClick={handleClose}
      role="dialog"
      aria-modal="true"
      aria-label="复盘思路蒸馏"
    >
      <div
        className="flex max-h-[92vh] w-full max-w-3xl flex-col overflow-hidden rounded-card border border-border bg-surface shadow-2xl"
        onClick={e => e.stopPropagation()}
      >
        <div className="flex items-center justify-between gap-2 border-b border-border px-4 py-3 sm:px-5">
          <div className="flex items-center gap-2">
            <Sparkles className="h-4 w-4 text-accent" />
            <h2 className="text-sm font-semibold text-foreground">复盘思路蒸馏</h2>
          </div>
          <button
            type="button"
            onClick={handleClose}
            className="rounded p-1 text-muted hover:bg-elevated hover:text-foreground"
            aria-label="关闭弹窗"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="flex-1 space-y-4 overflow-y-auto px-4 py-4 sm:px-5">
          {!aiAvailable && (
            <div className="flex flex-wrap items-center gap-2 rounded-btn border border-warning/35 bg-warning/10 px-3 py-2 text-xs text-warning">
              <AlertTriangle className="h-4 w-4 shrink-0" />
              <span>{aiDisabledReason || '未配置 AI API Key，暂不可执行复盘蒸馏'}</span>
              <Link to="/settings?tab=ai" onClick={handleClose} className="ml-auto font-medium text-accent underline">
                前往配置 AI
              </Link>
            </div>
          )}

          <div className="space-y-2.5 rounded-card border border-border/70 bg-base/40 p-3.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <label htmlFor="distill-source-text" className="text-xs font-medium text-foreground">
                外部复盘文本或偏差笔记
              </label>
              <span className="font-mono text-[10px] text-muted">
                {sourceText.length} / {MAX_SOURCE_TEXT}
              </span>
            </div>
            <textarea
              id="distill-source-text"
              rows={5}
              maxLength={MAX_SOURCE_TEXT}
              value={sourceText}
              onChange={e => setSourceText(e.target.value)}
              placeholder="粘贴外部高质量复盘、盘面总结或当日研判偏差反思，AI 将按 4 个环节提炼结构化记忆卡草稿…"
              className="w-full resize-y rounded-btn border border-border bg-base px-3 py-2 text-xs leading-relaxed text-foreground placeholder:text-muted/60 focus:border-accent/50 focus:outline-none"
            />
            <div className="flex flex-wrap items-center gap-2">
              <input
                type="text"
                maxLength={120}
                value={sourceNote}
                onChange={e => setSourceNote(e.target.value)}
                placeholder="可选来源备注（如：2026-10-09 盘后复盘笔记，≤120字）"
                className="min-w-[14rem] flex-1 rounded-btn border border-border bg-base px-2.5 py-1.5 text-xs text-foreground placeholder:text-muted/60 focus:border-accent/50 focus:outline-none"
              />
              <button
                type="button"
                onClick={handleDistill}
                disabled={!aiAvailable || !sourceText.trim() || isDistilling || isCommitting}
                className="inline-flex items-center gap-1.5 rounded-btn bg-accent px-3.5 py-1.5 text-xs font-medium text-white hover:bg-accent/90 disabled:cursor-not-allowed disabled:opacity-50"
              >
                {isDistilling ? (
                  <><RefreshCw className="h-3.5 w-3.5 animate-spin" />正在蒸馏…</>
                ) : (
                  <><Sparkles className="h-3.5 w-3.5" />提炼草稿</>
                )}
              </button>
            </div>
          </div>

          {errorMsg && (
            <div className="flex items-start gap-2 rounded-btn border border-danger/35 bg-danger/10 px-3 py-2.5 text-xs text-danger">
              <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
              <span className="break-words">{errorMsg}</span>
            </div>
          )}

          {drafts.length > 0 && (
            <div className="space-y-3">
              <div className="flex items-center justify-between">
                <span className="text-xs font-semibold text-foreground">
                  候选草稿卡（已选 {selectedDrafts.length}/{drafts.length}）
                </span>
                <button
                  type="button"
                  onClick={() => {
                    const allSelected = drafts.every(d => d.selected)
                    setDrafts(prev => prev.map(d => ({ ...d, selected: !allSelected })))
                  }}
                  className="text-[11px] text-accent hover:underline"
                >
                  {drafts.every(d => d.selected) ? '取消全选' : '全选'}
                </button>
              </div>
              {drafts.map((item, idx) => (
                <div
                  key={item._key}
                  className={cn(
                    'space-y-2.5 rounded-card border p-3.5 transition-colors',
                    item.selected ? 'border-accent/40 bg-elevated/35' : 'border-border/60 bg-base/25 opacity-65',
                  )}
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <label className="inline-flex cursor-pointer items-center gap-1.5 text-xs font-medium text-foreground">
                      <input
                        type="checkbox"
                        checked={item.selected}
                        onChange={e => updateDraft(item._key, { selected: e.target.checked })}
                        className="rounded border-border accent-accent"
                      />
                      草稿 #{idx + 1}
                    </label>
                    <select
                      aria-label={`草稿 ${idx + 1} 所属环节`}
                      value={item.stage}
                      onChange={e => updateDraft(item._key, { stage: e.target.value as StageId })}
                      className="rounded-btn border border-border bg-base px-2 py-1 text-[11px] text-foreground focus:border-accent/50 focus:outline-none"
                    >
                      {STAGE_IDS.map(id => (
                        <option key={id} value={id}>0{STAGE_META[id].index}. {STAGE_META[id].label}</option>
                      ))}
                    </select>
                    <input
                      type="text"
                      maxLength={120}
                      value={item.source_note}
                      onChange={e => updateDraft(item._key, { source_note: e.target.value })}
                      placeholder="来源备注"
                      className="min-w-[8rem] flex-1 rounded-btn border border-border bg-base px-2 py-1 text-[11px] text-foreground focus:border-accent/50 focus:outline-none"
                    />
                    <button
                      type="button"
                      onClick={() => removeDraft(item._key)}
                      className="rounded p-1 text-muted hover:bg-elevated hover:text-danger"
                      title="移除草稿"
                      aria-label={`移除草稿 ${idx + 1}`}
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                  <input
                    type="text"
                    maxLength={60}
                    value={item.title}
                    onChange={e => updateDraft(item._key, { title: e.target.value })}
                    placeholder="标题（≤60字）"
                    className="w-full rounded-btn border border-border bg-base px-2.5 py-1.5 text-xs font-medium text-foreground focus:border-accent/50 focus:outline-none"
                  />
                  <textarea
                    rows={2}
                    maxLength={300}
                    value={item.condition}
                    onChange={e => updateDraft(item._key, { condition: e.target.value })}
                    placeholder="适用场景（≤300字）"
                    aria-label={`草稿 ${idx + 1} 适用场景`}
                    className="w-full resize-y rounded-btn border border-border bg-base px-2.5 py-1.5 text-xs text-foreground focus:border-accent/50 focus:outline-none"
                  />
                  <textarea
                    rows={2}
                    maxLength={500}
                    value={item.principle}
                    onChange={e => updateDraft(item._key, { principle: e.target.value })}
                    placeholder="复盘思路（≤500字）"
                    aria-label={`草稿 ${idx + 1} 复盘思路`}
                    className="w-full resize-y rounded-btn border border-border bg-base px-2.5 py-1.5 text-xs text-foreground focus:border-accent/50 focus:outline-none"
                  />
                  <textarea
                    rows={2}
                    maxLength={300}
                    value={item.invalidation_condition ?? ''}
                    onChange={e => updateDraft(item._key, { invalidation_condition: e.target.value })}
                    placeholder="反证条件（可选，≤300字）"
                    aria-label={`草稿 ${idx + 1} 反证条件`}
                    className="w-full resize-y rounded-btn border border-border bg-base px-2.5 py-1.5 text-xs text-foreground focus:border-accent/50 focus:outline-none"
                  />
                </div>
              ))}
            </div>
          )}
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border px-4 py-3 sm:px-5">
          <span className="text-[11px] text-muted">
            草稿仅预览不落盘，确认勾选后按「待验证 · 未启用」批量写入长期记忆库
          </span>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={handleClose}
              className="rounded-btn bg-elevated px-3.5 py-1.5 text-xs text-secondary hover:text-foreground"
            >
              取消
            </button>
            <button
              type="button"
              onClick={handleCommit}
              disabled={!canCommit || isDistilling || isCommitting}
              className="inline-flex items-center gap-1.5 rounded-btn bg-accent px-4 py-1.5 text-xs font-medium text-white hover:bg-accent/90 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {isCommitting ? (
                <><RefreshCw className="h-3.5 w-3.5 animate-spin" />写入中…</>
              ) : (
                <><Check className="h-3.5 w-3.5" />批量写入已选 ({selectedDrafts.length})</>
              )}
            </button>
          </div>
        </div>
      </div>
    </div>
  )
}
