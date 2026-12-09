import { useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { api, type PaperHolding } from '@/lib/api'
import { cn } from '@/lib/cn'
import { QK } from '@/lib/queryKeys'
import { boardTag } from '@/components/stock-table/primitives'
import { MethodHelp } from '@/components/MethodHelp'
import { fmtMoney, ORDER_TYPE_LABEL, SuggestInput, type SuggestOption } from './shared'

export function OrderForm({ acc, holdings = [], onDone }: { acc: string; holdings?: PaperHolding[]; onDone: () => void }) {
  const [symbol, setSymbol] = useState('')
  const [side, setSide] = useState<'buy' | 'sell'>('buy')
  const [qty, setQty] = useState('100')
  const [amount, setAmount] = useState('10000')
  const [qtyMode, setQtyMode] = useState<'qty' | 'amount'>('qty')
  const [orderType, setOrderType] = useState<'market' | 'next_open' | 'close'>('market')
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null)
  const sellPos = side === 'sell' ? holdings.find(h => h.symbol === symbol.trim().toUpperCase()) : undefined

  const m = useMutation({
    mutationFn: () =>
      api.paperOrderCreate({
        symbol: symbol.trim().toUpperCase(),
        side,
        ...(qtyMode === 'qty' ? { qty: Number(qty) } : { amount: Number(amount) }),
        order_type: orderType,
      }, acc),
    onSuccess: r => {
      setMsg({ ok: true, text: `已提交 ${ORDER_TYPE_LABEL[r.order.order_type]}单 ${r.order.side === 'buy' ? '买入' : '卖出'} ${r.order.symbol} x ${r.order.qty}` })
      onDone()
    },
    onError: e => setMsg({ ok: false, text: String((e as Error).message) }),
  })

  const canSubmit = symbol.trim().length >= 6
    && (qtyMode === 'qty' ? Number(qty) > 0 && Number(qty) % 100 === 0 : Number(amount) > 0)

  const symbolSearch = useQuery({
    queryKey: QK.instrumentSearch(symbol.trim(), 'stock,etf'),
    queryFn: () => api.instrumentSearch(symbol.trim(), 20, 'stock,etf'),
    enabled: symbol.trim().length > 0,
    staleTime: 30_000,
  })
  const symbolOptions: SuggestOption[] = (symbolSearch.data?.results ?? []).map(r => {
    const b = boardTag(r.symbol)
    return {
      value: r.symbol,
      label: r.name || r.code || r.symbol,
      left: r.symbol,
      hint: b ? <span className={cn('shrink-0 rounded border px-1 py-px text-[9px] leading-none', b.color)}>{b.label}</span> : null,
    }
  })

  return (
    <div className="rounded-card border border-border bg-surface p-4">
      <div className="text-sm font-medium">下单</div>
      <div className="mt-3 space-y-3">
        <div>
          <label className="text-[11px] text-muted">代码 (代码 / 中文名 / 拼音首字母联想)</label>
          <SuggestInput value={symbol} onChange={setSymbol} options={symbolOptions} onSelect={opt => setSymbol(opt.value)} loading={symbolSearch.isFetching} placeholder="600519.SH / 茅台 / MZ" className="mt-1 w-full rounded-btn border border-border bg-base px-3 py-1.5 font-mono text-sm uppercase outline-none focus:border-accent/50" />
          {side === 'sell' && (
            <div className="mt-1 text-[10px] text-muted">
              {sellPos ? `持有 ${sellPos.qty} 股 · T+1 可卖 ${sellPos.available_qty} 股 (含费用成本 ${fmtMoney(sellPos.avg_cost, 3)})` : symbol.trim() ? '该账户无此标的持仓' : '卖出前先选择持仓标的'}
            </div>
          )}
        </div>
        <div className="flex gap-2">
          {(['buy', 'sell'] as const).map(s => (
            <button key={s} onClick={() => setSide(s)} className={cn('flex-1 rounded-btn border py-1.5 text-xs font-medium transition-all duration-150 ease-smooth', side === s ? s === 'buy' ? 'border-bull/50 bg-bull/10 text-bull shadow-[0_0_0_1px_rgba(240,68,56,0.08)]' : 'border-bear/50 bg-bear/10 text-bear shadow-[0_0_0_1px_rgba(18,183,106,0.08)]' : 'border-border text-muted hover:border-border hover:bg-elevated/60 hover:text-secondary')}>
              {s === 'buy' ? '买入' : '卖出'}
            </button>
          ))}
        </div>
        <div>
          <div className="flex items-center justify-between">
            <label className="text-[11px] text-muted">{qtyMode === 'qty' ? '数量 (股, 100 的整数倍)' : '金额 (元, 按最近收盘价折算)'}</label>
            <div className="flex gap-1 text-[10px]">
              {(['qty', 'amount'] as const).map(mo => (
                <button key={mo} onClick={() => setQtyMode(mo)} className={cn('rounded px-1.5 py-px transition-colors', qtyMode === mo ? 'bg-elevated text-foreground' : 'text-muted hover:text-secondary')}>
                  {mo === 'qty' ? '按数量' : '按金额'}
                </button>
              ))}
            </div>
          </div>
          <input type="number" value={qtyMode === 'qty' ? qty : amount} onChange={e => (qtyMode === 'qty' ? setQty(e.target.value) : setAmount(e.target.value))} className="mt-1 w-full rounded-btn border border-border bg-base px-3 py-1.5 font-mono text-sm outline-none focus:border-accent/50" />
        </div>
        <div>
          <div className="flex items-center gap-1 text-[11px] text-muted">
            <span>订单类型</span>
            <MethodHelp label="模拟撮合口径">
              <p>交易时段的即时单按最新快照价计入滑点成交。ETF 即时单转为次日开盘单。</p>
              <p>次日开盘和当日收盘单由盘后流程按实际开盘价或收盘价撮合。</p>
              <p>当日买入次一交易日可卖（T+1）。停牌单顺延3日后过期。除权按因子调整数量与成本，并记录在台账中。</p>
            </MethodHelp>
          </div>
          <div className="mt-1 flex gap-1.5">
            {(Object.keys(ORDER_TYPE_LABEL) as Array<'market' | 'next_open' | 'close'>).map(t => (
              <button key={t} onClick={() => setOrderType(t)} className={cn('flex-1 rounded-btn border py-1 text-[11px] transition-colors', orderType === t ? 'border-accent/40 bg-accent/10 text-accent' : 'border-border text-muted hover:text-secondary')}>
                {ORDER_TYPE_LABEL[t]}
              </button>
            ))}
          </div>
        </div>
        <button onClick={() => canSubmit && m.mutate()} disabled={!canSubmit || m.isPending} className={cn('w-full rounded-btn py-2 text-sm font-medium text-white transition-all duration-150 ease-smooth disabled:opacity-40 disabled:cursor-not-allowed', side === 'buy' ? 'bg-bull hover:bg-bull/85' : 'bg-bear hover:bg-bear/85')}>
          {m.isPending ? '提交中…' : `${side === 'buy' ? '买入' : '卖出'} ${symbol.trim().toUpperCase() || ''}`}
        </button>
        {msg && (
          <div className={cn('rounded-btn border px-2 py-1.5 text-[11px]', msg.ok ? side === 'buy' ? 'border-bull/20 bg-bull/[0.06] text-bull' : 'border-bear/20 bg-bear/[0.06] text-bear' : 'border-danger/20 bg-danger/[0.06] text-danger')}>
            {msg.text}
          </div>
        )}
      </div>
    </div>
  )
}
