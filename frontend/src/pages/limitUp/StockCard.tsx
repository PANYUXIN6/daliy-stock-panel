import React, { useState } from 'react'
import { Bell, BellOff } from 'lucide-react'
import { useCurrentUser } from '@/lib/auth'
import type { LimitLadderStock, MonitorRule } from '@/lib/api'
import type { DimensionKind } from '@/components/DimensionMembersDialog'
import { fmtPct, priceColorClass } from '@/lib/format'
import { buildAbnormalTooltip, fmtSignedPct, formatAbnormalRule } from '@/components/limit-ladder/abnormalFormat'
import {
  boardTag,
  fmtAbnormalBadge,
  fmtSealAmount,
  fmtSealVol,
  getExtTags,
  STATUS_STYLE,
  type Direction,
  type ExtFieldConfig,
} from './helpers'
import { MonitorMenu } from './MonitorMenu'

export interface StockCardProps {
  stock: LimitLadderStock
  extFields: ExtFieldConfig
  direction: Direction
  sealMode: 'vol' | 'amount'
  monitored: boolean
  monitorRule?: MonitorRule
  onMonitorChange: () => void
  hasDepth: boolean
  onClick: (symbol: string, name?: string) => void
  onDimensionClick: (kind: DimensionKind, value: string, sourceField?: string) => void
  active?: boolean
  statsMode?: 'primary' | 'raw'
  showBoardsBadge?: boolean
  onSelectPrimarySector?: (sector: string) => void
}

function AbnormalRow({ stock }: { stock: LimitLadderStock }) {
  const abnormalBadges = stock.abnormal_badges ?? []
  const shouldShow = abnormalBadges.length > 0 || (
    stock.abnormal_windows && (
      (stock.abnormal_windows['10d']?.value ?? 0) >= 0.5 ||
      (stock.abnormal_windows['30d']?.value ?? 0) >= 1.0 ||
      stock.headroom?.limit_triggers_severe
    )
  )
  if (!shouldShow) return null

  const w10 = stock.abnormal_windows?.['10d']
  const w30 = stock.abnormal_windows?.['30d']
  const tooltip = buildAbnormalTooltip({ boardOrSymbol: stock.symbol, headroom: stock.headroom, windows: stock.abnormal_windows })
  const hasWarningBadge = abnormalBadges.some(b => b.code === 'next_day_warning')
  const fallbackSafeCap = !hasWarningBadge && stock.headroom?.limit_triggers_severe && stock.headroom?.severe_cap_pct != null
    ? stock.headroom
    : null

  return (
    <div className="flex flex-col gap-0.5 w-full" title={tooltip}>
      {(abnormalBadges.length > 0 || fallbackSafeCap) && (
        <div className="flex flex-wrap gap-1 w-full">
          {abnormalBadges.slice(0, 2).map(b => {
            const view = fmtAbnormalBadge(b, stock.symbol, stock.headroom?.same_dir_threshold)
            return (
              <span key={b.code} className={`rounded-sm border px-1 py-px text-[9px] font-medium leading-none ${view.cls}`}>
                {view.text}
              </span>
            )
          })}
          {fallbackSafeCap && (
            <span className="rounded-sm border border-amber-500/30 bg-amber-500/15 px-1 py-px text-[9px] font-medium leading-none text-amber-700 dark:text-amber-300">
              安全 {fmtSignedPct(fallbackSafeCap.severe_cap_pct, 1)} · {formatAbnormalRule(fallbackSafeCap.binding_window ?? '10d', stock.symbol, fallbackSafeCap.same_dir_threshold)}
            </span>
          )}
        </div>
      )}
      {(w10?.value != null || w30?.value != null) && (
        <div className="flex items-center gap-2 font-mono text-[9px] tabular-nums text-muted">
          <span>10日 {fmtSignedPct(w10?.value, 1)}</span>
          <span>30日 {fmtSignedPct(w30?.value, 1)}</span>
        </div>
      )}
    </div>
  )
}

const TAG_CLS = 'text-[9px] leading-none px-1 py-px rounded-sm'
const CONCEPT_CLS = 'text-[10px] leading-none px-1.5 py-0.5 rounded-sm text-orange-800 bg-orange-100/80 dark:text-orange-200/60 dark:bg-orange-400/[0.05]'
const INDUSTRY_CLS = 'text-[10px] leading-none px-1.5 py-0.5 rounded-sm text-sky-800 bg-sky-100/80 dark:text-sky-300/90 dark:bg-sky-400/10'
const TEXT_CLS = `${TAG_CLS} text-secondary bg-elevated/60 dark:text-secondary/60`

