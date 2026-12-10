import { useMemo, useState } from 'react'
import { ChevronDown, RefreshCw, Settings2 } from 'lucide-react'
import type { LimitLadderResult, LimitLadderTier } from '@/lib/api'
import { DatePicker } from '@/components/DatePicker'
import { PageHeader } from '@/components/PageHeader'
import { SealedBadge } from '@/components/SealedBadge'
import type { DimensionKind } from '@/components/DimensionMembersDialog'
import { useTheme } from '@/lib/theme'
import {
  BOARD_TABS,
  DEFAULT_BF,
  getExtTags,
  statusTabs,
  tierLabel,
  tierTextCls,
  type BrokenFailedConfig,
  type Direction,
  type ExtFieldConfig,
  type FilterKey,
} from './helpers'

export interface LadderHeaderProps {
  direction: Direction
  onToggleDirection: (d: Direction) => void
  data: LimitLadderResult | undefined
  sealedDegrade: { degraded: boolean; hasDepth: boolean; isHistorical: boolean; sealedReady: boolean | undefined }
  sealMode: 'vol' | 'amount'
  onSelectSealMode: (m: 'vol' | 'amount') => void
  viewMode: 'boards' | 'sector'
  onToggleViewMode: (v: 'boards' | 'sector') => void
  filterKeys: Set<FilterKey>
  onToggleFilter: (k: FilterKey) => void
  showConcept: boolean
  onToggleConcept: () => void
  showIndustry: boolean
  onToggleIndustry: () => void
  onOpenExtConfig: () => void
  onRefetch: () => void
  isFetching: boolean
}

export function LadderHeader({
  direction, onToggleDirection, data, sealedDegrade, sealMode, onSelectSealMode,
  viewMode, onToggleViewMode, filterKeys, onToggleFilter,
  showConcept, onToggleConcept, showIndustry, onToggleIndustry,
  onOpenExtConfig, onRefetch, isFetching,
}: LadderHeaderProps) {
  return (
    <PageHeader
      title={direction === 'down' ? '连跌梯队' : '连板梯队'}
      titleExtra={
        <div className="flex items-center gap-2">
          <SealedBadge
            degraded={sealedDegrade.degraded}
            hasDepth={sealedDegrade.hasDepth}
            isHistorical={sealedDegrade.isHistorical}
            sealedReady={sealedDegrade.sealedReady}
            sealedCountsUp={data?.sealed_counts_up}
            sealedCountsDown={data?.sealed_counts_down}
            rawUp={data?.counts_raw?.up}
            rawDown={data?.counts_raw?.down}
          />
          <div className="flex items-center rounded-full bg-elevated/60 p-0.5">
            <button onClick={() => direction !== 'up' && onToggleDirection('up')} className={`flex items-center gap-1 px-2.5 h-7 rounded-full text-xs tabular-nums transition-all ${direction === 'up' ? 'bg-bull/15 text-bull font-semibold' : 'text-muted hover:text-bull/70'}`}>
              <span>涨停</span><span>{data?.counts?.up ?? 0}</span>
            </button>
            <button onClick={() => direction !== 'down' && onToggleDirection('down')} className={`flex items-center gap-1 px-2.5 h-7 rounded-full text-xs tabular-nums transition-all ${direction === 'down' ? 'bg-bear/15 text-bear font-semibold' : 'text-muted hover:text-bear/70'}`}>
              <span>跌停</span><span>{data?.counts?.down ?? 0}</span>
            </button>
          </div>
        </div>
      }
      right={
        <div className="flex items-center gap-1">
          {data?.sealed_ready && (
            <>
              <div className="flex items-center rounded-full bg-elevated/60 p-0.5">
                {(['vol', 'amount'] as const).map(m => (
                  <button key={m} onClick={() => onSelectSealMode(m)} className={`flex items-center px-2 py-1 rounded-full text-xs transition-all ${sealMode === m ? 'bg-accent/15 text-accent font-medium' : 'text-muted hover:text-secondary'}`}>
                    {m === 'vol' ? '封单量' : '封单额'}
                  </button>
                ))}
              </div>
              <div className="w-px h-4 bg-border mx-1" />
            </>
          )}
          <div className="flex items-center rounded-full bg-elevated/60 p-0.5">
            {([{ id: 'boards', label: '按连板' }, { id: 'sector', label: '按板块' }] as const).map(v => (
              <button key={v.id} type="button" onClick={() => onToggleViewMode(v.id)} className={`flex items-center px-2 py-1 rounded-full text-xs transition-all cursor-pointer ${viewMode === v.id ? 'bg-accent/15 text-accent font-medium' : 'text-muted hover:text-secondary'}`}>
                {v.label}
              </button>
            ))}
          </div>
          <div className="w-px h-4 bg-border mx-1" />
          {statusTabs(direction).map(tab => (
            <button key={tab.key} onClick={() => onToggleFilter(tab.key)} className={`px-2 py-1 text-xs transition-colors ${filterKeys.has(tab.key) ? 'bg-accent/15 text-accent font-medium' : 'text-secondary hover:text-foreground hover:bg-surface'}`}>
              {tab.label}
            </button>
          ))}
          <div className="w-px h-4 bg-border mx-1" />
          <button onClick={onToggleConcept} className={`px-2 py-1 text-xs transition-colors ${showConcept ? 'bg-yellow-500/15 text-yellow-400 font-medium' : 'text-secondary hover:text-foreground hover:bg-surface'}`}>概念</button>
          <button onClick={onToggleIndustry} className={`px-2 py-1 text-xs transition-colors ${showIndustry ? 'bg-blue-500/15 text-blue-400 font-medium' : 'text-secondary hover:text-foreground hover:bg-surface'}`}>行业</button>
          <div className="w-px h-4 bg-border mx-1" />
          {BOARD_TABS.map(tab => (
            <button key={tab.key} onClick={() => onToggleFilter(tab.key)} className={`px-2 py-1 text-xs transition-colors ${filterKeys.has(tab.key) ? 'bg-accent/15 text-accent font-medium' : 'text-secondary hover:text-foreground hover:bg-surface'}`}>
              {tab.label}
            </button>
          ))}
          <div className="w-px h-4 bg-border mx-1" />
          <button onClick={onOpenExtConfig} className="p-1.5 hover:bg-surface text-muted hover:text-accent" title="配置"><Settings2 className="h-3.5 w-3.5" /></button>
          <button onClick={onRefetch} disabled={isFetching} className="p-1.5 hover:bg-surface text-muted disabled:opacity-50"><RefreshCw className={`h-4 w-4 ${isFetching ? 'animate-spin' : ''}`} /></button>
        </div>
      }
    />
  )
}

