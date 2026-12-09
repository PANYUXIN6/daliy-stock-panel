import { useMemo, useState } from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import { ChevronDown, Flame } from 'lucide-react'
import type { LimitLadderTier, MonitorRule } from '@/lib/api'
import type { DimensionKind } from '@/components/DimensionMembersDialog'
import { useTheme } from '@/lib/theme'
import {
  DEFAULT_BF,
  getExtTags,
  tierBorder,
  tierLabel,
  tierTextCls,
  type BrokenFailedConfig,
  type Direction,
  type ExtFieldConfig,
  type FilterKey,
} from './helpers'
import { StockCard } from './StockCard'

export interface TierGroupProps {
  tier: LimitLadderTier
  defaultOpen: boolean
  extFields: ExtFieldConfig
  filterKeys: Set<FilterKey>
  bf?: BrokenFailedConfig
  onStockClick: (symbol: string, name?: string) => void
  selectedTag: { fieldKey: 'concept' | 'industry'; tag: string } | null
  onSelectTag: (sel: { fieldKey: 'concept' | 'industry'; tag: string } | null) => void
  onDimensionClick: (kind: DimensionKind, value: string, sourceField?: string) => void
  direction: Direction
  sealMode: 'vol' | 'amount'
  monitoredSymbols: Set<string>
  ladderRules: Map<string, MonitorRule>
  onMonitorChange: () => void
  hasDepth: boolean
  activeSymbol?: string | null
  statsMode: 'primary' | 'raw'
  onSelectPrimarySector: (sector: string) => void
}

function TierGroupTagRow({
  fieldKey,
  label,
  labelCls,
  stats,
  isDarkTheme,
  selectedTag,
  sourceField,
  onSelectTag,
  onDimensionClick,
}: {
  fieldKey: 'concept' | 'industry'
  label: string
  labelCls: string
  stats: [string, number][]
  isDarkTheme: boolean
  selectedTag: { fieldKey: 'concept' | 'industry'; tag: string } | null
  sourceField?: string
  onSelectTag: (sel: { fieldKey: 'concept' | 'industry'; tag: string } | null) => void
  onDimensionClick: (kind: DimensionKind, value: string, sourceField?: string) => void
}) {
  if (stats.length === 0) return null
  const isConcept = fieldKey === 'concept'
  return (
    <div className="flex flex-wrap gap-1 items-center">
      <span className={`text-[9px] tracking-wider mr-0.5 ${labelCls}`}>{label}</span>
      {stats.slice(0, 20).map(([name, count]) => {
        const isSelected = selectedTag?.fieldKey === fieldKey && selectedTag?.tag === name
        const color = isConcept
          ? (isSelected ? (isDarkTheme ? '#fff' : 'rgb(161,98,7)') : (isDarkTheme ? 'rgba(250,204,21,0.8)' : 'rgba(161,98,7,0.9)'))
          : (isSelected ? (isDarkTheme ? '#fff' : 'rgb(29,78,216)') : (isDarkTheme ? 'rgba(96,165,250,0.8)' : 'rgba(29,78,216,0.9)'))
        const backgroundColor = isConcept
          ? (isSelected ? `rgba(234,179,8,${isDarkTheme ? 0.7 : 0.28})` : `rgba(234,179,8,${isDarkTheme ? 0.12 : 0.1})`)
          : (isSelected ? `rgba(59,130,246,${isDarkTheme ? 0.7 : 0.22})` : `rgba(59,130,246,${isDarkTheme ? 0.12 : 0.08})`)
        const outlineRgb = isConcept ? (isDarkTheme ? '250,204,21' : '161,98,7') : (isDarkTheme ? '96,165,250' : '29,78,216')
        return (
          <button
            key={name}
            onClick={() => { onSelectTag(isSelected ? null : { fieldKey, tag: name }); onDimensionClick(fieldKey, name, sourceField) }}
            className="text-[10px] px-1.5 py-0.5 rounded-sm whitespace-nowrap cursor-pointer hover:brightness-110 transition-all"
            style={{ color, backgroundColor, outline: isSelected ? `1px solid rgba(${outlineRgb},0.8)` : 'none', outlineOffset: 1 }}
          >
            {name}<span className="ml-0.5" style={{ opacity: isSelected ? 0.8 : 0.6 }}>{count}</span>
          </button>
        )
      })}
    </div>
  )
}

