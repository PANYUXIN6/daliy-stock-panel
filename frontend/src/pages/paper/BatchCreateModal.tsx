import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { GitCompare, X } from 'lucide-react'
import { api } from '@/lib/api'
import { useCurrentUser } from '@/lib/auth'
import { cn } from '@/lib/cn'
import { QK } from '@/lib/queryKeys'
import { accountStorage } from '@/lib/sessionRuntime'
import { Modal } from '@/components/Modal'
import {
  loadNewAccountDefaults,
  NEW_ACCOUNT_DEFAULTS_KEY,
  ORDER_TYPE_LABEL,
  SuggestInput,
  type SuggestOption,
} from './shared'

type BatchSourceRow = { name: string; kind: 'strategy' | 'rule'; matchId: string }

function useBatchCreateState(onCreated: (count: number) => void) {
  const isAdmin = useCurrentUser()?.role === 'admin'
  const qc = useQueryClient()
  const defaults = loadNewAccountDefaults()
  const [cash, setCash] = useState(defaults.cash)
  const [commissionWan, setCommissionWan] = useState(defaults.commissionWan)
  const [stampQian, setStampQian] = useState(defaults.stampQian)
  const [slippageBps, setSlippageBps] = useState(defaults.slippageBps)
  const [prefix, setPrefix] = useState('')
  const [rows, setRows] = useState<BatchSourceRow[]>([])
  const [quickKind, setQuickKind] = useState<'strategy' | 'rule'>('strategy')
  const [quickId, setQuickId] = useState('')
  const [ruleSide, setRuleSide] = useState<'buy' | 'sell'>('buy')
  const [sizeMode, setSizeMode] = useState<'fixed_amount' | 'pct_equity'>('pct_equity')
  const [sizeValue, setSizeValue] = useState('10')
  const [orderType, setOrderType] = useState<'market' | 'next_open' | 'close'>('next_open')
  const [cooldown, setCooldown] = useState('5')
  const [maxPositions, setMaxPositions] = useState('10')

  const strategiesQ = useQuery({ queryKey: QK.screenerStrategies('any', 'all'), queryFn: () => api.screenerStrategies(undefined, 'all'), staleTime: 60_000 })
  const rulesQ = useQuery({ queryKey: QK.monitorRules, queryFn: api.monitorRulesList, enabled: isAdmin, staleTime: 30_000 })

  const m = useMutation({
    mutationFn: () =>
      api.paperArenaCreate({
        initial_cash: Number(cash),
        name_prefix: prefix.trim() || undefined,
        commission_pct: Number(commissionWan) / 10000,
        stamp_tax_pct: Number(stampQian) / 1000,
        slippage_bps: Number(slippageBps),
        sources: rows.map(r => ({
          name: r.name.trim() || undefined,
          match_kind: r.kind,
          match_id: r.matchId.trim(),
          side: r.kind === 'strategy' ? 'auto' : ruleSide,
          size_mode: sizeMode,
          size_value: Number(sizeValue),
          order_type: orderType,
          cooldown_days: Number(cooldown),
          max_positions: Math.max(0, Math.round(Number(maxPositions) || 0)),
        })),
      }),
    onSuccess: r => {
      qc.invalidateQueries({ queryKey: QK.paperAll })
      try { accountStorage.setItem(NEW_ACCOUNT_DEFAULTS_KEY, JSON.stringify({ cash, commissionWan, stampQian, slippageBps })) } catch { /* 静默 */ }
      onCreated(r.created.length)
    },
  })

  const addRow = (row: BatchSourceRow) => setRows(prev => (prev.some(r => r.matchId === row.matchId) ? prev : [...prev, row]))
  const addAllStrategies = () => {
    const presets = (strategiesQ.data?.presets ?? []).slice(0, 20)
    setRows(prev => {
      const seen = new Set(prev.map(r => r.matchId))
      return [...prev, ...presets.filter(p => !seen.has(p.id)).map(p => ({ name: p.name || p.id, kind: 'strategy' as const, matchId: p.id }))]
    })
  }

  const valid = rows.length >= 1 && rows.every(r => r.matchId.trim().length > 0) && Number(cash) > 0 && Number(sizeValue) > 0
    && Number(commissionWan) >= 0 && Number(stampQian) >= 0 && Number(slippageBps) >= 0

  const quickQuery = quickId.trim().toLowerCase()
  const quickOptions: SuggestOption[] = quickKind === 'strategy'
    ? (strategiesQ.data?.presets ?? [])
        .filter(s => !quickQuery || s.name.toLowerCase().includes(quickQuery) || s.id.toLowerCase().includes(quickQuery) || (s.tags ?? []).some(t => t.toLowerCase().includes(quickQuery)))
        .map(s => ({
          value: s.id, label: s.name || s.id, desc: s.description || undefined,
          badges: [...(s.timeframes ?? []).map(tf => tf === '1d' ? '日线' : tf === '1m' ? '分钟' : tf), ...(s.tags ?? []).slice(0, 2)].slice(0, 3),
        }))
    : (rulesQ.data?.rules ?? [])
        .filter(r => !quickQuery || r.name.toLowerCase().includes(quickQuery) || r.id.toLowerCase().includes(quickQuery))
        .map(r => ({ value: r.id, label: r.name || r.id }))

  return {
    isAdmin, cash, setCash, commissionWan, setCommissionWan, stampQian, setStampQian, slippageBps, setSlippageBps,
    prefix, setPrefix, rows, setRows, quickKind, setQuickKind, quickId, setQuickId,
    ruleSide, setRuleSide, sizeMode, setSizeMode, sizeValue, setSizeValue,
    orderType, setOrderType, cooldown, setCooldown, maxPositions, setMaxPositions,
    strategiesQ, rulesQ, m, addRow, addAllStrategies, valid, quickOptions,
  }
}