export function OverviewBar({ tiers, dateValue, onDateChange, filterKeys, bf, direction }: {
  tiers: LimitLadderTier[]
  dateValue: string
  onDateChange: (v: string) => void
  filterKeys: Set<FilterKey>
  bf?: BrokenFailedConfig
  direction: Direction
}) {
  const cfg = { ...DEFAULT_BF, ...bf }
  const mainStatus = direction === 'down' ? 'limit_down' : 'limit_up'
  const brokenStatus = direction === 'down' ? 'recovery' : 'broken'
  const limitUpCounts = tiers.map(t => t.stocks.filter(s => s.status === mainStatus || !s.status).length)
  const maxCount = Math.max(...limitUpCounts, 1)
  const showBroken = (filterKeys.has('broken') || filterKeys.has('recovery')) && cfg.brokenShow
  const showFailed = filterKeys.has('failed') && cfg.failedShow
  const totalBroken = cfg.brokenCount ? tiers.reduce((s, t) => s + t.stocks.filter(st => st.status === brokenStatus).length, 0) : 0
  const totalFailed = cfg.failedCount ? tiers.reduce((s, t) => s + t.stocks.filter(st => st.status === 'failed').length, 0) : 0

  return (
    <div className="flex items-center gap-4 px-5 py-2">
      <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-secondary">
        {tiers.map((t, idx) => {
          const luCount = limitUpCounts[idx]
          return (
            <div key={t.boards} className="flex items-center gap-1">
              <span className={`font-medium ${tierTextCls(t.boards)}`}>{tierLabel(t.boards, direction)}</span>
              <div className="h-2 rounded-sm bg-accent/40" style={{ width: `${Math.max(8, (luCount / maxCount) * 48)}px` }} />
              <span className="text-muted">{luCount}</span>
            </div>
          )
        })}
        {showBroken && totalBroken > 0 && <span className="text-purple-400 font-medium">{direction === 'down' ? '翘板' : '炸板'} {totalBroken}</span>}
        {showFailed && totalFailed > 0 && <span className="text-yellow-500 font-medium">{direction === 'down' ? '止跌' : '断板'} {totalFailed}</span>}
      </div>
      <div className="ml-auto">
        <DatePicker value={dateValue} onChange={onDateChange} />
      </div>
    </div>
  )
}

