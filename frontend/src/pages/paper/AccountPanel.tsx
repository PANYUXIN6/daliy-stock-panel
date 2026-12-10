import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Banknote, PieChart, Settings, TrendingUp, Wallet } from 'lucide-react'
import { ApiError, api, type PaperFill, type PaperHolding, type PaperOrder, type PaperRound } from '@/lib/api'
import { cn } from '@/lib/cn'
import { fmtPct, priceColorClass } from '@/lib/format'
import { QK } from '@/lib/queryKeys'
import { toast } from '@/components/Toast'
import { fmtMoney, StatCard } from './shared'
import { NavChart } from './Charts'
import { OrderForm } from './OrderForm'
import { AutoRulesPanel } from './AutoRulesPanel'
import { DeleteAccountModal, FeeSettingsModal } from './AccountModals'
import { AccountLedger, type LedgerTab } from './AccountLedger'

function HoldingsTable({ holdings, symbolNames }: { holdings: PaperHolding[]; symbolNames: Record<string, string> }) {
  return (
    <div className="rounded-card border border-border bg-surface p-4">
      <div className="text-sm font-medium">当前持仓</div>
      {holdings.length === 0 ? (
        <div className="py-8 text-center text-xs text-muted">暂无持仓 — 右侧下单或等自动跟单触发</div>
      ) : (
        <table className="mt-2 w-full text-xs">
          <thead className="sticky top-0 bg-surface">
            <tr className="text-left text-[10px] text-muted">
              <th className="py-1.5 font-normal">代码</th>
              <th className="py-1.5 text-right font-normal">数量</th>
              <th className="py-1.5 text-right font-normal">可卖(T+1)</th>
              <th className="py-1.5 text-right font-normal">成本</th>
              <th className="py-1.5 text-right font-normal">现价</th>
              <th className="py-1.5 text-right font-normal">市值</th>
              <th className="py-1.5 text-right font-normal">盈亏</th>
            </tr>
          </thead>
          <tbody className="font-mono">
            {holdings.map(h => (
              <tr key={h.symbol} className="border-t border-border/50 transition-colors hover:bg-elevated/40">
                <td className="py-1.5 font-sans">
                  {h.symbol}
                  {symbolNames[h.symbol] && <span className="ml-1.5 text-[10px] text-muted">{symbolNames[h.symbol]}</span>}
                </td>
                <td className="py-1.5 text-right">{h.qty}</td>
                <td className="py-1.5 text-right text-muted">{h.available_qty}</td>
                <td className="py-1.5 text-right">{fmtMoney(h.avg_cost, 3)}</td>
                <td className="py-1.5 text-right">{fmtMoney(h.last_price, 3)}</td>
                <td className="py-1.5 text-right">{fmtMoney(h.market_value, 0)}</td>
                <td className={cn('py-1.5 text-right', priceColorClass(h.pnl))}>
                  {(h.pnl >= 0 ? '+' : '') + fmtMoney(h.pnl, 0)} ({fmtPct(h.pnl_pct / 100)})
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  )
}

function downloadTradesCsv(acc: string, fills: PaperFill[]) {
  if (fills.length === 0) return
  const esc = (v: string | number | null | undefined) => {
    const s = v == null ? '' : String(v)
    return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s
  }
  const lines = ['日期,代码,方向,数量,成交价,费用,类型,订单号']
  for (const f of fills) {
    lines.push([
      f.date, f.symbol,
      f.kind === 'corp_action' ? '除权' : f.side === 'buy' ? '买入' : '卖出',
      f.qty ?? '', f.price ?? '', f.fee ?? '', f.kind ?? 'fill', f.order_id ?? '',
    ].map(esc).join(','))
  }
  const blob = new Blob(['\ufeff' + lines.join('\n')], { type: 'text/csv;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = `模拟盘成交台账_${acc}_${new Date().toISOString().slice(0, 10)}.csv`
  a.click()
  URL.revokeObjectURL(url)
}

export function AccountPanel({ acc, name, onDeleted }: { acc: string; name?: string; onDeleted?: () => void }) {
  const qc = useQueryClient()
  const [tab, setTab] = useState<LedgerTab>('orders')
  const [feeOpen, setFeeOpen] = useState(false)
  const [deleteOpen, setDeleteOpen] = useState(false)

  const overviewQ = useQuery({ queryKey: QK.paperOverview(acc), queryFn: () => api.paperOverview(acc) })
  const ordersQ = useQuery({ queryKey: QK.paperOrders(acc), queryFn: () => api.paperOrders(undefined, acc) })
  const tradesQ = useQuery({ queryKey: QK.paperTrades(acc), queryFn: () => api.paperTrades(acc), enabled: tab === 'trades' })
  const navQ = useQuery({ queryKey: QK.paperNav(acc), queryFn: () => api.paperNav(acc) })
  const statsQ = useQuery({ queryKey: QK.paperStats(acc), queryFn: () => api.paperStats(acc) })
  const roundsQ = useQuery({ queryKey: QK.paperRounds(acc), queryFn: () => api.paperRounds(acc), enabled: tab === 'rounds' })
  const rounds: PaperRound[] = [...(roundsQ.data?.rounds ?? [])].reverse()

  const holdingSymbols = Array.from(new Set([
    ...(overviewQ.data?.holdings ?? []).map(h => h.symbol),
    ...rounds.map(r => r.symbol),
  ])).sort()
  const namesQ = useQuery({
    queryKey: ['instrument-names', holdingSymbols.join(',')],
    queryFn: () => api.instrumentNames(holdingSymbols),
    enabled: holdingSymbols.length > 0,
    staleTime: 300000,
  })
  const symbolNames = namesQ.data?.names ?? {}

  const invalidateAll = () => qc.invalidateQueries({ queryKey: QK.paperAll })
  const cancelM = useMutation({ mutationFn: (id: string) => api.paperOrderCancel(id, acc), onSuccess: invalidateAll })
  const queueM = useMutation({ mutationFn: (on: boolean) => api.paperSettings({ queue_limit_orders: on }, acc), onSuccess: invalidateAll })
  const freezeM = useMutation({
    mutationFn: (freeze: boolean) => api.paperFreeze(freeze, acc),
    onSuccess: invalidateAll,
    onError: (e: unknown) => {
      if (e instanceof ApiError) return
      if (e instanceof DOMException && e.name === 'AbortError') return
      toast(e instanceof Error ? e.message : '账户状态更新失败', 'error')
    },
  })

  if (overviewQ.isLoading) return <div className="py-8 text-center text-xs text-muted">加载中…</div>
  if (overviewQ.isError || !overviewQ.data) {
    return (
      <div className="flex flex-col items-center gap-2 py-8">
        <span className="text-xs text-secondary">账户数据加载失败，请重试</span>
        <button type="button" onClick={() => overviewQ.refetch()} disabled={overviewQ.isFetching} className="inline-flex items-center gap-1.5 rounded-md border border-border px-2.5 py-1 text-xs text-accent transition-colors hover:bg-elevated disabled:opacity-50">重试</button>
      </div>
    )
  }
  const ov = overviewQ.data
  if (!ov?.initialized) return <div className="py-8 text-center text-xs text-muted">账户未初始化</div>

  const holdings: PaperHolding[] = ov.holdings ?? []
  const allOrders: PaperOrder[] = ordersQ.data?.orders ?? []
  const allFills: PaperFill[] = tradesQ.data?.fills ?? []
  const nav = navQ.data?.nav ?? []
  const pnlPct = ov.initial_cash && ov.initial_cash > 0 ? ((ov.total_pnl ?? 0) / ov.initial_cash) * 100 : 0

  const exportTradesCsv = async () => {
    let fills = tradesQ.data?.fills
    if (!fills) {
      try {
        const res = await qc.fetchQuery({ queryKey: QK.paperTrades(acc), queryFn: () => api.paperTrades(acc) })
        fills = res.fills ?? []
      } catch (e) {
        if (!(e instanceof ApiError) && !(e instanceof DOMException && e.name === 'AbortError')) {
          toast(e instanceof Error ? e.message : '导出成交台账失败', 'error')
        }
        return
      }
    }
    downloadTradesCsv(acc, fills)
  }

  return (
    <div>
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <span className="text-sm font-medium">{name || acc}</span>
        <span className="font-mono text-[10px] text-muted">{acc}</span>
        {ov.status === 'frozen' && <span className="rounded-full bg-warning/15 px-2 py-0.5 text-[10px] text-warning">已冻结</span>}
        {ov.queue_limit_orders && (
          <span className="rounded-full bg-accent/15 px-2 py-0.5 text-[10px] text-accent" title="触及涨跌停不直接拒单, 转次日开盘重试 (最多顺延 3 日)">涨跌停排队</span>
        )}
        <button onClick={() => setFeeOpen(true)} className="ml-auto flex items-center gap-1 rounded-btn border border-border px-2 py-0.5 text-[11px] text-muted transition-colors hover:border-accent/40 hover:text-accent" title={`佣金 ${((ov.fees?.commission_pct ?? 0) * 10000).toFixed(1)}‱ (最低5元) · 印花税 ${((ov.fees?.stamp_tax_pct ?? 0) * 1000).toFixed(1)}‰ 仅卖出 · 滑点 ${ov.fees?.slippage_bps ?? 0}bps — 点击调整`}>
          <Settings className="h-3 w-3" />
          佣金 {((ov.fees?.commission_pct ?? 0) * 10000).toFixed(1)}‱ · 印花税 {((ov.fees?.stamp_tax_pct ?? 0) * 1000).toFixed(1)}‰ · 滑点 {ov.fees?.slippage_bps ?? 0}bps
        </button>
        <button onClick={() => freezeM.mutate(ov.status !== 'frozen')} disabled={freezeM.isPending} className="rounded-btn border border-border px-2 py-0.5 text-[11px] text-muted transition-colors hover:border-warning/40 hover:text-warning disabled:cursor-not-allowed disabled:opacity-50">
          {ov.status === 'frozen' ? '解冻账户' : '冻结账户'}
        </button>
        <button onClick={() => setDeleteOpen(true)} className="rounded-btn border border-border px-2 py-0.5 text-[11px] text-muted transition-colors hover:border-danger/40 hover:text-danger" title="删除账户及其全部数据 (不可恢复)">删除账户</button>
      </div>

      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <StatCard label="总资产 (虚拟)" value={fmtMoney(ov.total)} icon={Wallet} iconCls="text-accent" />
        <StatCard label="现金" value={fmtMoney(ov.cash)} icon={Banknote} iconCls="text-muted" />
        <StatCard label="持仓市值" value={fmtMoney(ov.market_value)} icon={PieChart} iconCls="text-muted" />
        <StatCard label="累计盈亏" value={`${(ov.total_pnl ?? 0) >= 0 ? '+' : ''}${fmtMoney(ov.total_pnl)} (${fmtPct(pnlPct / 100)})`} valueClass={priceColorClass((ov.total_pnl ?? 0) / (ov.initial_cash || 1))} icon={TrendingUp} iconCls={priceColorClass((ov.total_pnl ?? 0) / (ov.initial_cash || 1))} />
      </div>

      <div className="mt-4 grid grid-cols-1 gap-4 xl:grid-cols-[1fr_320px]">
        <div className="min-w-0 space-y-4">
          <div className="rounded-card border border-border bg-surface p-4">
            <div className="text-sm font-medium">净值曲线 <span className="ml-1 text-[10px] text-muted">按交易日收盘定版</span></div>
            {nav.length > 0 ? <NavChart nav={nav} /> : <div className="py-10 text-center text-xs text-muted">暂无定版净值 — 交易日盘后管道自动结算</div>}
          </div>
          <HoldingsTable holdings={holdings} symbolNames={symbolNames} />
          <AccountLedger tab={tab} onTabChange={setTab} allOrders={allOrders} allFills={allFills} rounds={rounds} tradesLoading={tradesQ.isLoading} roundsLoading={roundsQ.isLoading} symbolNames={symbolNames} stats={statsQ.data} onCancelOrder={id => cancelM.mutate(id)} onExportTradesCsv={exportTradesCsv} />
        </div>
        <div className="space-y-4">
          <OrderForm acc={acc} holdings={holdings} onDone={invalidateAll} />
          <AutoRulesPanel acc={acc} />
          <div className="rounded-card border border-border/60 bg-base/40 p-3 text-[11px] leading-relaxed text-muted">
            <div className="flex items-center justify-between">
              <span title="开启后, 触及涨停的买入/触及跌停的卖出不再直接过期, 转次日开盘重试 (最多顺延 3 日)">涨跌停排队次日重试</span>
              <button onClick={() => queueM.mutate(!ov.queue_limit_orders)} disabled={queueM.isPending} className={cn('relative h-4 w-8 shrink-0 rounded-full transition-colors', ov.queue_limit_orders ? 'bg-accent' : 'bg-border')} aria-label="涨跌停排队次日重试开关">
                <span className={cn('absolute top-0.5 h-3 w-3 rounded-full bg-white shadow transition-all', ov.queue_limit_orders ? 'left-[18px]' : 'left-0.5')} />
              </button>
            </div>
          </div>
        </div>
      </div>

      {feeOpen && ov.fees && <FeeSettingsModal accId={acc} fees={ov.fees} queue={!!ov.queue_limit_orders} onSaved={() => setFeeOpen(false)} onClose={() => setFeeOpen(false)} />}
      {deleteOpen && (
        <DeleteAccountModal acc={acc} name={name} holdingsCount={holdings.length} onClose={() => setDeleteOpen(false)} onDeleted={() => { setDeleteOpen(false); invalidateAll(); onDeleted?.() }} />
      )}
    </div>
  )
}
