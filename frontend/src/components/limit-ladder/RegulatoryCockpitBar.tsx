import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { ShieldAlert, ShieldCheck, Shield, ChevronDown, Activity } from 'lucide-react'
import { api, type RegulatoryPatternSummary } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { fmtPct, priceColorClass } from '@/lib/format'

const STANCE_STYLE: Record<string, { badge: string; icon: typeof Shield }> = {
  tight: {
    badge: 'bg-rose-500/15 text-rose-600 dark:text-rose-300 border-rose-500/30',
    icon: ShieldAlert,
  },
  loose: {
    badge: 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/30',
    icon: ShieldCheck,
  },
  neutral: {
    badge: 'bg-slate-500/12 text-secondary border-border',
    icon: Shield,
  },
}

const SIGNAL_STYLE: Record<string, string> = {
  ebbing_confirmed: 'bg-rose-500/15 text-rose-600 dark:text-rose-300 border-rose-500/30',
  ebbing_warning: 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/30',
  space_breakthrough: 'bg-bull/15 text-bull border-bull/30',
  rule_arbitrage: 'bg-sky-500/15 text-sky-700 dark:text-sky-300 border-sky-500/30',
  normal: 'bg-elevated text-secondary border-border',
}

function fmtPoolRate(pool: RegulatoryPatternSummary): string {
  if (!pool || pool.valid_count === 0 || pool.avg_close_pct == null) return '—'
  return fmtPct(pool.avg_close_pct)
}