export function BatchCreateModal({ onClose, onCreated }: { onClose: () => void; onCreated: (count: number) => void }) {
  const s = useBatchCreateState(onCreated)
  const inputCls = 'w-full rounded-btn border border-border bg-base px-2 py-1.5 font-mono text-sm outline-none focus:border-accent/50'
  const labelCls = 'block text-[11px] text-muted'

  return (
    <Modal onClose={onClose} labelledBy="arena-create-title" panelClassName="w-[94vw] max-w-3xl bg-surface border border-border rounded-card shadow-xl">
      <div className="max-h-[86vh] overflow-y-auto p-5">
        <div className="flex items-center gap-2">
          <GitCompare className="h-4 w-4 text-accent" />
          <h3 id="arena-create-title" className="text-sm font-semibold text-foreground">批量创建对比账户</h3>
        </div>

        <div className="mt-4 rounded-card border border-border bg-base/40 p-3">
          <div className="flex flex-wrap items-center gap-2">
            <div className="flex gap-1">
              {(['strategy', 'rule'] as const).filter(k => s.isAdmin || k !== 'rule').map(k => (
                <button key={k} onClick={() => { s.setQuickKind(k); s.setQuickId('') }} className={cn('rounded-btn border px-2 py-1 text-[11px] transition-colors', s.quickKind === k ? 'border-accent/40 bg-accent/10 text-accent' : 'border-border text-muted hover:text-secondary')}>
                  {k === 'strategy' ? '策略' : '监控规则'}
                </button>
              ))}
            </div>
            <div className="min-w-52 flex-1">
              <SuggestInput
                value={s.quickId}
                onChange={s.setQuickId}
                options={s.quickOptions}
                onSelect={opt => { s.addRow({ name: opt.label, kind: s.quickKind, matchId: opt.value }); s.setQuickId('') }}
                loading={s.quickKind === 'strategy' ? s.strategiesQ.isPending : s.rulesQ.isPending}
                placeholder={s.quickKind === 'strategy' ? '搜索策略加入对比 (中文名 / ID)' : '搜索监控规则加入对比'}
                className="w-full rounded-btn border border-border bg-base px-3 py-1.5 text-sm outline-none focus:border-accent/50"
              />
            </div>
            <button onClick={() => { const opt = s.quickOptions[0]; if (opt) { s.addRow({ name: opt.label, kind: s.quickKind, matchId: opt.value }); s.setQuickId('') } }} disabled={s.quickOptions.length === 0} className="rounded-btn bg-accent/10 px-2.5 py-1 text-[11px] text-accent transition-colors hover:bg-accent/20 disabled:opacity-40">添加</button>
            {s.quickKind === 'strategy' && (
              <button onClick={s.addAllStrategies} disabled={(s.strategiesQ.data?.presets ?? []).length === 0} className="rounded-btn border border-border px-2.5 py-1 text-[11px] text-secondary transition-colors hover:border-accent/40 hover:text-accent disabled:opacity-40" title="把现有策略各开一个账户 (最多 20 个)">
                全部策略一键加入 ({Math.min((s.strategiesQ.data?.presets ?? []).length, 20)})
              </button>
            )}
          </div>

          {s.rows.length === 0 ? (
            <div className="py-6 text-center text-[11px] text-muted">还没有来源 — 上面搜索添加, 或「全部策略一键加入」</div>
          ) : (
            <div className="mt-2 max-h-52 space-y-1 overflow-y-auto">
              {s.rows.map((r, i) => (
                <div key={r.matchId} className="flex items-center gap-2 rounded-btn px-2 py-1.5 text-xs hover:bg-elevated/40">
                  <span className="w-16 shrink-0 text-[10px] text-muted">{r.kind === 'strategy' ? '跟策略' : '跟规则'}</span>
                  <input value={r.name} onChange={e => s.setRows(prev => prev.map((x, j) => (j === i ? { ...x, name: e.target.value } : x)))} placeholder="账户名 (缺省用 ID)" className="min-w-0 flex-1 rounded-btn border border-border bg-base px-2 py-1 text-xs outline-none focus:border-accent/50" />
                  <span className="w-44 shrink-0 truncate font-mono text-[11px] text-muted" title={r.matchId}>{r.matchId}</span>
                  <button onClick={() => s.setRows(prev => prev.filter((_, j) => j !== i))} className="shrink-0 rounded p-0.5 text-muted hover:text-danger" title="移除"><X className="h-3.5 w-3.5" /></button>
                </div>
              ))}
            </div>
          )}
        </div>

        <div className="mt-4 grid grid-cols-2 gap-3 md:grid-cols-3">
          <div>
            <label className={labelCls}>每户初始资金 (元)</label>
            <input type="number" value={s.cash} onChange={e => s.setCash(e.target.value)} className={cn(inputCls, 'mt-1')} placeholder="200000" />
          </div>
          <div>
            <label className={labelCls}>账户名前缀 (可选)</label>
            <input value={s.prefix} onChange={e => s.setPrefix(e.target.value)} className={cn(inputCls, 'mt-1 font-sans')} placeholder="如: 第一期-" />
          </div>
          {s.rows.length > 0 && s.rows.every(r => r.kind === 'strategy') ? (
            <div className="self-end pb-1.5 text-[10px] leading-4 text-muted">入场信号买入 · 出场信号全平</div>
          ) : (
            <div>
              <label className={labelCls}>方向 (监控规则来源)</label>
              <div className="mt-1 flex gap-1.5">
                {(['buy', 'sell'] as const).map(sd => (
                  <button key={sd} onClick={() => s.setRuleSide(sd)} className={cn('flex-1 whitespace-nowrap rounded-btn border py-1 text-[11px] font-medium transition-colors', s.ruleSide === sd ? (sd === 'buy' ? 'border-bull/50 bg-bull/10 text-bull' : 'border-bear/50 bg-bear/10 text-bear') : 'border-border text-muted')}>
                    {sd === 'buy' ? '买入' : '卖出'}
                  </button>
                ))}
              </div>
            </div>
          )}
          <div>
            <label className={labelCls}>仓位模式 (全部来源)</label>
            <div className="mt-1 flex gap-1.5">
              <button onClick={() => s.setSizeMode('fixed_amount')} className={cn('flex-1 rounded-btn border py-1 text-[11px] transition-colors', s.sizeMode === 'fixed_amount' ? 'border-accent/40 bg-accent/10 text-accent' : 'border-border text-muted')}>固定金额</button>
              <button onClick={() => s.setSizeMode('pct_equity')} className={cn('flex-1 rounded-btn border py-1 text-[11px] transition-colors', s.sizeMode === 'pct_equity' ? 'border-accent/40 bg-accent/10 text-accent' : 'border-border text-muted')}>权益 %</button>
            </div>
          </div>
          <div>
            <label className={labelCls}>{s.sizeMode === 'fixed_amount' ? '每笔金额 (元)' : '每笔占权益 %'}</label>
            <input type="number" value={s.sizeValue} onChange={e => s.setSizeValue(e.target.value)} className={cn(inputCls, 'mt-1')} />
          </div>
          <div>
            <label className={labelCls}>订单类型</label>
            <div className="mt-1 flex gap-1">
              {(['next_open', 'close', 'market'] as const).map(t => (
                <button key={t} onClick={() => s.setOrderType(t)} className={cn('flex-1 rounded-btn border py-1 text-[10px] transition-colors', s.orderType === t ? 'border-accent/40 bg-accent/10 text-accent' : 'border-border text-muted hover:text-secondary')}>
                  {ORDER_TYPE_LABEL[t]}
                </button>
              ))}
            </div>
          </div>
          <div>
            <label className={labelCls}>冷却天数 (同标的)</label>
            <input type="number" value={s.cooldown} onChange={e => s.setCooldown(e.target.value)} className={cn(inputCls, 'mt-1')} />
          </div>
          <div>
            <label className={labelCls} title="最多同时持有的标的数 (买入开新仓受限, 0 = 不限) — 与回测 max_positions 同口径">最大持仓 (标的数)</label>
            <input type="number" min="0" step="1" value={s.maxPositions} onChange={e => s.setMaxPositions(e.target.value)} className={cn(inputCls, 'mt-1')} />
          </div>
          <div className="grid grid-cols-3 gap-2 md:col-span-2">
            <div><label className={labelCls}>佣金 (万)</label><input type="number" step="0.1" min="0" value={s.commissionWan} onChange={e => s.setCommissionWan(e.target.value)} className={cn(inputCls, 'mt-1')} /></div>
            <div><label className={labelCls}>印花税 (千)</label><input type="number" step="0.1" min="0" value={s.stampQian} onChange={e => s.setStampQian(e.target.value)} className={cn(inputCls, 'mt-1')} /></div>
            <div><label className={labelCls}>滑点 (bps)</label><input type="number" step="1" min="0" value={s.slippageBps} onChange={e => s.setSlippageBps(e.target.value)} className={cn(inputCls, 'mt-1')} /></div>
          </div>
        </div>

        <div className="mt-4 flex items-center gap-2">
          <button onClick={() => s.valid && s.m.mutate()} disabled={!s.valid || s.m.isPending} className="flex-1 rounded-btn bg-accent py-2 text-sm font-medium text-white transition-opacity hover:bg-accent/90 disabled:opacity-40">
            {s.m.isPending ? '创建中…' : `创建 ${s.rows.length || ''} 个账户`.replace('  ', ' ')}
          </button>
          <button onClick={onClose} className="rounded-btn border border-border px-4 py-2 text-sm text-secondary transition-colors hover:bg-elevated hover:text-foreground">取消</button>
        </div>
        {s.m.isError && <div className="mt-2 rounded-btn bg-danger/10 px-2 py-1.5 text-[11px] text-danger">{String((s.m.error as Error).message)}</div>}
        <div className="mt-2 text-[10px] leading-relaxed text-muted">
          创建后各账户立即参与盘中自动跟单 (规则触发 → 下单 → T+1 约束), 每交易日盘后管道统一结算定版净值, 对比榜单自动更新。
        </div>
      </div>
    </Modal>
  )
}
