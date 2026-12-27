import { AbnormalBadge } from '@/components/AbnormalMove'
import type { ConsolidationWatch, ConsolidationWatchItem } from '@/lib/api'
import { fmtPct, fmtPrice, priceColorClass } from '@/lib/format'
import { boardLabels } from './EveningFilters'

function isFiniteNum(v: unknown): v is number {
  return typeof v === 'number' && Number.isFinite(v)
}

function distanceToUpper(item: ConsolidationWatchItem): number | null {
  if (isFiniteNum(item.distance_to_upper_close)) return item.distance_to_upper_close
  if (isFiniteNum(item.close) && isFiniteNum(item.prior_upper_close) && item.prior_upper_close > 0) {
    return item.close / item.prior_upper_close - 1
  }
  return null
}

/** 供五池重合行与 P 池头部共用的简短形态标签。 */
export function formatConsolidationTag(item: ConsolidationWatchItem): string {
  if (item.state === 'breakout') return '放量突破'
  const day = `第 ${item.sessions_since_anchor} 天`
  if (item.grade === 'strong') return `强势横盘${day}`
  if (item.grade === 'normal') return `正常横盘${day}`
  return `横盘待核验${day}`
}

function badgeToneClass(item: ConsolidationWatchItem): string {
  if (item.state === 'breakout') return 'border-bull/40 bg-bull/10 text-bull'
  if (item.grade === 'strong') return 'border-accent/40 bg-accent/10 text-accent'
  if (item.grade === 'normal') return 'border-border bg-elevated text-secondary'
  return 'border-warning/40 bg-warning/10 text-warning'
}

/** 按设计文档约定生成单行形态判定依据。 */
export function formatConsolidationEvidence(item: ConsolidationWatchItem): string {
  const parts: string[] = [item.name]
  const dist = distanceToUpper(item)

  if (item.state === 'breakout') {
    parts.push(`启动后第 ${item.sessions_since_anchor} 天 · 放量突破`)
    if (isFiniteNum(item.breakout_volume_ratio)) {
      parts.push(`突破量比 ${item.breakout_volume_ratio.toFixed(2)}倍`)
    }
    const upperText = isFiniteNum(item.prior_upper_close)
      ? `前收盘上沿 ${fmtPrice(item.prior_upper_close)}${dist !== null ? `（${fmtPct(dist)}）` : ''}`
      : null
    if (upperText) parts.push(upperText)
    parts.push(`启动日 ${fmtPct(item.anchor_return)}`)
    parts.push(`收盘区间宽 ${(item.range_pct * 100).toFixed(2)}%`)
    parts.push(`成交量为启动日 ${Math.round(item.volume_vs_anchor * 100)}%`)
    return parts.join(' · ')
  }

  parts.push(formatConsolidationTag(item))
  parts.push(`启动日 ${fmtPct(item.anchor_return)}`)
  parts.push(`收盘区间宽 ${(item.range_pct * 100).toFixed(2)}%`)
  parts.push(`成交量为启动日 ${Math.round(item.volume_vs_anchor * 100)}%`)

  if (item.grade === null) {
    parts.push('MA5 缺失待核验')
  } else if (item.held_ma5 === true) {
    parts.push('连续守住 MA5')
  } else if (item.held_ma5 === false) {
    parts.push(item.grade === 'strong' ? '收回 MA5（期间曾跌破）' : '守住多空线（低于 MA5）')
  } else {
    parts.push('MA5 守住待核验')
  }

  if (dist !== null) {
    parts.push(dist <= 0 ? `距前收盘上沿 ${(Math.abs(dist) * 100).toFixed(2)}%` : `超前收盘上沿 ${fmtPct(dist)}`)
  }
  return parts.join(' · ')
}

export function ConsolidationOverlapBadge({ item }: { item: ConsolidationWatchItem }) {
  return (
    <span
      data-consolidation-overlap={item.symbol}
      title={formatConsolidationEvidence(item)}
      className={`inline-flex max-w-full items-center rounded-full border px-2 py-0.5 text-[10px] font-medium leading-tight ${badgeToneClass(item)}`}
    >
      {formatConsolidationTag(item)}
    </span>
  )
}