function StockCardTags({ stock, extFields, statsMode, onDimensionClick, onSelectPrimarySector }: {
  stock: LimitLadderStock
  extFields: ExtFieldConfig
  statsMode: 'primary' | 'raw'
  onDimensionClick: (kind: DimensionKind, value: string, sourceField?: string) => void
  onSelectPrimarySector?: (sector: string) => void
}) {
  const conceptTags = getExtTags(stock, extFields.concept)
  const industryTags = getExtTags(stock, extFields.industry)
  const isTextConcept = extFields.concept?.display?.displayMode === 'text'
  const isTextIndustry = extFields.industry?.display?.displayMode === 'text'
  const conceptLayout = extFields.concept?.display?.tagLayout ?? 'horizontal'
  const industryLayout = extFields.industry?.display?.tagLayout ?? 'horizontal'
  const hasAttribution = stock.primary_sector !== undefined || stock.is_independent !== undefined
  const usePrimaryTags = statsMode === 'primary' && hasAttribution
  if (!usePrimaryTags && conceptTags.length === 0 && industryTags.length === 0) return null

  return (
    <div className="flex flex-col gap-0.5 w-full">
      {usePrimaryTags ? (
        <div className="flex flex-wrap gap-1 items-center" title={conceptTags.length > 0 ? `全量概念: ${conceptTags.join('、')}` : undefined}>
          {stock.primary_sector ? (
            <>
              <button type="button" onClick={event => { event.stopPropagation(); onSelectPrimarySector?.(stock.primary_sector!); if (extFields.concept?.field) onDimensionClick('concept', stock.primary_sector!, extFields.concept.field) }} className="text-[10px] leading-none px-1.5 py-0.5 rounded-sm font-medium text-orange-900 bg-orange-200/90 dark:text-orange-200 dark:bg-orange-400/20 hover:brightness-95">
                {stock.primary_sector}
              </button>
              {stock.secondary_sectors?.[0] && (
                <button type="button" onClick={event => { event.stopPropagation(); onSelectPrimarySector?.(stock.secondary_sectors![0]); if (extFields.concept?.field) onDimensionClick('concept', stock.secondary_sectors![0], extFields.concept.field) }} className={CONCEPT_CLS + ' hover:brightness-95'}>
                  +{stock.secondary_sectors[0]}
                </button>
              )}
            </>
          ) : (
            <span className={INDUSTRY_CLS}>{stock.industry_l2 ? `${stock.industry_l2} · 独立` : '独立'}</span>
          )}
        </div>
      ) : (
        <>
          {conceptTags.length > 0 && (
            <div className={`flex gap-0.5 ${conceptLayout === 'vertical' ? 'flex-col items-start' : 'flex-wrap'}`}>
              {conceptTags.map((t, i) => (
                <button key={i} type="button" onClick={event => { event.stopPropagation(); onDimensionClick('concept', t, extFields.concept?.field) }} className={`${isTextConcept ? TEXT_CLS : CONCEPT_CLS} hover:brightness-95`}>{t}</button>
              ))}
            </div>
          )}
          {industryTags.length > 0 && (
            <div className={`flex gap-0.5 ${industryLayout === 'vertical' ? 'flex-col items-start' : 'flex-wrap'}`}>
              {industryTags.map((t, i) => (
                <button key={i} type="button" onClick={event => { event.stopPropagation(); onDimensionClick('industry', t, extFields.industry?.field) }} className={`${isTextIndustry ? TEXT_CLS : INDUSTRY_CLS} hover:brightness-95`}>{t}</button>
              ))}
            </div>
          )}
        </>
      )}
    </div>
  )
}

