import { useEffect, useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { api, type PaperAutoMatchKind, type PaperAutoRule, type PaperAutoSizeMode } from '@/lib/api'
import { useCurrentUser } from '@/lib/auth'
import { cn } from '@/lib/cn'
import { QK } from '@/lib/queryKeys'
import { EVENING_POOLS, parseEveningMatchId, toggleEveningPool } from './eveningPoolHelper'
import { ORDER_TYPE_LABEL, SuggestInput, type SuggestOption } from './shared'

interface AutoRuleDraft {
  name: string
  matchKind: PaperAutoMatchKind
  matchId: string
  side: 'buy' | 'sell' | 'auto'
  sizeMode: PaperAutoSizeMode
  sizeValue: string
  orderType: 'market' | 'next_open' | 'close'
  cooldown: string
  maxPositions: string
  respectRecapWarnings: boolean
}

function emptyDraft(): AutoRuleDraft {
  return {
    name: '',
    matchKind: 'strategy',
    matchId: '',
    side: 'auto',
    sizeMode: 'fixed_amount',
    sizeValue: '10000',
    orderType: 'next_open',
    cooldown: '5',
    maxPositions: '10',
    respectRecapWarnings: false,
  }
}

function ruleToDraft(rule: PaperAutoRule): AutoRuleDraft {
  return {
    name: rule.name,
    matchKind: rule.match_kind,
    matchId: rule.match_id,
    side: rule.side,
    sizeMode: rule.size_mode,
    sizeValue: String(rule.size_value ?? 15),
    orderType: rule.order_type,
    cooldown: String(rule.cooldown_days ?? 0),
    maxPositions: String(rule.max_positions ?? 0),
    respectRecapWarnings: Boolean(rule.respect_recap_warnings),
  }
}

export function AutoRuleForm({
  acc,
  editingRule,
  onDone,
  onCancel,
}: {
  acc: string
  editingRule: PaperAutoRule | null
  onDone: () => void
  onCancel: () => void
}) {
  const isAdmin = useCurrentUser()?.role === 'admin'
  const isEdit = editingRule !== null
  const [draft, setDraft] = useState<AutoRuleDraft>(() => (editingRule ? ruleToDraft(editingRule) : emptyDraft()))
  const [msg, setMsg] = useState<string | null>(null)

  useEffect(() => {
    setDraft(editingRule ? ruleToDraft(editingRule) : emptyDraft())
    setMsg(null)
  }, [editingRule])

  const patch = (next: Partial<AutoRuleDraft>) => {
    setDraft(prev => ({ ...prev, ...next }))
    setMsg(null)
  }

  const switchKind = (k: PaperAutoMatchKind) => {
    if (k === 'evening_plan') {
      patch({
        matchKind: k,
        matchId: 'all',
        side: 'auto',
        sizeMode: 'evening_cap',
        sizeValue: '15',
        orderType: 'market',
        respectRecapWarnings: false,
      })
    } else if (k === 'strategy') {
      patch({
        matchKind: k,
        matchId: '',
        side: 'auto',
        sizeMode: draft.sizeMode === 'evening_cap' ? 'fixed_amount' : draft.sizeMode,
        sizeValue: draft.sizeMode === 'evening_cap' ? '10000' : draft.sizeValue,
        orderType: draft.orderType === 'market' ? 'next_open' : draft.orderType,
        respectRecapWarnings: false,
      })
    } else {
      patch({
        matchKind: k,
        matchId: '',
        side: draft.side === 'auto' ? 'buy' : draft.side,
        sizeMode: draft.sizeMode === 'evening_cap' ? 'fixed_amount' : draft.sizeMode,
        sizeValue: draft.sizeMode === 'evening_cap' ? '10000' : draft.sizeValue,
        orderType: draft.orderType === 'market' ? 'next_open' : draft.orderType,
        respectRecapWarnings: false,
      })
    }
  }

  const payload = {
    name: draft.name.trim(),
    match_kind: draft.matchKind,
    match_id: draft.matchId.trim(),
    side: draft.side,
    size_mode: draft.sizeMode,
    size_value: draft.sizeMode === 'evening_cap' ? 15 : Number(draft.sizeValue),
    order_type: draft.matchKind === 'evening_plan' ? 'market' as const : draft.orderType,
    cooldown_days: Math.max(0, Math.round(Number(draft.cooldown) || 0)),
    max_positions: Math.max(0, Math.round(Number(draft.maxPositions) || 0)),
    respect_recap_warnings: draft.matchKind === 'evening_plan' ? draft.respectRecapWarnings : false,
    enabled: editingRule ? editingRule.enabled : true,
  }

  const m = useMutation({
    mutationFn: () => (
      editingRule
        ? api.paperAutoRuleUpdate(editingRule.id, payload, acc)
        : api.paperAutoRuleCreate(payload, acc)
    ),
    onSuccess: onDone,
    onError: e => setMsg(String((e as Error).message)),
  })

  const sizeValid = draft.sizeMode === 'evening_cap'
    || (Number.isFinite(Number(draft.sizeValue)) && Number(draft.sizeValue) > 0 && (draft.sizeMode !== 'pct_equity' || Number(draft.sizeValue) <= 100))
  const valid = Boolean(draft.name.trim() && draft.matchId.trim() && sizeValid)

  const strategiesQ = useQuery({ queryKey: QK.screenerStrategies('any', 'all'), queryFn: () => api.screenerStrategies(undefined, 'all'), staleTime: 60_000 })
  const rulesQ = useQuery({ queryKey: QK.monitorRules, queryFn: api.monitorRulesList, enabled: isAdmin, staleTime: 30_000 })
  const idQuery = draft.matchId.trim().toLowerCase()
  const idOptions: SuggestOption[] = draft.matchKind === 'strategy'
    ? (strategiesQ.data?.presets ?? [])
        .filter(s => !idQuery || s.name.toLowerCase().includes(idQuery) || s.id.toLowerCase().includes(idQuery))
        .slice(0, 8)
        .map(s => ({ value: s.id, label: s.name || s.id, hint: <span className="shrink-0 font-mono text-[10px] text-muted">{s.id}</span> }))
    : (rulesQ.data?.rules ?? [])
        .filter(r => !idQuery || r.name.toLowerCase().includes(idQuery) || r.id.toLowerCase().includes(idQuery))
        .slice(0, 8)
        .map(r => ({ value: r.id, label: r.name || r.id, hint: <span className={cn('shrink-0 font-mono text-[10px]', r.enabled ? 'text-muted' : 'text-warning/70')}>{r.id}</span> }))

  const eveningSel = parseEveningMatchId(draft.matchId)
  const kinds: PaperAutoMatchKind[] = isAdmin ? ['strategy', 'evening_plan', 'rule'] : ['strategy', 'evening_plan']

  return (
    <div className="rounded-card border border-border bg-surface p-4">
      <div className="text-sm font-medium">{isEdit ? '编辑自动跟单规则' : '新建自动跟单规则'}</div>
      <div className="mt-3 grid grid-cols-1 gap-3 md:grid-cols-2">
        <div>
          <label className="text-[11px] text-muted">规则名称</label>
          <input value={draft.name} onChange={e => patch({ name: e.target.value })} placeholder={draft.matchKind === 'evening_plan' ? '如: 晚报全池自动跟单' : '如: 跟单前高突破'} className="mt-1 w-full rounded-btn border border-border bg-base px-3 py-1.5 text-sm outline-none focus:border-accent/50" />
        </div>
        <div>
          <label className="text-[11px] text-muted">跟什么</label>
          <div className="mt-1 flex flex-wrap gap-1.5">
            {kinds.map(k => (
              <button type="button" key={k} onClick={() => switchKind(k)} className={cn('flex-1 whitespace-nowrap rounded-btn border px-2 py-1 text-[11px] transition-colors', draft.matchKind === k ? 'border-accent/40 bg-accent/10 text-accent' : 'border-border text-muted hover:text-secondary')}>
                {k === 'strategy' ? '跟策略' : k === 'evening_plan' ? '晚报计划' : '跟监控规则'}
              </button>
            ))}
          </div>
        </div>

        {draft.matchKind === 'evening_plan' ? (
          <div className="md:col-span-2">
            <label className="text-[11px] text-muted">晚报跟单池（all 或多选 A / B / W / S）</label>
            <div className="mt-1 flex flex-wrap gap-1.5">
              <button
                type="button"
                onClick={() => patch({ matchId: 'all' })}
                className={cn('rounded-btn border px-2.5 py-1 text-[11px] transition-colors', eveningSel.isAll ? 'border-accent/40 bg-accent/10 text-accent' : 'border-border text-muted hover:text-secondary')}
              >
                全部池 (all)
              </button>
              {EVENING_POOLS.map(pool => {
                const active = !eveningSel.isAll && eveningSel.pools.includes(pool.id)
                return (
                  <button
                    type="button"
                    key={pool.id}
                    onClick={() => patch({ matchId: toggleEveningPool(draft.matchId, pool.id) })}
                    className={cn('rounded-btn border px-2.5 py-1 text-[11px] transition-colors', active ? 'border-accent/40 bg-accent/10 text-accent' : 'border-border text-muted hover:text-secondary')}
                  >
                    {pool.label}
                  </button>
                )
              })}
            </div>
            {!draft.matchId.trim() && <p className="mt-1 text-[10px] text-danger">请至少选择一个晚报观察池或选择「全部池 (all)」。</p>}
          </div>
        ) : (
          <div className="md:col-span-2">
            <label className="text-[11px] text-muted">{draft.matchKind === 'strategy' ? '策略 (输入中文名 / ID 联想, 留空聚焦看全部)' : '监控规则 (输入名称 / ID 联想)'}</label>
            <SuggestInput value={draft.matchId} onChange={v => patch({ matchId: v })} options={idOptions} onSelect={opt => patch({ matchId: opt.value })} loading={draft.matchKind === 'strategy' ? strategiesQ.isPending : rulesQ.isPending} placeholder={draft.matchKind === 'strategy' ? '如: 前高突破 / sg_...' : '如: 高位放量 / mrule_...'} className="mt-1 w-full rounded-btn border border-border bg-base px-3 py-1.5 font-mono text-sm outline-none focus:border-accent/50" />
          </div>
        )}

        {draft.matchKind === 'strategy' ? (
          <div className="self-end pb-1.5 text-[10px] leading-4 text-muted">入场信号买入 · 出场信号全平</div>
        ) : draft.matchKind === 'evening_plan' ? (
          <div>
            <label className="text-[11px] text-muted">方向</label>
            <div className="mt-1 flex gap-1.5">
              <button type="button" onClick={() => patch({ side: 'auto' })} className={cn('flex-1 whitespace-nowrap rounded-btn border px-2 py-1 text-[11px] font-medium transition-colors', draft.side === 'auto' ? 'border-accent/40 bg-accent/10 text-accent' : 'border-border text-muted')}>自动买 + 破位止损</button>
              <button type="button" onClick={() => patch({ side: 'buy' })} className={cn('flex-1 whitespace-nowrap rounded-btn border px-2 py-1 text-[11px] font-medium transition-colors', draft.side === 'buy' ? 'border-bull/50 bg-bull/10 text-bull' : 'border-border text-muted')}>仅买入</button>
            </div>
          </div>
        ) : (
          <div>
            <label className="text-[11px] text-muted">方向</label>
            <div className="mt-1 flex gap-1.5">
              {(['buy', 'sell'] as const).map(sd => (
                <button type="button" key={sd} onClick={() => patch({ side: sd })} className={cn('flex-1 whitespace-nowrap rounded-btn border py-1 text-[11px] font-medium transition-colors', draft.side === sd ? (sd === 'buy' ? 'border-bull/50 bg-bull/10 text-bull' : 'border-bear/50 bg-bear/10 text-bear') : 'border-border text-muted')}>
                  {sd === 'buy' ? '买入' : '卖出'}
                </button>
              ))}
            </div>
          </div>
        )}

        <div>
          <label className="text-[11px] text-muted">仓位</label>
          <div className="mt-1 flex flex-wrap gap-1.5">
            {draft.matchKind === 'evening_plan' && (
              <button type="button" onClick={() => patch({ sizeMode: 'evening_cap' })} className={cn('flex-1 whitespace-nowrap rounded-btn border px-2 py-1 text-[11px] transition-colors', draft.sizeMode === 'evening_cap' ? 'border-accent/40 bg-accent/10 text-accent' : 'border-border text-muted')}>晚报动态仓位</button>
            )}
            <button type="button" onClick={() => patch({ sizeMode: 'fixed_amount', sizeValue: draft.sizeMode === 'evening_cap' ? '10000' : draft.sizeValue })} className={cn('flex-1 whitespace-nowrap rounded-btn border px-2 py-1 text-[11px] transition-colors', draft.sizeMode === 'fixed_amount' ? 'border-accent/40 bg-accent/10 text-accent' : 'border-border text-muted')}>固定金额</button>
            <button type="button" onClick={() => patch({ sizeMode: 'pct_equity', sizeValue: draft.sizeMode === 'evening_cap' ? '15' : draft.sizeValue })} className={cn('flex-1 whitespace-nowrap rounded-btn border px-2 py-1 text-[11px] transition-colors', draft.sizeMode === 'pct_equity' ? 'border-accent/40 bg-accent/10 text-accent' : 'border-border text-muted')}>权益 %</button>
          </div>
        </div>

        {draft.sizeMode === 'evening_cap' ? (
          <div className="rounded-btn border border-border/60 bg-base/50 px-3 py-2 text-[11px] leading-relaxed text-secondary">
            晚报动态仓位：按 09:25 / 14:30 心法总仓位上限与准入标的数动态分仓，单票上限不超过 min(15% 权益, 总仓位上限 / max(准入数, 2))。
          </div>
        ) : (
          <div>
            <label className="text-[11px] text-muted">{draft.sizeMode === 'fixed_amount' ? '每笔金额 (元)' : '每笔占权益 % (≤100)'}</label>
            <input type="number" min="0" max={draft.sizeMode === 'pct_equity' ? 100 : undefined} value={draft.sizeValue} onChange={e => patch({ sizeValue: e.target.value })} className="mt-1 w-full rounded-btn border border-border bg-base px-3 py-1.5 font-mono text-sm outline-none focus:border-accent/50" />
          </div>
        )}

        <div>
          <label className="text-[11px] text-muted">订单类型</label>
          {draft.matchKind === 'evening_plan' ? (
            <div className="mt-1 rounded-btn border border-accent/30 bg-accent/5 px-3 py-1.5 text-[11px] text-accent">
              即时市价 (market) · 盘中右侧与破位止损当轮即时撮合
            </div>
          ) : (
            <div className="mt-1 flex gap-1.5">
              {(['next_open', 'close', 'market'] as const).map(t => (
                <button type="button" key={t} onClick={() => patch({ orderType: t })} className={cn('flex-1 rounded-btn border py-1 text-[11px] transition-colors', draft.orderType === t ? 'border-accent/40 bg-accent/10 text-accent' : 'border-border text-muted hover:text-secondary')}>
                  {ORDER_TYPE_LABEL[t]}
                </button>
              ))}
            </div>
          )}
        </div>

        <div>
          <label className="text-[11px] text-muted">冷却天数 (同标的)</label>
          <input type="number" min="0" step="1" value={draft.cooldown} onChange={e => patch({ cooldown: e.target.value })} className="mt-1 w-full rounded-btn border border-border bg-base px-3 py-1.5 font-mono text-sm outline-none focus:border-accent/50" />
        </div>
        <div>
          <label className="text-[11px] text-muted" title="最多同时持有的标的数 (买入开新仓受限, 0 = 不限) — 与回测 max_positions 同口径">最大持仓 (标的数)</label>
          <input type="number" min="0" step="1" value={draft.maxPositions} onChange={e => patch({ maxPositions: e.target.value })} className="mt-1 w-full rounded-btn border border-border bg-base px-3 py-1.5 font-mono text-sm outline-none focus:border-accent/50" />
        </div>

        {draft.matchKind === 'evening_plan' && (
          <div className="md:col-span-2 rounded-btn border border-border/60 bg-base/40 px-3 py-2">
            <label className="flex cursor-pointer items-start gap-2 text-xs text-foreground">
              <input
                type="checkbox"
                checked={draft.respectRecapWarnings}
                onChange={e => patch({ respectRecapWarnings: e.target.checked })}
                className="mt-0.5"
              />
              <span>
                <span className="font-medium">过滤前日复盘证伪分支与负向预警股</span>
                <span className="mt-0.5 block text-[11px] leading-relaxed text-muted">
                  开启后自动跳过前日四步复盘标为“主线证伪降级轮动 / 一波流套利”的分支及负向预警个股，保留正向卡位股（positive_karwei）。
                </span>
              </span>
            </label>
          </div>
        )}
      </div>
      <div className="mt-3 flex gap-2">
        <button type="button" onClick={() => valid && m.mutate()} disabled={!valid || m.isPending} className="flex-1 rounded-btn bg-accent py-2 text-sm font-medium text-white transition-opacity disabled:opacity-40">
          {m.isPending ? (isEdit ? '保存中…' : '创建中…') : (isEdit ? '保存修改' : '创建规则')}
        </button>
        <button type="button" onClick={onCancel} className="rounded-btn border border-border px-4 py-2 text-sm text-secondary transition-colors hover:text-foreground">取消</button>
      </div>
      {msg && <div role="alert" className="mt-2 rounded-btn bg-danger/10 px-2 py-1.5 text-[11px] text-danger">{msg}</div>}
    </div>
  )
}
