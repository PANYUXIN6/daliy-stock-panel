import { useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Compass } from 'lucide-react'
import { api, type AuctionBenchmarkItem } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { toNavItems } from '@/lib/listNav'
import { fmtPct, priceColorClass } from '@/lib/format'
import { boardTag } from '@/components/stock-table/primitives'
import { openStockPreview } from '@/extensions/stockPreview'

export function AuctionBenchmarkCard({ date }: { date: string }) {
  const q = useQuery({ queryKey: QK.auctionBenchmark(date), queryFn: () => api.auctionBenchmark(date), staleTime: 300_000 })
  const d = q.data
  // 切股导航列表: 本期名单 (须在提前 return 之前 memo, 之后不能再放 hook)
  const navItems = useMemo(
    () => toNavItems((d?.items ?? []).map(i => ({ symbol: i.thscode, name: i.name }))),
    [d],
  )

  if (q.isLoading) {
    return (
      <div className="flex items-center gap-3 rounded-card border border-border bg-surface/80 px-4 py-3">
        <span className="grid h-8 w-8 shrink-0 animate-pulse place-items-center rounded bg-elevated">
          <Compass className="h-4 w-4 text-muted/50" />
        </span>
        <div className="flex items-center gap-2">
          <span className="h-3 w-14 animate-pulse rounded-full bg-elevated/80" />
          <span className="h-3 w-24 animate-pulse rounded-full bg-elevated/60" />
          <span className="h-3 w-20 animate-pulse rounded-full bg-elevated/40" />
        </div>
      </div>
    )
  }

  if (d?.state === 'source_unavailable') {
    return <p className="rounded-card border border-border bg-surface p-4 text-xs text-muted">盘前风向标需要配置 Fuyao 数据源。</p>
  }

  if (!d || d.state === 'no_data') {
    return (
      <div className="flex items-center gap-3 rounded-card border border-border bg-surface/50 px-4 py-3">
        <span className="grid h-8 w-8 shrink-0 place-items-center rounded bg-elevated/60">
          <Compass className="h-4 w-4 text-muted/50" />
        </span>
        <span className="text-[11px] text-muted">{q.isError ? '盘前风向标读取失败' : '当日暂无风向标归档，需配置 Fuyao 并完成盘后同步。'}</span>
        <button onClick={() => q.refetch()} className="ml-auto text-[10px] text-accent hover:underline">重试</button>
      </div>
    )
  }

  const items = d.items ?? []
  const isFallback = d.state === 'fallback_prev'
  const ocs = items.map(i => i.day0_oc).filter((v): v is number => v != null)
  const avgOc = ocs.length ? ocs.reduce((a, b) => a + b, 0) / ocs.length : null

  return (
    <div className="rounded-card border border-border bg-surface/80">
      {/* 头部 */}
      <div className="flex items-center gap-3 px-4 py-3">
        <span className="grid h-8 w-8 shrink-0 place-items-center rounded bg-cyan-500/15 text-cyan-500 ring-1 ring-cyan-500/20">
          <Compass className="h-4 w-4" />
        </span>
        <span className="leading-tight">
          <span className="flex items-center gap-2">
            <span className="text-[13px] font-semibold text-foreground">盘前风向标</span>
            {isFallback && (
              <span
                className="rounded border border-warning/30 bg-warning/10 px-1.5 py-px text-[9px] leading-tight text-warning"
                title="目标日名单不可用, 已自动显示上一期"
              >
                显示上一期
              </span>
            )}
          </span>
          <span className="mt-0.5 block text-[10px] text-muted">
            {d.trade_date} · {items.length} 只 · 同花顺竞价筛选
            {avgOc != null && (
              <> · 当日开盘买均值 <span className={priceColorClass(avgOc)}>{fmtPct(avgOc)}</span></>
            )}
          </span>
        </span>
      </div>

      {/* 名单 */}
      {items.length === 0 ? (
        <p className="border-t border-border/60 px-4 py-3 text-center text-[11px] text-muted">本期无名单数据</p>
      ) : (
        <div>
          <div className="flex items-center gap-2 border-t border-border/60 bg-elevated/50 px-4 py-1.5 text-[9px] font-medium uppercase tracking-wider text-muted/70">
            <span className="w-14 shrink-0">竞价</span>
            <span className="min-w-0 flex-1">股票</span>
            <span className="w-16 shrink-0 text-right">当日</span>
            <span className="w-16 shrink-0 text-right">次日</span>
          </div>
          {items.map((i: AuctionBenchmarkItem) => {
            const gap = i.auction_pct ?? null
            const chase = (gap ?? 0) >= 5
            return (
              <button
                key={i.thscode}
                type="button"
                onClick={() => openStockPreview({ symbol: i.thscode, name: i.name, navList: navItems })}
                className="flex w-full items-center gap-2 border-t border-border/30 px-4 py-2 text-left text-[11px] transition-colors hover:bg-accent/[0.05]"
                title={`查看 ${i.name ?? i.thscode} 详情 · 竞价 ${gap ?? '—'}%`}
              >
                <span className={('w-14 shrink-0 font-mono tabular-nums ' + priceColorClass(gap)).trim()}>
                  {gap == null ? '—' : fmtPct(gap / 100)}
                </span>
                <span className="flex min-w-0 flex-1 items-center gap-1.5">
                  <span className="truncate text-foreground">{i.name ?? i.thscode}</span>
                  <span className="shrink-0 font-mono text-[9px] text-muted">{i.ticker ?? i.thscode}</span>
                  {(() => { const b = boardTag(i.thscode); return b && (
                    <span className={`shrink-0 inline-flex items-center rounded border px-1 text-[8px] font-bold leading-tight ${b.color}`}>
                      {b.label}
                    </span>
                  ) })()}
                  {chase && (
                    <span
                      className="shrink-0 rounded border border-danger/30 bg-danger/10 px-1 text-[8px] font-medium leading-tight text-danger"
                      title="竞价高开达到 5%"
                    >
                      追高风险
                    </span>
                  )}
                  {(i.tags ?? []).slice(0, 2).map(t => (
                    <span key={t} className="max-w-24 truncate rounded-full bg-base/70 px-1.5 py-px text-[9px] text-muted" title={t}>
                      {t}
                    </span>
                  ))}
                </span>
                <span
                  className={('w-16 shrink-0 text-right font-mono tabular-nums ' + priceColorClass(i.day0_oc)).trim()}
                  title={i.day0_pct != null ? `全天 ${fmtPct(i.day0_pct)}` : undefined}
                >
                  {i.day0_oc == null ? '—' : fmtPct(i.day0_oc)}
                </span>
                <span className={('w-16 shrink-0 text-right font-mono tabular-nums ' + (i.d1_pct == null ? 'text-muted' : priceColorClass(i.d1_pct))).trim()}>
                  {i.d1_pct == null ? '—' : fmtPct(i.d1_pct)}
                </span>
              </button>
            )
          })}
        </div>
      )}
    </div>
  )
}