export function TagStats({ title, tiers, extFields, fieldKey, color, selectedTag, onSelect, onDimensionClick, direction }: {
  title: string
  tiers: LimitLadderTier[]
  extFields: ExtFieldConfig
  fieldKey: 'concept' | 'industry'
  color: { text: [number, number, number]; textLight: [number, number, number]; bg: [number, number, number] }
  selectedTag: { fieldKey: 'concept' | 'industry'; tag: string } | null
  onSelect: (sel: { fieldKey: 'concept' | 'industry'; tag: string } | null) => void
  onDimensionClick: (kind: DimensionKind, value: string, sourceField?: string) => void
  direction: Direction
}) {
  const [expanded, setExpanded] = useState(false)
  const isDark = useTheme() === 'dark'
  const mainStatus = direction === 'down' ? 'limit_down' : 'limit_up'

  const stats = useMemo(() => {
    const item = extFields[fieldKey]
    if (!item?.field) return [] as [string, number][]
    const counts = new Map<string, number>()
    for (const t of tiers) {
      for (const s of t.stocks) {
        if (s.status && s.status !== mainStatus) continue
        for (const tag of getExtTags(s, item)) counts.set(tag, (counts.get(tag) || 0) + 1)
      }
    }
    return [...counts.entries()].sort((a, b) => b[1] - a[1])
  }, [tiers, extFields, fieldKey, mainStatus])

  if (stats.length === 0) return null
  const maxCount = stats[0]?.[1] ?? 1
  const [r, g, b] = isDark ? color.text : color.textLight
  const [br, bg, bb] = color.bg
  const needsExpand = stats.length > 10

  return (
    <div className="px-4">
      <button onClick={() => needsExpand && setExpanded(v => !v)} className={`flex items-center gap-1.5 mb-1.5 w-full group ${needsExpand ? 'cursor-pointer' : 'cursor-default'}`}>
        <span className="text-[10px] tracking-wider text-muted">{title}</span>
        <span className="text-[10px] text-muted/50">{stats.length}</span>
        {needsExpand && (
          <span className="text-[10px] text-muted/60 group-hover:text-muted ml-auto flex items-center gap-0.5 transition-colors">
            {expanded ? '收起' : '展开'}
            <ChevronDown className={`h-3 w-3 transition-transform ${expanded ? 'rotate-180' : ''}`} />
          </span>
        )}
      </button>
      <div className="relative">
        <div className={`flex flex-wrap gap-1.5 pt-0.5 pl-1 transition-all duration-300 ${expanded ? 'pb-2.5' : 'pb-0.5 max-h-[3.5rem] overflow-hidden'}`}>
          {stats.map(([name, count]) => {
            const intensity = Math.max(0.15, count / maxCount)
            const isSelected = selectedTag?.fieldKey === fieldKey && selectedTag?.tag === name
            return (
              <button
                key={name}
                onClick={() => { onSelect(isSelected ? null : { fieldKey, tag: name }); onDimensionClick(fieldKey, name, extFields[fieldKey]?.field) }}
                className="text-[11px] px-2 py-1 rounded-sm whitespace-nowrap cursor-pointer hover:brightness-110 transition-all"
                style={{
                  color: isSelected ? (isDark ? '#fff' : `rgb(${r},${g},${b})`) : `rgba(${r},${g},${b},${isDark ? 0.6 + intensity * 0.4 : 0.75 + intensity * 0.25})`,
                  backgroundColor: isSelected ? `rgba(${br},${bg},${bb},${isDark ? 0.7 : 0.28})` : `rgba(${br},${bg},${bb},${intensity * (isDark ? 0.2 : 0.14)})`,
                  outline: isSelected ? `1px solid rgba(${r},${g},${b},0.8)` : 'none',
                  outlineOffset: 1,
                }}
              >
                {name}<span className="ml-1" style={{ opacity: isSelected ? 0.8 : 0.6 }}>{count}</span>
              </button>
            )
          })}
        </div>
        {needsExpand && !expanded && (
          <div className="absolute bottom-0 left-0 right-0 h-4 pointer-events-none" style={{ background: 'linear-gradient(to bottom, transparent 0%, hsl(var(--surface)) 100%)' }} />
        )}
      </div>
    </div>
  )
}
