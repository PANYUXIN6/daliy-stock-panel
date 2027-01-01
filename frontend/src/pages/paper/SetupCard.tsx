import { useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { CircleDollarSign, Zap } from 'lucide-react'
import { api, type PaperAutoMatchKind, type PaperAutoSizeMode } from '@/lib/api'
import { useCurrentUser } from '@/lib/auth'
import { cn } from '@/lib/cn'
import { QK } from '@/lib/queryKeys'
import { accountStorage } from '@/lib/sessionRuntime'
import { MethodHelp } from '@/components/MethodHelp'
import { EVENING_POOLS, formatEveningMatchId, parseEveningMatchId, toggleEveningPool } from './eveningPoolHelper'
import {
  loadNewAccountDefaults,
  NEW_ACCOUNT_DEFAULTS_KEY,
  SuggestInput,
  type SuggestOption,
} from './shared'

function useSetupCardState(accId: string, onDone: (createdId: string) => void) {
  const isAdmin = useCurrentUser()?.role === 'admin'
  const defaults = loadNewAccountDefaults()
  const [cash, setCash] = useState(defaults.cash)
  const [commissionWan, setCommissionWan] = useState(defaults.commissionWan)
  const [stampQian, setStampQian] = useState(defaults.stampQian)
  const [slippageBps, setSlippageBps] = useState(defaults.slippageBps)
  const [name, setName] = useState('')
  const [autoKind, setAutoKind] = useState<PaperAutoMatchKind>('strategy')
  const [autoId, setAutoId] = useState('')
  const [autoName, setAutoName] = useState('')
  const [autoSearch, setAutoSearch] = useState('')
  const [side, setSide] = useState<'buy' | 'sell' | 'auto'>('auto')
  const [sizeMode, setSizeMode] = useState<PaperAutoSizeMode>('pct_equity')
  const [sizeValue, setSizeValue] = useState('10')
  const [orderType, setOrderType] = useState<'market' | 'next_open' | 'close'>('next_open')
  const [cooldown, setCooldown] = useState('5')
  const [maxPositions, setMaxPositions] = useState('10')
  const [respectRecapWarnings, setRespectRecapWarnings] = useState(false)
  const [ruleWarn, setRuleWarn] = useState<string | null>(null)

  const strategiesQ = useQuery({ queryKey: QK.screenerStrategies('any', 'all'), queryFn: () => api.screenerStrategies(undefined, 'all'), staleTime: 60_000 })
  const rulesQ = useQuery({ queryKey: QK.monitorRules, queryFn: api.monitorRulesList, enabled: isAdmin, staleTime: 30_000 })

  const m = useMutation({
    mutationFn: async () => {
      const autoLabel = autoId.trim()
        ? (autoKind === 'evening_plan' ? `晚报·${formatEveningMatchId(autoId.trim())}` : (autoName || autoId.trim()))
        : ''
      const r = await api.paperCreateAccount({
        initial_cash: Number(cash),
        account_id: accId,
        name: name.trim() || autoLabel || undefined,
        commission_pct: Number(commissionWan) / 10000,
        stamp_tax_pct: Number(stampQian) / 1000,
        slippage_bps: Number(slippageBps),
      })
      if (autoId.trim()) {
        try {
          const ruleLabel = autoKind === 'evening_plan'
            ? `晚报跟单·${autoId.trim()}`
            : `跟${autoKind === 'strategy' ? '策略' : '规则'}·${autoName || autoId.trim()}`
          await api.paperAutoRuleCreate({
            name: ruleLabel,
            match_kind: autoKind,
            match_id: autoId.trim(),
            side,
            size_mode: sizeMode,
            size_value: sizeMode === 'evening_cap' ? 15 : Number(sizeValue),
            order_type: autoKind === 'evening_plan' ? 'market' : orderType,
            cooldown_days: Number(cooldown),
            max_positions: Math.max(0, Math.round(Number(maxPositions) || 0)),
            respect_recap_warnings: autoKind === 'evening_plan' ? respectRecapWarnings : false,
            enabled: true,
          }, r.account.id)
        } catch (err) {
          return { r, ruleError: String((err as Error).message || err) }
        }
      }
      return { r, ruleError: null as string | null }
    },
    onSuccess: ({ r, ruleError }) => {
      try { accountStorage.setItem(NEW_ACCOUNT_DEFAULTS_KEY, JSON.stringify({ cash, commissionWan, stampQian, slippageBps })) } catch { /* 静默 */ }
      if (ruleError) { setRuleWarn(ruleError); return }
      onDone(r.account.id)
    },
  })

  const autoQuery = (autoId ? (autoName || autoId) : autoSearch).trim().toLowerCase()
  const autoOptions: SuggestOption[] = autoKind === 'strategy'
    ? (strategiesQ.data?.presets ?? [])
        .filter(s => !autoQuery || s.name.toLowerCase().includes(autoQuery) || s.id.toLowerCase().includes(autoQuery) || (s.tags ?? []).some(t => t.toLowerCase().includes(autoQuery)))
        .map(s => ({
          value: s.id, label: s.name || s.id, desc: s.description || undefined,
          badges: [...(s.timeframes ?? []).map(tf => tf === '1d' ? '日线' : tf === '1m' ? '分钟' : tf), ...(s.tags ?? []).slice(0, 2)].slice(0, 3),
        }))
    : (rulesQ.data?.rules ?? [])
        .filter(r => !autoQuery || r.name.toLowerCase().includes(autoQuery) || r.id.toLowerCase().includes(autoQuery))
        .map(r => ({ value: r.id, label: r.name || r.id }))

  const sizeValid = sizeMode === 'evening_cap'
    || (Number(sizeValue) > 0 && (sizeMode !== 'pct_equity' || Number(sizeValue) <= 100))
  const valid = Number(cash) > 0 && Number(commissionWan) >= 0 && Number(stampQian) >= 0 && Number(slippageBps) >= 0 && (!autoId.trim() || sizeValid)
  return {
    isAdmin, cash, setCash, commissionWan, setCommissionWan, stampQian, setStampQian, slippageBps, setSlippageBps,
    name, setName, autoKind, setAutoKind, autoId, setAutoId, autoName, setAutoName, autoSearch, setAutoSearch,
    side, setSide, sizeMode, setSizeMode, sizeValue, setSizeValue, orderType, setOrderType,
    cooldown, setCooldown, maxPositions, setMaxPositions, respectRecapWarnings, setRespectRecapWarnings,
    ruleWarn, strategiesQ, rulesQ, m, autoOptions, valid,
  }
}

export function SetupCard({ accId, onDone, onCancel }: { accId: string; onDone: (createdId: string) => void; onCancel?: () => void }) {
  const s = useSetupCardState(accId, onDone)
  const segBtn = (active: boolean) => cn(
    'whitespace-nowrap rounded-btn border px-2 py-1 text-[11px] transition-colors',
    active ? 'border-accent/40 bg-accent/10 text-accent' : 'border-border text-muted hover:text-secondary',
  )

  return (
    <div className="p-5">
      <div className="flex items-center gap-2">
        <CircleDollarSign className="h-5 w-5 text-accent" />
        <h2 id="setup-card-title" className="text-[16px] leading-6 font-semibold">创建虚拟账户</h2>
      </div>
      <p className="mt-2 text-xs leading-relaxed text-muted">使用虚拟资金，按真实行情价格模拟撮合。</p>
      <label className="mt-4 block text-xs text-secondary">账户名称 (可选)</label>
      <input
        value={s.name}
        onChange={e => s.setName(e.target.value)}
        className="mt-1 w-full rounded-btn border border-border bg-base px-3 py-2 text-sm outline-none focus:border-accent/50"
        placeholder={
          s.autoId.trim()
            ? (s.autoKind === 'evening_plan'
              ? `默认: 晚报·${formatEveningMatchId(s.autoId.trim())}`
              : s.autoName
                ? `默认用${s.autoKind === 'strategy' ? '策略' : '规则'}名: ${s.autoName}`
                : (accId === 'default' ? '默认账户' : `账户 ${accId}`))
            : (accId === 'default' ? '默认账户' : `账户 ${accId}`)
        }
      />
      <label className="mt-3 block text-xs text-secondary">初始虚拟资金 (元)</label>
      <input type="number" value={s.cash} onChange={e => s.setCash(e.target.value)} className="mt-1 w-full rounded-btn border border-border bg-base px-3 py-2 font-mono text-sm outline-none focus:border-accent/50" placeholder="1000000" />
      <div className="mt-3 flex items-center gap-1 text-xs text-secondary">
        <span>费用</span>
        <MethodHelp label="新建账户费用口径"><p>费用采用与回测相同的模型。创建后可在「费用」中调整，本次设置会作为下次新建的默认值。</p></MethodHelp>
      </div>
      <div className="mt-1 grid grid-cols-3 gap-2">
        <div>
          <label className="block text-[11px] text-muted">佣金 (万)</label>
          <input type="number" step="0.1" min="0" value={s.commissionWan} onChange={e => s.setCommissionWan(e.target.value)} className="mt-1 w-full rounded-btn border border-border bg-base px-2 py-2 font-mono text-sm outline-none focus:border-accent/50" />
        </div>
        <div>
          <label className="block text-[11px] text-muted">印花税 (千)</label>
          <input type="number" step="0.1" min="0" value={s.stampQian} onChange={e => s.setStampQian(e.target.value)} className="mt-1 w-full rounded-btn border border-border bg-base px-2 py-2 font-mono text-sm outline-none focus:border-accent/50" />
        </div>
        <div>
          <label className="block text-[11px] text-muted">滑点 (bps)</label>
          <input type="number" step="1" min="0" value={s.slippageBps} onChange={e => s.setSlippageBps(e.target.value)} className="mt-1 w-full rounded-btn border border-border bg-base px-2 py-2 font-mono text-sm outline-none focus:border-accent/50" />
        </div>
      </div>

      <div className="mt-4 rounded-card border border-border bg-base/40 p-3">
        <div className="flex flex-wrap items-center gap-2">
          <Zap className="h-3.5 w-3.5 text-warning" />
          <span className="text-xs font-medium text-secondary">自动执行策略 (可选)</span>
          <span className="text-[10px] text-muted">创建后立即生效 · 信号触发按参数自动下单</span>
        </div>
        <div className="mt-2 flex flex-wrap items-center gap-2">
          <div className="flex flex-wrap gap-1">
            <button type="button" onClick={() => { s.setAutoKind('strategy'); s.setAutoId(''); s.setAutoName(''); s.setAutoSearch(''); s.setSide('auto'); if (s.sizeMode === 'evening_cap') { s.setSizeMode('pct_equity'); s.setSizeValue('10') } s.setOrderType('next_open'); s.setRespectRecapWarnings(false) }} className={segBtn(s.autoKind === 'strategy')}>策略</button>
            <button type="button" onClick={() => { s.setAutoKind('evening_plan'); s.setAutoId('all'); s.setAutoName(''); s.setAutoSearch(''); s.setSide('auto'); s.setSizeMode('evening_cap'); s.setSizeValue('15'); s.setOrderType('market'); s.setRespectRecapWarnings(false) }} className={segBtn(s.autoKind === 'evening_plan')}>晚报计划</button>
            {s.isAdmin && <button type="button" onClick={() => { s.setAutoKind('rule'); s.setAutoId(''); s.setAutoName(''); s.setAutoSearch(''); s.setSide(sd => (sd === 'auto' ? 'buy' : sd)); if (s.sizeMode === 'evening_cap') { s.setSizeMode('pct_equity'); s.setSizeValue('10') } s.setOrderType('next_open'); s.setRespectRecapWarnings(false) }} className={segBtn(s.autoKind === 'rule')}>监控规则</button>}
          </div>
          {s.autoKind === 'evening_plan' ? (
            <div className="flex min-w-44 flex-1 flex-wrap gap-1">
              {(() => {
                const sel = parseEveningMatchId(s.autoId)
                return (
                  <>
                    <button type="button" onClick={() => s.setAutoId('all')} className={segBtn(Boolean(s.autoId) && sel.isAll)}>全部池 (all)</button>
                    {EVENING_POOLS.map(pool => (
                      <button
                        type="button"
                        key={pool.id}
                        onClick={() => s.setAutoId(toggleEveningPool(s.autoId, pool.id))}
                        className={segBtn(Boolean(s.autoId) && !sel.isAll && sel.pools.includes(pool.id))}
                      >
                        {pool.label}
                      </button>
                    ))}
                  </>
                )
              })()}
            </div>
          ) : (
            <div className="min-w-44 flex-1">
              <SuggestInput
                value={s.autoId ? (s.autoName || s.autoId) : s.autoSearch}
                onChange={v => { s.setAutoSearch(v); s.setAutoId(''); s.setAutoName('') }}
                options={s.autoOptions}
                onSelect={opt => { s.setAutoId(opt.value); s.setAutoName(opt.label === opt.value ? '' : opt.label); s.setAutoSearch('') }}
                loading={s.autoKind === 'strategy' ? s.strategiesQ.isPending : s.rulesQ.isPending}
                placeholder={s.autoKind === 'strategy' ? '搜索策略 (中文名 / ID)' : '搜索监控规则'}
                className="w-full rounded-btn border border-border bg-base px-3 py-1.5 text-sm outline-none focus:border-accent/50"
              />
            </div>
          )}
          {s.autoId.trim() && (
            <button type="button" onClick={() => { s.setAutoId(''); s.setAutoName(''); s.setAutoSearch(''); s.setRespectRecapWarnings(false) }} className="rounded-btn border border-border px-2 py-1 text-[10px] text-muted hover:text-danger" title="不绑定自动规则">清除</button>
          )}
        </div>
        {(s.autoId || s.autoSearch).trim() && (
          <div className="mt-2 grid grid-cols-3 gap-2">
            {s.autoKind === 'strategy' ? (
              <div className="col-span-3 flex items-center gap-1.5 text-[10px] text-muted">
                <Zap className="h-3 w-3 text-accent" />入场信号自动买入 · 出场信号自动全平 — 完整执行策略周期
              </div>
            ) : s.autoKind === 'evening_plan' ? (
              <div className="col-span-3 flex flex-wrap items-center gap-2">
                <span className="text-[10px] text-muted">方向</span>
                <button type="button" onClick={() => s.setSide('auto')} className={segBtn(s.side === 'auto')}>自动买 + 破位止损</button>
                <button type="button" onClick={() => s.setSide('buy')} className={segBtn(s.side === 'buy')}>仅买入</button>
                <span className="text-[10px] text-muted">· 即时市价当轮撮合</span>
              </div>
            ) : (
              <div>
                <label className="block text-[10px] text-muted">方向</label>
                <div className="mt-1 flex flex-wrap gap-1">
                  <button type="button" onClick={() => s.setSide('buy')} className={segBtn(s.side === 'buy')}>买入</button>
                  <button type="button" onClick={() => s.setSide('sell')} className={segBtn(s.side === 'sell')}>卖出</button>
                </div>
              </div>
            )}
            <div className={s.sizeMode === 'evening_cap' ? 'col-span-2' : undefined}>
              <label className="block text-[10px] text-muted">
                {s.sizeMode === 'evening_cap' ? '仓位 (晚报动态上限)' : s.sizeMode === 'pct_equity' ? '仓位 (权益 %)' : '仓位 (元)'}
              </label>
              <div className="mt-1 flex flex-wrap items-center gap-1">
                {s.autoKind === 'evening_plan' && (
                  <button type="button" onClick={() => s.setSizeMode('evening_cap')} className={segBtn(s.sizeMode === 'evening_cap')}>动态仓位</button>
                )}
                {s.sizeMode !== 'evening_cap' && (
                  <input type="number" min="0" step={s.sizeMode === 'pct_equity' ? 1 : 1000} value={s.sizeValue} onChange={e => s.setSizeValue(e.target.value)} className="w-16 shrink-0 rounded-btn border border-border bg-base px-1.5 py-1 font-mono text-xs outline-none focus:border-accent/50" />
                )}
                <button
                  type="button"
                  onClick={() => {
                    if (s.sizeMode === 'evening_cap') { s.setSizeMode('pct_equity'); s.setSizeValue('15') }
                    else if (s.sizeMode === 'pct_equity') s.setSizeMode('fixed_amount')
                    else s.setSizeMode('pct_equity')
                  }}
                  className="whitespace-nowrap rounded-btn border border-border px-1.5 py-1 text-[10px] text-muted hover:text-accent"
                  title="切换仓位模式"
                >
                  {s.sizeMode === 'evening_cap' ? '改自定义' : s.sizeMode === 'pct_equity' ? '按比例' : '按金额'}
                </button>
              </div>
            </div>
            <div>
              <label className="block text-[10px] text-muted">最大持仓</label>
              <input type="number" min="0" step="1" value={s.maxPositions} onChange={e => s.setMaxPositions(e.target.value)} className="mt-1 w-full rounded-btn border border-border bg-base px-1.5 py-1 font-mono text-xs outline-none focus:border-accent/50" title="最多同时持有的标的数 (买入开新仓受限, 加仓/卖出不受限, 0 = 不限) — 与回测 max_positions 同口径" />
            </div>
            {s.autoKind !== 'evening_plan' && (
              <div className="col-span-2">
                <label className="block text-[10px] text-muted">订单类型</label>
                <div className="mt-1 flex flex-wrap gap-1">
                  {([['market', '即时'], ['next_open', '次日开盘'], ['close', '当日收盘']] as const).map(([v, t]) => (
                    <button type="button" key={v} onClick={() => s.setOrderType(v)} className={segBtn(s.orderType === v)}>{t}</button>
                  ))}
                </div>
              </div>
            )}
            <div>
              <label className="block text-[10px] text-muted">冷却 (天)</label>
              <input type="number" min="0" step="1" value={s.cooldown} onChange={e => s.setCooldown(e.target.value)} className="mt-1 w-full rounded-btn border border-border bg-base px-1.5 py-1 font-mono text-xs outline-none focus:border-accent/50" title="同标的触发后 N 个交易日内不重复下单" />
            </div>
            {s.autoKind === 'evening_plan' && (
              <label className="col-span-3 flex cursor-pointer items-start gap-1.5 pt-0.5 text-[11px] text-secondary">
                <input type="checkbox" checked={s.respectRecapWarnings} onChange={e => s.setRespectRecapWarnings(e.target.checked)} className="mt-0.5" />
                <span>过滤前日复盘证伪分支与负向预警股（保留正向卡位股）</span>
              </label>
            )}
          </div>
        )}
      </div>

      <div className="mt-4 flex gap-2">
        <button onClick={() => s.valid && s.m.mutate()} disabled={!s.valid || s.m.isPending} className="flex-1 rounded-btn bg-accent py-2 text-sm font-medium text-white transition-opacity hover:bg-accent/90 disabled:opacity-50">
          {s.m.isPending ? '创建中…' : s.ruleWarn ? '创建账户' : s.autoId.trim() ? '创建并绑定策略' : '创建账户'}
        </button>
        {onCancel && (
          <button onClick={onCancel} disabled={s.m.isPending} className="rounded-btn border border-border px-4 text-sm text-secondary transition-colors hover:bg-elevated hover:text-foreground disabled:opacity-50" title="放弃创建, 返回原账户">取消</button>
        )}
      </div>
      {s.ruleWarn && (
        <div className="mt-2 rounded-btn bg-warning/10 px-2 py-1.5 text-[11px] text-warning">
          账户已创建, 但策略绑定失败: {s.ruleWarn} — 可在账户面板「自动跟单规则」里手动补建。
          <button onClick={() => onDone(accId)} className="ml-1 underline underline-offset-2">完成</button>
        </div>
      )}
      {s.m.isError && <div className="mt-2 text-xs text-danger">{String((s.m.error as Error).message)}</div>}
    </div>
  )
}
