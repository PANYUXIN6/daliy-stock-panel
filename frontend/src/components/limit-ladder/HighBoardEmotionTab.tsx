import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Flame, RefreshCw, AlertTriangle, Zap } from 'lucide-react'
import { api, type AbnormalBadge, type HighBoardEmotionGroup, type HighBoardEmotionStock } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { cnDateFromUtc, fmtPct, fmtPrice, priceColorClass } from '@/lib/format'
import { toNavItems } from '@/lib/listNav'
import { DatePicker } from '@/components/DatePicker'
import { EmptyState } from '@/components/EmptyState'
import { ErrorState } from '@/components/ErrorState'
import { PageHeader } from '@/components/PageHeader'
import { StockPreviewDialog } from '@/components/StockPreviewDialog'
import {
  deviationValueClass,
  fmtSignedPct,
  formatAbnormalRule,
  formatRuleList,
  isGemBoard,
} from './abnormalFormat'

const GROUP_STYLES: Record<HighBoardEmotionGroup['id'], { border: string; badge: string; icon: typeof Flame }> = {
  severe: {
    border: 'border-l-rose-500',
    badge: 'bg-rose-500/15 text-rose-600 dark:text-rose-300',
    icon: AlertTriangle,
  },
  ordinary: {
    border: 'border-l-amber-500',
    badge: 'bg-amber-500/15 text-amber-700 dark:text-amber-300',
    icon: Flame,
  },
  approaching: {
    border: 'border-l-sky-500',
    badge: 'bg-sky-500/15 text-sky-700 dark:text-sky-300',
    icon: Zap,
  },
}

const BADGE_TONE_CLS: Record<string, string> = {
  danger: 'bg-rose-500/15 text-rose-600 dark:text-rose-300 border-rose-500/30',
  warning: 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/30',
  accent: 'bg-purple-500/15 text-purple-600 dark:text-purple-300 border-purple-500/30',
  info: 'bg-sky-500/15 text-sky-700 dark:text-sky-300 border-sky-500/30',
}

function formatBadgeText(b: AbnormalBadge, board: string, sameDirThreshold?: number | null): string {
  if (b.code === 'next_day_warning' && b.cap_pct != null) {
    const rule = formatAbnormalRule(b.binding_window ?? '10d', board, sameDirThreshold)
    return `安全 ${fmtSignedPct(b.cap_pct, 1)} · ${rule}`
  }
  return b.label
}

function DeviationCell({
  label,
  thresholdLabel,
  metric,
}: {
  label: string
  thresholdLabel: string
  metric?: { value: number | null; closeness: number | null } | null
}) {
  return (
    <div className="flex flex-col gap-0.5">
      <div className="flex items-center justify-between text-[10px] text-muted">
        <span>{label}</span>
        <span className="font-mono text-[9px] text-muted/70">{thresholdLabel}</span>
      </div>
      <div className={`font-mono text-[11px] tabular-nums ${deviationValueClass(metric ? { value: metric.value, threshold: 0, closeness: metric.closeness } : null)}`}>
        {fmtSignedPct(metric?.value)}
      </div>
    </div>
  )
}

