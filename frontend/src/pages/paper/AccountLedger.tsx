import { useState } from 'react'
import { History, ListChecks, X } from 'lucide-react'
import type { PaperFill, PaperOrder, PaperRound } from '@/lib/api'
import { cn } from '@/lib/cn'
import { fmtPct, priceColorClass } from '@/lib/format'
import { fmtMoney, ORDER_TYPE_LABEL, STATUS_LABEL } from './shared'

export type LedgerTab = 'orders' | 'trades' | 'rounds'

export interface AccountLedgerProps {
  tab: LedgerTab
  onTabChange: (t: LedgerTab) => void
  allOrders: PaperOrder[]
  allFills: PaperFill[]
  rounds: PaperRound[]
  tradesLoading: boolean
  roundsLoading: boolean
  symbolNames: Record<string, string>
  stats?: {
    rounds: number
    win_rate: number
    profit_loss_ratio: number | null
    avg_holding_days: number
    realized_pnl: number
    max_drawdown: number | null
  }
  onCancelOrder: (id: string) => void
  onExportTradesCsv: () => void
}

function OrdersList({ orders, onCancelOrder }: { orders: PaperOrder[]; onCancelOrder: (id: string) => void }) {
  return (
    <div className="mt-2 space-y-1">
      {orders.length === 0 && <div className="py-6 text-center text-xs text-muted">暂无订单</div>}
      {orders.map(o => (
        <div key={o.id} className="flex items-center gap-2 rounded-btn px-2 py-1.5 text-xs hover:bg-elevated/50">
          <span className={cn('w-8 shrink-0 font-medium', o.side === 'buy' ? 'text-bull' : 'text-bear')}>
            {o.side === 'buy' ? '买入' : '卖出'}
          </span>
          <span className="w-24 shrink-0 font-mono">{o.symbol}</span>
          <span className="w-16 shrink-0 font-mono text-right">{o.qty}</span>
          <span className="w-16 shrink-0 text-muted">{ORDER_TYPE_LABEL[o.order_type]}</span>
          <span className={cn(
            'w-16 shrink-0 rounded-full px-1.5 py-px text-center text-[10px] leading-4',
            o.status === 'filled' ? 'bg-bear/10 text-bear'
              : o.status === 'expired' ? 'bg-warning/10 text-warning'
              : o.status === 'cancelled' ? 'bg-elevated text-muted'
              : 'bg-accent/10 text-accent',
          )}>
            {STATUS_LABEL[o.status]}
          </span>
          {o.status === 'pending' && o.postponed > 0 && (
            <span className="shrink-0 rounded-full bg-accent/10 px-1.5 py-px text-[10px] leading-4 text-accent" title={`涨跌停排队重试中, 已顺延 ${o.postponed}/${3} 日`}>
              排队 {o.postponed}/3
            </span>
          )}
          <span className="min-w-0 flex-1 truncate text-[11px] text-muted" title={o.reason ?? undefined}>
            {o.status === 'filled' && o.fill_price != null ? `@ ${fmtMoney(o.fill_price, 3)}` : o.reason ?? ''}
          </span>
          {o.status === 'pending' && (
            <button onClick={() => onCancelOrder(o.id)} className="shrink-0 rounded p-0.5 text-muted hover:text-foreground" title="撤单">
              <X className="h-3.5 w-3.5" />
            </button>
          )}
        </div>
      ))}
    </div>
  )
}

function TradesList({ trades, loading }: { trades: PaperFill[]; loading: boolean }) {
  return (
    <div className="mt-2 space-y-1">
      {loading && <div className="py-6 text-center text-xs text-muted">加载中…</div>}
      {!loading && trades.length === 0 && <div className="py-6 text-center text-xs text-muted">暂无成交</div>}
      {trades.map(f => {
        const qtyAfter = f.qty ?? Number(((f.qty_before ?? 0) * (f.factor ?? 1)).toFixed(6))
        return (
          <div key={`${f.seq}-${f.order_id ?? 'corp'}`} className="flex items-center gap-2 rounded-btn px-2 py-1.5 font-mono text-xs hover:bg-elevated/50">
            <span className="w-14 shrink-0 text-muted">{f.date}</span>
            {f.kind === 'corp_action' ? (
              <span className="text-accent">除权 ×{f.factor} ({f.symbol}: {f.qty_before} → {qtyAfter})</span>
            ) : (
              <>
                <span className={cn('w-8 shrink-0 font-sans font-medium', f.side === 'buy' ? 'text-bull' : 'text-bear')}>
                  {f.side === 'buy' ? '买入' : '卖出'}
                </span>
                <span className="w-24 shrink-0">{f.symbol}</span>
                <span className="w-16 shrink-0 text-right">{f.qty}</span>
                <span className="w-20 shrink-0 text-right">@ {fmtMoney(f.price, 3)}</span>
                <span className="w-16 shrink-0 text-right text-muted">费 {fmtMoney(f.fee)}</span>
              </>
            )}
          </div>
        )
      })}
    </div>
  )
}

