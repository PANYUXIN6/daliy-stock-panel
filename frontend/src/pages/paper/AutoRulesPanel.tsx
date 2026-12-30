import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Pencil, Plus, X } from 'lucide-react'
import { api, type PaperAutoRule } from '@/lib/api'
import { cn } from '@/lib/cn'
import { QK } from '@/lib/queryKeys'
import { AutoRuleForm } from './AutoRuleForm'
import { formatEveningMatchId } from './eveningPoolHelper'
import { fmtMoney, ORDER_TYPE_LABEL } from './shared'

const KIND_LABELS: Record<PaperAutoRule['match_kind'], string> = {
  strategy: '跟策略',
  rule: '跟规则',
  evening_plan: '晚报计划',
}

function sizeLabel(r: PaperAutoRule): string {
  if (r.size_mode === 'evening_cap') return '晚报动态仓位'
  if (r.size_mode === 'fixed_amount') return fmtMoney(r.size_value, 0)
  return `${r.size_value}% 权益`
}

export function AutoRulesPanel({ acc }: { acc: string }) {
  const qc = useQueryClient()
  const rulesQ = useQuery({ queryKey: QK.paperAutoRules(acc), queryFn: () => api.paperAutoRules(acc) })
  const rules = rulesQ.data?.rules ?? []
  const [formMode, setFormMode] = useState<'closed' | 'create' | 'edit'>('closed')
  const [editingRule, setEditingRule] = useState<PaperAutoRule | null>(null)
  const invalidate = () => qc.invalidateQueries({ queryKey: QK.paperAutoRules(acc) })

  useEffect(() => {
    setFormMode('closed')
    setEditingRule(null)
  }, [acc])

  const closeForm = () => {
    setFormMode('closed')
    setEditingRule(null)
  }

  const toggleM = useMutation({
    mutationFn: (args: { id: string; enabled: boolean }) => api.paperAutoRuleSetEnabled(args.id, args.enabled, acc),
    onSuccess: invalidate,
  })
  const deleteM = useMutation({
    mutationFn: (id: string) => api.paperAutoRuleDelete(id, acc),
    onSuccess: (_data, id) => {
      if (editingRule?.id === id) closeForm()
      invalidate()
    },
  })

  if (formMode !== 'closed') {
    return (
      <AutoRuleForm
        key={formMode === 'edit' ? (editingRule?.id ?? 'edit') : 'create'}
        acc={acc}
        editingRule={formMode === 'edit' ? editingRule : null}
        onDone={() => { closeForm(); invalidate() }}
        onCancel={closeForm}
      />
    )
  }

  return (
    <div className="rounded-card border border-border bg-surface p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="text-sm font-medium">自动跟单规则</div>
        <button
          type="button"
          onClick={() => { setEditingRule(null); setFormMode('create') }}
          className="flex items-center gap-1 rounded-btn bg-accent/10 px-2.5 py-1 text-xs text-accent transition-colors hover:bg-accent/20"
        >
          <Plus className="h-3 w-3" /> 新建规则
        </button>
      </div>
      <div className="mt-1 text-[11px] leading-relaxed text-muted">
        监控规则、策略或每日晚报计划触发时自动下单；晚报计划支持盘中右侧即时买入、14:30 尾盘先手及跨日破位止损
      </div>
      {rulesQ.isLoading ? (
        <div className="py-8 text-center text-xs text-muted">正在加载自动跟单规则…</div>
      ) : rulesQ.isError ? (
        <div role="alert" className="mt-3 rounded-btn border border-danger/30 bg-danger/10 px-3 py-2 text-xs text-danger">
          自动跟单规则加载失败。
          <button type="button" onClick={() => void rulesQ.refetch()} className="ml-2 underline">重试</button>
        </div>
      ) : rules.length === 0 ? (
        <div className="py-8 text-center text-xs text-muted">暂无规则 — 新建一条, 让策略信号或晚报计划自动进入模拟盘</div>
      ) : (
        <div className="mt-2 space-y-1.5">
          {rules.map(r => (
            <div key={r.id} className="flex flex-wrap items-center gap-x-2 gap-y-1 rounded-btn border border-border/40 px-2.5 py-2 text-xs transition-colors hover:bg-elevated/40">
              <span className={cn('h-1.5 w-1.5 shrink-0 rounded-full', r.enabled ? 'bg-bear' : 'bg-muted')} />
              <span className="max-w-36 shrink-0 truncate font-medium">{r.name}</span>
              <span className="shrink-0 rounded bg-elevated px-1.5 py-0.5 text-[10px] text-secondary">{KIND_LABELS[r.match_kind] ?? r.match_kind}</span>
              <span className="max-w-40 shrink-0 truncate font-mono text-[11px] text-muted" title={r.match_id}>
                {r.match_kind === 'evening_plan' ? formatEveningMatchId(r.match_id) : r.match_id}
              </span>
              <span className={cn('shrink-0 font-medium', r.side === 'buy' ? 'text-bull' : r.side === 'sell' ? 'text-bear' : 'text-accent')} title={r.side === 'auto' ? (r.match_kind === 'evening_plan' ? '自动: 晚报买点买入 · 破位止损全平' : '自动: 入场信号买入 · 出场信号全平') : undefined}>
                {r.side === 'auto' ? '自动' : r.side === 'buy' ? '买' : '卖'}
              </span>
              <span className="shrink-0 font-mono text-[11px] text-muted">{sizeLabel(r)}</span>
              <span className="shrink-0 text-[11px] text-muted">{ORDER_TYPE_LABEL[r.order_type] ?? r.order_type} · 冷却{r.cooldown_days}天</span>
              {r.max_positions != null && r.max_positions > 0 && (
                <span className="shrink-0 text-[11px] text-muted" title="最大同时持仓标的数 (0 = 不限)">≤{r.max_positions}仓</span>
              )}
              {r.match_kind === 'evening_plan' && r.respect_recap_warnings && (
                <span className="shrink-0 rounded-full border border-warning/40 bg-warning/10 px-1.5 py-0.5 text-[10px] text-warning">过滤复盘预警</span>
              )}
              <div className="ml-auto flex shrink-0 items-center gap-1">
                <button
                  type="button"
                  onClick={() => { setEditingRule(r); setFormMode('edit') }}
                  className="rounded p-1 text-muted hover:bg-elevated hover:text-foreground"
                  title="编辑规则"
                  aria-label={`编辑规则 ${r.name}`}
                >
                  <Pencil className="h-3.5 w-3.5" />
                </button>
                <button
                  type="button"
                  disabled={toggleM.isPending}
                  onClick={() => toggleM.mutate({ id: r.id, enabled: !r.enabled })}
                  className={cn('rounded-btn px-2 py-0.5 text-[10px] transition-colors disabled:opacity-50', r.enabled ? 'bg-bear/10 text-bear hover:bg-bear/20' : 'bg-elevated text-muted hover:text-secondary')}
                >
                  {r.enabled ? '停用' : '启用'}
                </button>
                <button
                  type="button"
                  disabled={deleteM.isPending}
                  onClick={() => deleteM.mutate(r.id)}
                  className="rounded p-0.5 text-muted hover:text-danger disabled:opacity-50"
                  title="删除规则"
                  aria-label={`删除规则 ${r.name}`}
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}