function EmotionCard({
  stock,
  onClick,
}: {
  stock: HighBoardEmotionStock
  onClick: (symbol: string, name?: string) => void
}) {
  const code = stock.symbol.replace(/\.(SH|SZ|BJ)$/, '')
  const w3 = stock.windows['3d']
  const w10 = stock.windows['10d']
  const w30 = stock.windows['30d']
  const sd = stock.windows['same_dir_10d']
  const hr = stock.headroom
  const isTodayMode = hr?.mode === 'today'
  // 即将异动档主看一般异动(3日20%/30%)，异动与严重异动档主看严重异动(10日100%/30日200%/10日同向)
  const showOrdinaryPrimary = stock.tier === 'approaching'
  const capPct = showOrdinaryPrimary ? hr?.ordinary_cap_pct : hr?.severe_cap_pct
  const triggerPrice = showOrdinaryPrimary ? hr?.ordinary_trigger_price : hr?.severe_trigger_price
  const remPct = showOrdinaryPrimary ? hr?.remaining_ordinary_from_last_pct : hr?.remaining_severe_from_last_pct
  const capLabel = isTodayMode ? '今日安全涨幅' : '明日安全涨幅'
  const sameDirThreshold = sd?.threshold ?? hr?.same_dir_threshold ?? (isGemBoard(stock.board) ? 3 : 4)
  const ruleLabel = showOrdinaryPrimary
    ? formatAbnormalRule('3d', stock.board)
    : formatAbnormalRule(hr?.binding_window ?? '10d', stock.board, sameDirThreshold)
  const triggeredRuleText = formatRuleList(stock.triggered_rules, stock.board, sameDirThreshold)
  const willTriggerOnLimit = showOrdinaryPrimary ? hr?.limit_triggers_ordinary === true : hr?.limit_triggers_severe === true
  const isHighRiskBanner = stock.tier === 'ordinary' && stock.high_risk_severe
  const subReasonText = stock.tier === 'severe' && triggeredRuleText && stock.sub_reason === '当日触发严重异动'
    ? `当日触发 · ${triggeredRuleText}`
    : stock.sub_reason
  const w3ThresholdText = isGemBoard(stock.board) ? '30%' : '20%'

  const visibleBadges = stock.abnormal_badges.filter(b => b.code !== 'next_day_warning')

  return (
    <button
      type="button"
      onClick={() => onClick(stock.symbol, stock.name ?? undefined)}
      className={`flex flex-col gap-1.5 rounded-md border p-2.5 text-left transition-all cursor-pointer hover:border-accent/50 ${
        stock.is_halted
          ? 'border-rose-500/35 bg-rose-500/[0.04]'
          : isHighRiskBanner
            ? 'border-amber-500/35 bg-amber-500/[0.03]'
            : 'border-border bg-elevated/40'
      }`}
    >
      {/* 头部：名称 + 板块 + 板数 + 涨跌幅 */}
      <div className="flex items-center gap-1.5 min-w-0 w-full">
        <span className="truncate text-[13px] font-semibold text-foreground">{stock.name || stock.symbol}</span>
        {stock.board === '创业板' && (
          <span className="shrink-0 rounded-full border border-[#f97316]/30 bg-[#f97316]/12 px-1 text-[9px] text-[#f97316]">创</span>
        )}
        {stock.boards >= 1 && (
          <span className="shrink-0 rounded bg-bull/15 px-1 py-px text-[10px] font-semibold text-bull tabular-nums">
            {stock.boards}板
          </span>
        )}
        <span className={`ml-auto shrink-0 font-mono text-xs font-semibold tabular-nums ${stock.is_halted ? 'text-rose-500' : priceColorClass(stock.change_pct)}`}>
          {stock.is_halted ? '停牌' : fmtPct(stock.change_pct)}
        </span>
      </div>

      {/* 代码 + 现价 + 分档原因 */}
      <div className="flex items-center gap-1.5 text-[10px] text-muted w-full">
        <span className="font-mono">{code}</span>
        {stock.close != null && <span className="font-mono">{fmtPrice(stock.close)}</span>}
        <span className="ml-auto truncate text-secondary">{subReasonText}</span>
      </div>

      {/* 核心区：安全涨幅 + 触发规则（克制分隔，无多余色块套娃） */}
      {stock.is_halted ? (
        <div className="flex items-center justify-between gap-2 border-t border-border/50 pt-1.5 text-[10px]">
          <div className="flex flex-col">
            <span className="text-muted">停牌前10日偏离</span>
            <span className="font-mono text-xs font-semibold tabular-nums text-rose-600 dark:text-rose-300">
              {fmtSignedPct(stock.halt_info?.pre_halt_10d_dev)}
            </span>
          </div>
          <div className="flex flex-col items-end">
            <span className="text-muted">触发规则</span>
            <span className="font-medium text-rose-600 dark:text-rose-300">
              {stock.halt_info?.kind === 'immediate_severe_halt' ? '严重异动 · 特停' : '停牌核查'}
            </span>
          </div>
        </div>
      ) : capPct != null ? (
        <div className="flex flex-col gap-1 border-t border-border/50 pt-1.5">
          <div className="flex items-start justify-between gap-2">
            <div className="flex flex-col min-w-0">
              <span className="text-[10px] text-muted">{capLabel}</span>
              <div className="flex items-baseline gap-1.5 font-mono tabular-nums">
                <span className={`text-xs font-semibold ${
                  willTriggerOnLimit || capPct <= 0.105
                    ? 'text-rose-600 dark:text-rose-400'
                    : 'text-foreground'
                }`}>
                  {fmtSignedPct(capPct)}
                </span>
                {triggerPrice != null && triggerPrice > 0 && (
                  <span className="text-[10px] text-muted">{triggerPrice.toFixed(2)}元</span>
                )}
              </div>
            </div>
            <div className="flex flex-col items-end shrink-0">
              <span className="text-[10px] text-muted">触发规则</span>
              <span className="mt-0.5 text-[11px] font-medium text-foreground">
                {ruleLabel}
              </span>
            </div>
          </div>
          {(willTriggerOnLimit || (isTodayMode && remPct != null)) && (
            <div className="flex items-center justify-between gap-2 text-[10px]">
              {isTodayMode && remPct != null ? (
                <span className="font-mono tabular-nums text-muted">距现价 {fmtSignedPct(remPct)}</span>
              ) : (
                <span />
              )}
              {willTriggerOnLimit && (
                <span className="text-amber-600 dark:text-amber-300">
                  {isTodayMode ? '今日' : '明日'}涨停触{showOrdinaryPrimary ? '异动' : '严异'}
                </span>
              )}
            </div>
          )}
        </div>
      ) : null}

      {/* 固定双列：10日偏离 & 30日偏离（始终可见，轻量无进度条） */}
      {!stock.is_halted && (
        <div className="flex flex-col gap-1 border-t border-border/50 pt-1.5">
          <div className="grid grid-cols-2 gap-3">
            <DeviationCell label="10日偏离" thresholdLabel="100%" metric={w10} />
            <DeviationCell label="30日偏离" thresholdLabel="200%" metric={w30} />
          </div>
          {(w3?.value != null || (sd && (sd.up ?? 0) > 0)) && (
            <div className="flex flex-wrap items-center justify-between gap-x-2 text-[10px] font-mono tabular-nums text-muted/80">
              {w3?.value != null && (
                <span>3日 {fmtSignedPct(w3.value)}/{w3ThresholdText}</span>
              )}
              {sd && (sd.up ?? 0) > 0 && (
                <span>同向 {sd.up}/{sameDirThreshold}次</span>
              )}
            </div>
          )}
        </div>
      )}

      {/* 行为徽章 + 主驱动板块 */}
      <div className="flex flex-wrap items-center gap-1 pt-0.5">
        {stock.primary_sector ? (
          <>
            <span className="rounded-sm bg-orange-500/15 px-1.5 py-0.5 text-[10px] font-medium text-orange-700 dark:text-orange-300">
              {stock.primary_sector}
            </span>
            {stock.secondary_sectors[0] && (
              <span className="rounded-sm bg-orange-500/[0.07] px-1 py-0.5 text-[10px] text-orange-700/80 dark:text-orange-200/70">
                +{stock.secondary_sectors[0]}
              </span>
            )}
          </>
        ) : (
          <span className="rounded-sm bg-sky-500/10 px-1.5 py-0.5 text-[10px] text-sky-700 dark:text-sky-300">
            {stock.industry_l2 ? `${stock.industry_l2} · 独立` : '独立走强'}
          </span>
        )}
        {visibleBadges.map(b => (
          <span
            key={b.code}
            className={`rounded-sm border px-1 py-0.5 text-[9px] font-medium leading-none ${BADGE_TONE_CLS[b.tone ?? 'info'] ?? BADGE_TONE_CLS.info}`}
          >
            {formatBadgeText(b, stock.board, sameDirThreshold)}
          </span>
        ))}
      </div>
    </button>
  )
}