export function TierGroup({
  tier, defaultOpen, extFields, filterKeys, bf, onStockClick,
  selectedTag, onSelectTag, onDimensionClick, direction, sealMode,
  monitoredSymbols, ladderRules, onMonitorChange, hasDepth, activeSymbol,
  statsMode, onSelectPrimarySector,
}: TierGroupProps) {
  const isDarkTheme = useTheme() === 'dark'
  const [open, setOpen] = useState(defaultOpen)
  const cfg = { ...DEFAULT_BF, ...bf }
  const mainStatus = direction === 'down' ? 'limit_down' : 'limit_up'
  const brokenStatus = direction === 'down' ? 'recovery' : 'broken'
  const brokenBadge = direction === 'down' ? '撬' : '炸'
  const failedBadge = direction === 'down' ? '止' : '断'
  const showBroken = (filterKeys.has('broken') || filterKeys.has('recovery')) && cfg.brokenShow
  const showFailed = filterKeys.has('failed') && cfg.failedShow

  const luCount = tier.stocks.filter(s => s.status === mainStatus || !s.status).length
  const brCount = cfg.brokenCount ? tier.stocks.filter(s => s.status === brokenStatus).length : 0
  const faCount = cfg.failedCount ? tier.stocks.filter(s => s.status === 'failed').length : 0

  const groupConceptStats = useMemo(() => {
    if (!extFields.showConceptGroupStats || !extFields.concept?.field) return [] as [string, number][]
    const counts = new Map<string, number>()
    for (const s of tier.stocks) {
      if (s.status && s.status !== mainStatus) continue
      for (const tag of getExtTags(s, extFields.concept)) counts.set(tag, (counts.get(tag) || 0) + 1)
    }
    return [...counts.entries()].sort((a, b) => b[1] - a[1])
  }, [tier.stocks, extFields, mainStatus])

  const groupIndustryStats = useMemo(() => {
    if (!extFields.showIndustryGroupStats || !extFields.industry?.field) return [] as [string, number][]
    const counts = new Map<string, number>()
    for (const s of tier.stocks) {
      if (s.status && s.status !== mainStatus) continue
      for (const tag of getExtTags(s, extFields.industry)) counts.set(tag, (counts.get(tag) || 0) + 1)
    }
    return [...counts.entries()].sort((a, b) => b[1] - a[1])
  }, [tier.stocks, extFields, mainStatus])

  const hasGroupStats = groupConceptStats.length > 0 || groupIndustryStats.length > 0

  return (
    <motion.div initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} className={`border-l-2 ${tierBorder(tier.boards)} rounded-r-lg bg-surface/50`}>
      <button onClick={() => setOpen(v => !v)} className="w-full flex items-center gap-2 px-3 py-2 hover:bg-surface/80 transition-colors">
        <Flame className={`h-3.5 w-3.5 ${tier.boards >= 5 ? 'text-orange-500' : tier.boards >= 3 ? 'text-yellow-500' : 'text-muted'}`} />
        <span className={`text-sm font-bold tabular-nums ${tierTextCls(tier.boards)}`}>{tierLabel(tier.boards, direction)}<span className="text-muted/40 mx-1">·</span>{luCount}</span>
        {(showBroken && brCount > 0) || (showFailed && faCount > 0) ? (
          <span className="text-[11px] text-muted/60">
            {showBroken && brCount > 0 && <span className="text-purple-400">{brCount}{brokenBadge}</span>}
            {showBroken && brCount > 0 && showFailed && faCount > 0 && <span className="text-muted/40"> · </span>}
            {showFailed && faCount > 0 && <span className="text-muted/80">{faCount}{failedBadge}</span>}
          </span>
        ) : null}
        <ChevronDown className={`h-3.5 w-3.5 ml-auto text-muted transition-transform ${open ? 'rotate-180' : ''}`} />
      </button>

      <AnimatePresence>
        {open && (
          <motion.div initial={{ height: 0, opacity: 0 }} animate={{ height: 'auto', opacity: 1 }} exit={{ height: 0, opacity: 0 }} transition={{ duration: 0.15 }} className="overflow-hidden">
            {hasGroupStats && (
              <div className="px-3 pt-1 pb-2 space-y-1">
                <TierGroupTagRow fieldKey="concept" label="概念" labelCls="text-yellow-700/80 dark:text-yellow-400/70" stats={groupConceptStats} isDarkTheme={isDarkTheme} selectedTag={selectedTag} sourceField={extFields.concept?.field} onSelectTag={onSelectTag} onDimensionClick={onDimensionClick} />
                <TierGroupTagRow fieldKey="industry" label="行业" labelCls="text-blue-700/80 dark:text-blue-400/70" stats={groupIndustryStats} isDarkTheme={isDarkTheme} selectedTag={selectedTag} sourceField={extFields.industry?.field} onSelectTag={onSelectTag} onDimensionClick={onDimensionClick} />
              </div>
            )}
            <div className="grid grid-cols-[repeat(auto-fill,minmax(140px,1fr))] gap-3 px-3 pb-3">
              {tier.stocks.map(s => (
                <StockCard key={`${s.symbol}-${s.status}`} stock={s} extFields={extFields} direction={direction} sealMode={sealMode} monitored={monitoredSymbols.has(s.symbol)} monitorRule={ladderRules.get(s.symbol)} onMonitorChange={onMonitorChange} hasDepth={hasDepth} onClick={onStockClick} onDimensionClick={onDimensionClick} active={activeSymbol === s.symbol} statsMode={statsMode} onSelectPrimarySector={onSelectPrimarySector} />
              ))}
            </div>
          </motion.div>
        )}
      </AnimatePresence>
    </motion.div>
  )
}