export const StockCard = React.memo(function StockCard({
  stock, extFields, direction, sealMode, monitored, monitorRule, onMonitorChange,
  hasDepth, onClick, onDimensionClick, active, statsMode = 'primary',
  showBoardsBadge = false, onSelectPrimarySector,
}: StockCardProps) {
  const [showMonitorMenu, setShowMonitorMenu] = useState(false)
  const isAdmin = useCurrentUser()?.role === 'admin'
  const [menuAnchor, setMenuAnchor] = useState<DOMRect | null>(null)
  const code = stock.symbol.replace(/\.BJ$/, '').replace(/\.SZ$/, '').replace(/\.SH$/, '')
  const tag = boardTag(stock.symbol)
  const status = stock.status || (direction === 'down' ? 'limit_down' : 'limit_up')
  const style = STATUS_STYLE[status] || STATUS_STYLE[direction === 'down' ? 'limit_down' : 'limit_up']
  const isLimitHit = status === 'limit_up' || status === 'limit_down'
  const consecNum = direction === 'down' ? stock.consecutive_limit_downs : stock.consecutive_limit_ups
  const badgeText = typeof style.badgeText === 'function' ? style.badgeText(direction) : style.badgeText

  return (
    <div className="relative group w-full">
      {isAdmin && (
        <button
          onClick={e => { e.stopPropagation(); setMenuAnchor(e.currentTarget.getBoundingClientRect()); setShowMonitorMenu(v => !v) }}
          title={monitored ? '封单监控已开启' : '开启封单监控'}
          className={`absolute top-1 right-1 z-20 p-0.5 rounded transition-opacity cursor-pointer ${monitored ? 'opacity-100 text-amber-400' : 'opacity-0 group-hover:opacity-70 text-muted hover:!opacity-100'}`}
        >
          {monitored ? <Bell className="h-3 w-3" /> : <BellOff className="h-3 w-3" />}
        </button>
      )}
      {showMonitorMenu && menuAnchor && (
        <MonitorMenu stock={stock} direction={direction} sealMode={sealMode} monitorRule={monitorRule} anchorRect={menuAnchor} hasDepth={hasDepth} onClose={() => setShowMonitorMenu(false)} onChanged={onMonitorChange} />
      )}
      <div
        role="button"
        tabIndex={0}
        onClick={() => onClick(stock.symbol, stock.name ?? undefined)}
        onKeyDown={event => { if (event.key !== 'Enter' && event.key !== ' ') return; event.preventDefault(); onClick(stock.symbol, stock.name ?? undefined) }}
        className={`w-full flex flex-col items-start gap-1 px-2.5 py-2 rounded-md transition-all duration-200 cursor-pointer hover:opacity-100 ${style.bg} ${style.bar} ${monitored ? 'ring-1 ring-amber-400/50 ring-inset' : ''} ${active ? 'ring-1 ring-accent/60 ring-inset' : ''}`}
        style={style.cardStyle ? { ...style.cardStyle } : undefined}
        onMouseEnter={e => { if (style.cardStyle && style.hoverShadow) e.currentTarget.style.boxShadow = style.hoverShadow }}
        onMouseLeave={e => { if (style.cardStyle) e.currentTarget.style.boxShadow = style.cardStyle.boxShadow ?? '' }}
      >
        <div className="flex items-center gap-1.5 w-full min-w-0 pr-4">
          <span className={`${style.nameCls} font-medium truncate`}>{stock.name}</span>
          {stock.is_one_word && (
            <span className={`shrink-0 rounded-sm border px-1 py-px text-[9px] font-medium leading-none ${direction === 'down' ? 'border-bear/25 bg-bear/10 text-bear' : 'border-bull/25 bg-bull/10 text-bull'}`}>一字</span>
          )}
          {showBoardsBadge && (stock.boards ?? consecNum ?? 0) > 0 && (
            <span className="shrink-0 rounded bg-bull/15 px-1 py-px text-[9px] font-semibold text-bull tabular-nums leading-none">
              {(stock.boards ?? consecNum) === 1 ? '首' : `${stock.boards ?? consecNum}板`}
            </span>
          )}
          {tag && <span className={`shrink-0 text-[9px] px-1 py-px rounded-full border leading-none ${tag.cls}`}>{tag.label}</span>}
        </div>
        <div className="flex items-center gap-1.5 w-full">
          <span className={`${style.codeCls} font-mono text-[10px] tracking-tight`}>{code}</span>
          <span className="ml-auto flex items-center gap-1">
            {!isLimitHit ? (
              <span className={`text-[10px] font-semibold tabular-nums ${priceColorClass(stock.change_pct)}`}>{fmtPct(stock.change_pct)}</span>
            ) : stock.sealed_status === 'real' && stock.sealed_vol != null ? (
              <span className="text-[10px] font-semibold tabular-nums text-accent/80">
                {sealMode === 'amount' && stock.close ? fmtSealAmount(stock.sealed_vol * 100 * stock.close) : fmtSealVol(stock.sealed_vol)}
              </span>
            ) : stock.sealed_status === 'pending' ? (
              <span className="text-[9px] text-yellow-500/60 leading-none">待确认</span>
            ) : (
              <span className="text-[10px] font-semibold tabular-nums text-accent/80">{consecNum}</span>
            )}
            {badgeText && <span className={`text-[9px] font-medium ${style.badge}`}>{badgeText}</span>}
          </span>
        </div>
        <AbnormalRow stock={stock} />
        <StockCardTags stock={stock} extFields={extFields} statsMode={statsMode} onDimensionClick={onDimensionClick} onSelectPrimarySector={onSelectPrimarySector} />
      </div>
    </div>
  )
})