export function HighBoardEmotionTab({
  asOf,
  onDateChange,
  onStockClick,
}: {
  asOf: string
  onDateChange: (value: string) => void
  onStockClick?: (symbol: string, name?: string) => void
}) {
  const [board, setBoard] = useState<'all' | '主板' | '创业板'>('all')
  const [preview, setPreview] = useState<{ symbol: string; name?: string } | null>(null)
  const query = useQuery({
    queryKey: QK.highBoardEmotion(asOf || undefined),
    queryFn: () => api.highBoardEmotion(asOf || undefined),
    staleTime: 30_000,
    placeholderData: (prev, prevQuery) => {
      const prevKey = prevQuery?.queryKey as readonly unknown[] | undefined
      return prevKey?.[2] === (asOf || 'latest') ? prev : undefined
    },
  })

  const filteredGroups = useMemo(() => {
    return (query.data?.groups ?? []).map(group => {
      const stocks = board === 'all' ? group.stocks : group.stocks.filter(s => s.board === board)
      return { ...group, stocks, count: stocks.length }
    })
  }, [query.data, board])

  const navList = useMemo(
    () => toNavItems(filteredGroups.flatMap(g => g.stocks)),
    [filteredGroups],
  )
  const totalVisible = navList.length

  const openStock = (symbol: string, name?: string) => {
    if (onStockClick) onStockClick(symbol, name)
    else setPreview({ symbol, name })
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <PageHeader
        title="高标情绪"
        subtitle="沪深主板 + 创业板非 ST · 按异动红线三档收拢核心情绪股"
        className="flex-wrap"
        right={
          <div className="flex flex-wrap items-center gap-2">
            <DatePicker
              value={asOf || query.data?.as_of || cnDateFromUtc(new Date().toISOString())}
              onChange={onDateChange}
            />
            {asOf && (
              <button type="button" className="text-xs text-accent cursor-pointer" onClick={() => onDateChange('')}>
                返回最新
              </button>
            )}
            <div className="flex items-center rounded bg-elevated/60 p-0.5 text-xs">
              {([
                { id: 'all', label: '全部' },
                { id: '主板', label: 'A主板' },
                { id: '创业板', label: '创业板' },
              ] as const).map(opt => (
                <button
                  key={opt.id}
                  type="button"
                  onClick={() => setBoard(opt.id)}
                  className={`rounded px-2 py-0.5 transition-colors cursor-pointer ${
                    board === opt.id ? 'bg-accent/15 text-accent font-medium' : 'text-secondary hover:text-foreground'
                  }`}
                >
                  {opt.label}
                </button>
              ))}
            </div>
            <button
              type="button"
              onClick={() => query.refetch()}
              disabled={query.isFetching}
              aria-label="刷新高标情绪"
              className="rounded p-1.5 text-muted hover:bg-surface disabled:opacity-50 cursor-pointer"
            >
              <RefreshCw className={`h-4 w-4 ${query.isFetching ? 'animate-spin' : ''}`} />
            </button>
          </div>
        }
      />

      {query.data && !query.isError && (
        <div className="flex flex-wrap items-center gap-3 border-b border-border px-4 py-1.5 text-[11px] text-secondary">
          <span>严重异动 <strong className="text-rose-500 tabular-nums">{filteredGroups[0]?.count ?? 0}</strong></span>
          <span>异动 <strong className="text-amber-500 tabular-nums">{filteredGroups[1]?.count ?? 0}</strong></span>
          <span>即将异动 <strong className="text-sky-500 tabular-nums">{filteredGroups[2]?.count ?? 0}</strong></span>
          <span className="text-muted">合计 {totalVisible} 只</span>
          {query.data.is_intraday_estimate && (
            <span className="ml-auto rounded bg-amber-500/12 px-1.5 py-0.5 text-[10px] text-amber-600 dark:text-amber-300">
              盘中实时预估（按当前指数反解今日触线空间）
            </span>
          )}
        </div>
      )}

      {query.isLoading ? (
        <div role="status" className="flex flex-1 items-center justify-center text-muted">
          <RefreshCw className="mr-2 h-4 w-4 animate-spin" />加载高标情绪…
        </div>
      ) : query.isError ? (
        <ErrorState title="高标情绪加载失败" retrying={query.isFetching} onRetry={() => query.refetch()} />
      ) : totalVisible === 0 ? (
        <EmptyState
          icon={Flame}
          title="暂无高标情绪标的"
          hint="当前日期或筛选条件下暂无接近或触发异动的活跃多头标的"
        />
      ) : (
        <div className="min-h-0 flex-1 overflow-y-auto p-4 space-y-4">
          {filteredGroups.map(group => {
            const meta = GROUP_STYLES[group.id]
            const Icon = meta.icon
            return (
              <section
                key={group.id}
                aria-label={group.label}
                className={`rounded-lg border border-border border-l-4 ${meta.border} bg-surface/50`}
              >
                <div className="flex items-center gap-2 border-b border-border px-3 py-2">
                  <Icon className="h-4 w-4 text-foreground/80" />
                  <h2 className="text-sm font-bold text-foreground">{group.label}</h2>
                  <span className="text-xs text-muted">{group.subtitle}</span>
                  <span className={`ml-auto rounded-full px-2 py-0.5 text-[11px] font-semibold tabular-nums ${meta.badge}`}>
                    {group.count} 只
                  </span>
                </div>
                {group.stocks.length === 0 ? (
                  <p className="px-3 py-3 text-xs text-muted">本档暂无标的</p>
                ) : (
                  <div className="grid grid-cols-[repeat(auto-fill,minmax(260px,1fr))] gap-2.5 p-3">
                    {group.stocks.map(stock => (
                      <EmotionCard key={stock.symbol} stock={stock} onClick={openStock} />
                    ))}
                  </div>
                )}
              </section>
            )
          })}
        </div>
      )}

      {!onStockClick && (
        <StockPreviewDialog
          symbol={preview?.symbol ?? null}
          name={preview?.name ?? ''}
          navList={navList}
          onClose={() => setPreview(null)}
          onNavigate={(symbol, name) => setPreview({ symbol, name })}
        />
      )}
    </div>
  )
}