function RoundsTable({ rounds, loading, symbolNames }: { rounds: PaperRound[]; loading: boolean; symbolNames: Record<string, string> }) {
  return (
    <div className="mt-2">
      {loading ? (
        <div className="py-6 text-center text-xs text-muted">加载中…</div>
      ) : rounds.length === 0 ? (
        <div className="py-6 text-center text-xs text-muted">暂无完整回合 — FIFO 配对买卖后在此展示每笔回合的盈亏明细</div>
      ) : (
        <table className="w-full text-xs">
          <thead>
            <tr className="text-left text-[10px] text-muted">
              <th className="py-1.5 font-normal">标的</th>
              <th className="py-1.5 text-right font-normal">数量</th>
              <th className="py-1.5 text-right font-normal">开仓日</th>
              <th className="py-1.5 text-right font-normal">平仓日</th>
              <th className="py-1.5 text-right font-normal">持有天数</th>
              <th className="py-1.5 text-right font-normal">回合盈亏</th>
              <th className="py-1.5 text-right font-normal">收益率</th>
            </tr>
          </thead>
          <tbody className="font-mono">
            {rounds.map((rt, i) => (
              <tr key={`${rt.symbol}-${rt.open_date}-${rt.close_date}-${i}`} className="border-t border-border/50 transition-colors hover:bg-elevated/40">
                <td className="py-1.5 font-sans">
                  {rt.symbol}
                  {symbolNames[rt.symbol] && <span className="ml-1.5 text-[10px] text-muted">{symbolNames[rt.symbol]}</span>}
                </td>
                <td className="py-1.5 text-right">{rt.qty}</td>
                <td className="py-1.5 text-right text-muted">{rt.open_date}</td>
                <td className="py-1.5 text-right text-muted">{rt.close_date}</td>
                <td className="py-1.5 text-right text-secondary">{rt.holding_days}天</td>
                <td className={cn('py-1.5 text-right', priceColorClass(rt.pnl))}>{(rt.pnl >= 0 ? '+' : '') + fmtMoney(rt.pnl, 0)}</td>
                <td className={cn('py-1.5 text-right', priceColorClass(rt.pnl_pct))}>{fmtPct(rt.pnl_pct / 100)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  )
}

export function AccountLedger({
  tab, onTabChange, allOrders, allFills, rounds, tradesLoading, roundsLoading,
  symbolNames, stats, onCancelOrder, onExportTradesCsv,
}: AccountLedgerProps) {
  const [showAllOrders, setShowAllOrders] = useState(false)
  const [showAllTrades, setShowAllTrades] = useState(false)
  const orders = showAllOrders ? allOrders : allOrders.slice(0, 20)
  const trades = showAllTrades ? allFills : allFills.slice(0, 30)

  return (
    <div className="rounded-card border border-border bg-surface p-4">
      <div className="flex flex-wrap items-center gap-2">
        {(['orders', 'trades', 'rounds'] as const).map(t => (
          <button key={t} onClick={() => onTabChange(t)} className={cn('flex items-center gap-1 rounded-btn px-2.5 py-1 text-xs transition-colors', tab === t ? 'bg-elevated text-foreground' : 'text-muted hover:text-secondary')}>
            {t === 'orders' && <><History className="h-3 w-3" />订单 {allOrders.length > 0 && <span className="text-[10px] text-muted">{allOrders.length}</span>}</>}
            {t === 'trades' && <>成交台账 {allFills.length > 0 && <span className="text-[10px] text-muted">{allFills.length}</span>}</>}
            {t === 'rounds' && <><ListChecks className="h-3 w-3" />回合明细 {rounds.length > 0 && <span className="text-[10px] text-muted">{rounds.length}</span>}</>}
          </button>
        ))}
        {tab === 'orders' && allOrders.length > 20 && (
          <button onClick={() => setShowAllOrders(v => !v)} className="rounded-btn border border-border px-1.5 py-0.5 text-[10px] text-muted transition-colors hover:border-accent/30 hover:text-accent">
            {showAllOrders ? '收起' : `显示全部 ${allOrders.length} 条`}
          </button>
        )}
        {tab === 'trades' && allFills.length > 30 && (
          <button onClick={() => setShowAllTrades(v => !v)} className="rounded-btn border border-border px-1.5 py-0.5 text-[10px] text-muted transition-colors hover:border-accent/30 hover:text-accent">
            {showAllTrades ? '收起' : `显示全部 ${allFills.length} 条`}
          </button>
        )}
        {tab === 'trades' && (
          <button onClick={onExportTradesCsv} disabled={allFills.length === 0} className="ml-auto rounded-btn border border-border px-2 py-1 text-[10px] text-muted transition-colors hover:border-accent/30 hover:text-accent disabled:cursor-not-allowed disabled:opacity-40" title="导出全部成交台账 (CSV, Excel 可直接打开)">
            导出 CSV
          </button>
        )}
        {stats && (
          <span className="ml-auto text-[11px] text-muted" title="回合为 FIFO 配对的完整买卖; 回撤按定版净值序列">
            回合 {stats.rounds} · 胜率 {stats.win_rate}% · 盈亏比 {stats.profit_loss_ratio ?? '--'} · 均持 {stats.avg_holding_days}天 · 回撤{' '}
            {stats.max_drawdown != null ? (stats.max_drawdown > 0 ? `-${stats.max_drawdown}%` : '0%') : '--'} ·{' '}
            <span className={cn('font-mono', priceColorClass(stats.realized_pnl))}>
              已实现 {stats.realized_pnl >= 0 ? '+' : ''}{fmtMoney(stats.realized_pnl, 0)}
            </span>
          </span>
        )}
      </div>
      {tab === 'orders' ? (
        <OrdersList orders={orders} onCancelOrder={onCancelOrder} />
      ) : tab === 'trades' ? (
        <TradesList trades={trades} loading={tradesLoading} />
      ) : (
        <RoundsTable rounds={rounds} loading={roundsLoading} symbolNames={symbolNames} />
      )}
    </div>
  )
}