export function RegulatoryCockpitBar({
  asOf,
  onStockClick,
  onDateJump,
}: {
  asOf?: string
  onStockClick: (symbol: string, name?: string) => void
  onDateJump?: (dateStr: string) => void
}) {
  const [expanded, setExpanded] = useState(false)
  const { data, isLoading, isError } = useQuery({
    queryKey: QK.regulatoryStance(asOf || undefined),
    queryFn: () => api.regulatoryStance(asOf || undefined),
    staleTime: 60_000,
    placeholderData: (prev, prevQuery) => {
      const prevKey = prevQuery?.queryKey as readonly unknown[] | undefined
      return prevKey?.[2] === (asOf || 'latest') ? prev : undefined
    },
  })

  if (isLoading && !data) {
    return (
      <div className="shrink-0 border-b border-border bg-surface/40 px-4 py-1.5 text-[11px] text-muted">
        正在评估近 10 日监管尺度与模式溢价…
      </div>
    )
  }
  if (isError || !data || !data.as_of) {
    return null
  }

  const stanceMeta = STANCE_STYLE[data.stance] ?? STANCE_STYLE.neutral
  const StanceIcon = stanceMeta.icon
  const signalCls = SIGNAL_STYLE[data.emotion_signal.code] ?? SIGNAL_STYLE.normal
  const relay = data.pattern_premiums.high_board_relay
  const dodge = data.pattern_premiums.dodge_abnormal
  const brk = data.pattern_premiums.breakthrough
  const regHalts = data.halt_checks.filter(h => !h.is_matter_halt)

  return (
    <section
      aria-label="监管尺度与龙头情绪驾驶舱"
      className="shrink-0 border-b border-border bg-surface/60 text-xs"
    >
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5 px-4 py-1.5">
        {/* 监管尺度 */}
        <div className="flex items-center gap-1.5">
          <span className="text-[11px] text-muted">监管尺度</span>
          <span className={`inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[11px] font-semibold ${stanceMeta.badge}`}>
            <StanceIcon className="h-3 w-3" />
            {data.stance_label}
          </span>
        </div>

        <span className="hidden sm:inline text-border">·</span>

        {/* 昨日模式 T+1 溢价 */}
        <div className="flex flex-wrap items-center gap-x-2.5 gap-y-0.5 text-[11px]">
          <span className="text-muted">昨日模式T+1</span>
          <span>
            <span className="text-secondary">3板+接力 </span>
            <span className={`font-mono font-medium tabular-nums ${priceColorClass(relay.avg_close_pct)}`}>
              {fmtPoolRate(relay)}
            </span>
            {relay.pool_count > 0 && <span className="text-muted/70 ml-0.5">({relay.valid_count})</span>}
          </span>
          <span className="text-border">/</span>
          <span>
            <span className="text-secondary">绕异动 </span>
            <span className={`font-mono font-medium tabular-nums ${priceColorClass(dodge.avg_close_pct)}`}>
              {fmtPoolRate(dodge)}
            </span>
            {dodge.pool_count > 0 && <span className="text-muted/70 ml-0.5">({dodge.valid_count})</span>}
          </span>
          <span className="text-border">/</span>
          <span>
            <span className="text-secondary">破局 </span>
            <span className={`font-mono font-medium tabular-nums ${priceColorClass(brk.avg_close_pct)}`}>
              {fmtPoolRate(brk)}
            </span>
            {brk.pool_count > 0 && <span className="text-muted/70 ml-0.5">({brk.valid_count})</span>}
          </span>
        </div>

        <span className="hidden sm:inline text-border">·</span>

        {/* 情绪定性气泡（点击展开证据链） */}
        <button
          type="button"
          onClick={() => setExpanded(v => !v)}
          aria-expanded={expanded}
          className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-medium transition-colors cursor-pointer hover:brightness-110 ${signalCls}`}
          title={data.emotion_signal.summary}
        >
          <Activity className="h-3 w-3" />
          <span>{data.emotion_signal.label}</span>
          <ChevronDown className={`h-3 w-3 transition-transform ${expanded ? 'rotate-180' : ''}`} />
        </button>

        <span className="ml-auto hidden lg:inline truncate max-w-[420px] text-[11px] text-muted" title={data.stance_summary}>
          {data.stance_summary}
        </span>
      </div>

      {/* 可展开客观证据链 */}
      {expanded && (
        <div className="border-t border-border/70 bg-elevated/30 px-4 py-2.5 space-y-2.5 text-[11px]">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="text-secondary">
              <span className="font-medium text-foreground">定性依据（近 {data.window_days} 个交易日）：</span>
              {data.stance_summary} · {data.emotion_signal.summary}
            </p>
            <span className="text-muted tabular-nums">
              最高板 {data.emotion_signal.max_boards_today}（近3日峰值 {data.emotion_signal.peak_boards_3d}）
            </span>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-3 gap-2.5">
            {/* 1. 高标停牌核查证据 */}
            <div className="rounded border border-border bg-surface/60 p-2 space-y-1">
              <div className="flex items-center justify-between text-[11px] font-medium text-foreground">
                <span>高标停牌核查</span>
                <span className="text-muted">{regHalts.length} 例</span>
              </div>
              {regHalts.length === 0 ? (
                <p className="text-muted">近 {data.window_days} 日无高标特停样本</p>
              ) : (
                <ul className="space-y-1 max-h-28 overflow-y-auto">
                  {regHalts.map(h => (
                    <li key={`${h.symbol}-${h.halt_date}`} className="flex items-center gap-1.5 flex-wrap">
                      <button
                        type="button"
                        onClick={() => onStockClick(h.symbol, h.name ?? undefined)}
                        className="font-medium text-accent hover:underline cursor-pointer"
                      >
                        {h.name || h.symbol}
                      </button>
                      <button
                        type="button"
                        onClick={() => onDateJump?.(h.halt_date)}
                        className="font-mono text-[10px] text-muted hover:text-foreground cursor-pointer"
                      >
                        {h.halt_date.slice(5)}
                      </button>
                      <span className="rounded bg-rose-500/12 px-1 py-px text-[10px] text-rose-500">
                        {h.kind === 'untriggered_halt' ? '未触严异停牌' : '触线即停'}
                      </span>
                      {h.announcement_tag && (
                        <span className="text-[10px] text-amber-500">{h.announcement_tag}</span>
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </div>

            {/* 2. 严重异动容忍度 */}
            <div className="rounded border border-border bg-surface/60 p-2 space-y-1">
              <div className="flex items-center justify-between text-[11px] font-medium text-foreground">
                <span>严重异动 T+1 容忍度</span>
                <span className="text-muted">
                  共 {data.severe_tolerance.total_events} 例 · 晋级 {data.severe_tolerance.t1_promo_count}
                </span>
              </div>
              {data.severe_tolerance.samples.length === 0 ? (
                <p className="text-muted">近 {data.window_days} 日无触发严重异动标的</p>
              ) : (
                <ul className="space-y-1 max-h-28 overflow-y-auto">
                  {data.severe_tolerance.samples.slice(0, 8).map(ev => (
                    <li key={`${ev.symbol}-${ev.trigger_date}`} className="flex items-center gap-1.5">
                      <button
                        type="button"
                        onClick={() => onStockClick(ev.symbol, ev.name ?? undefined)}
                        className="font-medium text-accent hover:underline cursor-pointer truncate"
                      >
                        {ev.name || ev.symbol}
                      </button>
                      <button
                        type="button"
                        onClick={() => onDateJump?.(ev.trigger_date)}
                        className="font-mono text-[10px] text-muted hover:text-foreground cursor-pointer"
                      >
                        {ev.trigger_date.slice(5)}
                      </button>
                      <span className="ml-auto font-mono tabular-nums">
                        {ev.t1_date == null ? (
                          <span className="text-muted">待T+1</span>
                        ) : ev.t1_halted ? (
                          <span className="text-rose-500">停牌</span>
                        ) : (
                          <span className={priceColorClass(ev.t1_close_pct)}>
                            {fmtPct(ev.t1_close_pct)}{ev.t1_limit_up ? ' 晋级' : ev.t1_limit_down ? ' 跌停' : ''}
                          </span>
                        )}
                      </span>
                    </li>
                  ))}
                </ul>
              )}
            </div>

            {/* 3. 昨日战法池 T+1 样本 */}
            <div className="rounded border border-border bg-surface/60 p-2 space-y-1">
              <div className="flex items-center justify-between text-[11px] font-medium text-foreground">
                <span>昨日战法池今日反馈</span>
                <span className="text-muted">
                  大面率 {dodge.big_loss_rate != null ? `${(dodge.big_loss_rate * 100).toFixed(0)}%` : '—'}
                </span>
              </div>
              {([
                { label: '3板+接力', pool: relay },
                { label: '绕异动', pool: dodge },
                { label: '破局', pool: brk },
              ] as const).every(g => g.pool.samples.length === 0) ? (
                <p className="text-muted">昨日无高标接力 / 绕异动 / 破局样本</p>
              ) : (
                <div className="space-y-1 max-h-28 overflow-y-auto">
                  {([
                    { label: '接力', pool: relay },
                    { label: '绕异', pool: dodge },
                    { label: '破局', pool: brk },
                  ] as const).map(g => g.pool.samples.length > 0 && (
                    <div key={g.label} className="flex flex-wrap items-center gap-1">
                      <span className="rounded bg-elevated px-1 py-px text-[10px] text-muted">{g.label}</span>
                      {g.pool.samples.slice(0, 5).map(s => (
                        <button
                          key={`${g.label}-${s.symbol}`}
                          type="button"
                          onClick={() => onStockClick(s.symbol, s.name ?? undefined)}
                          className="inline-flex items-center gap-0.5 rounded border border-border/70 px-1 py-px hover:border-accent/50 cursor-pointer"
                        >
                          <span className="text-foreground">{s.name || s.symbol}</span>
                          <span className={`font-mono tabular-nums ${priceColorClass(s.close_pct)}`}>
                            {s.halted ? '停' : fmtPct(s.close_pct)}
                          </span>
                        </button>
                      ))}
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </section>
  )
}