function itemRiskNotes(item: ConsolidationWatchItem): string[] {
  const notes = [...new Set((item.risks ?? []).filter(Boolean))]
  const finStatus = item.financial_risk?.status
  if (
    (finStatus === 'unverified' || finStatus === 'unknown') &&
    !notes.some(n => n.includes('财务'))
  ) {
    notes.push('财务风险待核验')
  }
  return notes
}

function ConsolidationWatchRow({
  item,
  tradeDate,
  standaloneList,
  onOpenStock,
}: {
  item: ConsolidationWatchItem
  tradeDate: string
  standaloneList: ConsolidationWatchItem[]
  onOpenStock?: (item: ConsolidationWatchItem, list: ConsolidationWatchItem[]) => void
}) {
  const isNew = item.is_new === true || item.first_signal_date === tradeDate
  const displayClose = isFiniteNum(item.raw_close) ? item.raw_close : item.close
  const risks = itemRiskNotes(item)
  const boardText = item.board ? (boardLabels[item.board] ?? item.board) : null

  return (
    <li
      data-consolidation-stock={item.symbol}
      data-consolidation-state={item.state}
      className="rounded-lg border border-border bg-elevated/35 p-3 sm:px-4"
    >
      <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1.5">
        <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
          {onOpenStock ? (
            <button
              type="button"
              onClick={() => onOpenStock(item, standaloneList)}
              aria-label={`${item.name}查看当前行情`}
              className="truncate text-left text-sm font-semibold text-foreground underline-offset-4 hover:text-accent hover:underline focus-visible:outline-accent"
            >
              {item.name}
            </button>
          ) : (
            <span className="truncate text-sm font-semibold text-foreground">{item.name}</span>
          )}
          <span className="font-mono text-xs text-muted">{item.symbol}</span>
          {boardText && <span className="text-[11px] text-secondary">{boardText}</span>}
          <span className={`inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-medium leading-tight ${badgeToneClass(item)}`}>
            {formatConsolidationTag(item)}
          </span>
          {isNew && (
            <span className="inline-flex items-center rounded-full border border-accent/35 bg-accent/10 px-1.5 py-0.5 text-[10px] font-medium text-accent">
              新增
            </span>
          )}
          {item.primary_branch && (
            <span className="inline-flex items-center rounded border border-border bg-surface px-1.5 py-0.5 text-[11px] text-secondary">
              主线：{item.primary_branch.name}
            </span>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5 font-mono text-xs tabular-nums">
          <span className="text-foreground">收 {fmtPrice(displayClose)}</span>
          {isFiniteNum(item.change_pct) && (
            <span className={priceColorClass(item.change_pct)}>{fmtPct(item.change_pct)}</span>
          )}
          <span className="text-secondary">MA5 {fmtPrice(item.ma5)}</span>
          <span className="text-secondary">多空线 {fmtPrice(item.bull_bear_line)}</span>
          <span className="text-secondary">前上沿 {fmtPrice(item.prior_upper_close)}</span>
        </div>
      </div>

      <p className="mt-2 text-xs leading-5 text-foreground/90">
        {formatConsolidationEvidence(item)}
      </p>

      <div className="mt-2 flex flex-wrap items-start justify-between gap-x-4 gap-y-1.5 text-xs">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-muted">
          <span>启动日 {item.anchor_date}</span>
          <span>首入 {item.first_signal_date}</span>
          {isFiniteNum(item.anchor_body_mid) && <span>阳线实体中点 {fmtPrice(item.anchor_body_mid)}</span>}
        </div>
        {item.abnormal_move && (
          <div className="text-xs">
            <AbnormalBadge move={item.abnormal_move} />
          </div>
        )}
      </div>

      {risks.length > 0 && (
        <p className="mt-1.5 text-xs leading-5 text-warning">
          风险与待核验：{risks.join('；')}
        </p>
      )}
    </li>
  )
}

export function ConsolidationWatchSection({
  watch,
  tradeDate,
  selectedSymbols,
  onOpenStock,
}: {
  watch: ConsolidationWatch
  tradeDate: string
  selectedSymbols: ReadonlySet<string>
  onOpenStock?: (item: ConsolidationWatchItem, list: ConsolidationWatchItem[]) => void
}) {
  const items = watch.items ?? []
  const isOverlap = (item: ConsolidationWatchItem) =>
    item.selected_pool != null || selectedSymbols.has(item.symbol)

  const standaloneItems = items.filter(item => !isOverlap(item))
  const overlapItems = items.filter(isOverlap)
  const breakoutItems = standaloneItems.filter(item => item.state === 'breakout')
  const watchItems = standaloneItems.filter(item => item.state === 'watch')

  const summary = watch.summary
  const totalCount = summary?.total_count ?? items.length
  const breakoutCount = summary?.breakout_count ?? items.filter(i => i.state === 'breakout').length
  const watchCount = summary?.watch_count ?? items.filter(i => i.state === 'watch').length
  const newCount = summary?.new_count ?? items.filter(i => i.is_new === true || i.first_signal_date === tradeDate).length
  const overlapCount = summary?.overlap_count ?? overlapItems.length

  return (
    <section
      aria-label="强势整理观察（P 池）"
      data-consolidation-watch
      className="space-y-3 rounded-lg border border-border bg-surface p-4 sm:p-5"
    >
      <header className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1.5">
        <div className="flex flex-wrap items-baseline gap-x-2.5 gap-y-1">
          <h3 className="text-base font-semibold text-foreground">强势整理观察（P 池）</h3>
          <span className="rounded border border-border bg-elevated px-2 py-0.5 text-[11px] text-secondary">
            仅观察形态，不生成交易预案
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-secondary tabular-nums">
          <span>共 {totalCount} 只</span>
          <span>突破 {breakoutCount}</span>
          <span>观察 {watchCount}</span>
          <span>新增 {newCount}</span>
          {overlapCount > 0 && (
            <span className="text-accent">
              {standaloneItems.length > 0
                ? `另 ${overlapCount} 只已入五池并在上表标注`
                : `共 ${overlapCount} 只均已入五池并在上表标注`}
            </span>
          )}
        </div>
      </header>

      {items.length === 0 ? (
        <p className="rounded-md border border-border/60 bg-elevated/30 px-4 py-4 text-sm text-secondary">
          当日无命中强势整理形态股票。
        </p>
      ) : standaloneItems.length === 0 ? (
        <p className="rounded-md border border-border/60 bg-elevated/30 px-4 py-4 text-sm text-secondary">
          当日命中的 {overlapCount} 只股票均已入选五池，已在上方观察名单中标注形态标签。
        </p>
      ) : (
        <div className="space-y-4">
          {breakoutItems.length > 0 && (
            <div aria-label="放量突破" className="space-y-2">
              <h4 className="text-xs font-semibold text-bull">放量突破 · {breakoutItems.length} 只</h4>
              <ul className="space-y-2">
                {breakoutItems.map(item => (
                  <ConsolidationWatchRow
                    key={item.symbol}
                    item={item}
                    tradeDate={tradeDate}
                    standaloneList={standaloneItems}
                    onOpenStock={onOpenStock}
                  />
                ))}
              </ul>
            </div>
          )}

          {watchItems.length > 0 && (
            <div aria-label="强势整理观察列表" className="space-y-2">
              <h4 className="text-xs font-semibold text-foreground">整理观察 · {watchItems.length} 只</h4>
              <ul className="space-y-2">
                {watchItems.map(item => (
                  <ConsolidationWatchRow
                    key={item.symbol}
                    item={item}
                    tradeDate={tradeDate}
                    standaloneList={standaloneItems}
                    onOpenStock={onOpenStock}
                  />
                ))}
              </ul>
            </div>
          )}
        </div>
      )}
    </section>
  )
}
