import { useSearchParams } from 'react-router-dom'
import { useCurrentUser } from '@/lib/auth'
import { useState, useCallback, useMemo, useRef } from 'react'
import { useQuery } from '@tanstack/react-query'
import { AnimatePresence } from 'framer-motion'
import { RefreshCw, Flame } from 'lucide-react'
import { api } from '@/lib/api'
import { StockPreviewDialog } from '@/components/StockPreviewDialog'
import { toNavItems, type NavItem } from '@/lib/listNav'
import { DimensionMembersDialog, type DimensionKind, type DimensionMembersTarget } from '@/components/DimensionMembersDialog'
import { QK } from '@/lib/queryKeys'
import { storage } from '@/lib/storage'
import { EmptyState } from '@/components/EmptyState'
import { ErrorState } from '@/components/ErrorState'
import { StrengthLadder } from '@/components/StrengthLadder'
import { RegulatoryCockpitBar } from '@/components/limit-ladder/RegulatoryCockpitBar'
import { HighBoardEmotionTab } from '@/components/limit-ladder/HighBoardEmotionTab'
import { PrimarySectorStats, buildSectorGroups } from '@/components/limit-ladder/SectorGrouping'
import {
  BOARD_TABS,
  buildExtColumnsParam,
  filterTiers,
  loadExtFields,
  loadFilterKeys,
  resolveExtFields,
  sortLadderStocks,
  statusTabs,
  useSealedDegrade,
  type Direction,
  type ExtFieldConfig,
  type FilterKey,
} from './limitUp/helpers'
import { StockCard } from './limitUp/StockCard'
import { LadderHeader, OverviewBar, TagStats } from './limitUp/OverviewAndStats'
import { TierGroup } from './limitUp/TierGroup'
import { ExtConfigDialog } from './limitUp/ExtConfigDialog'

export function LimitUpLadder() {
  const [mode, setMode] = useState<'limit' | 'emotion' | 'strength'>('limit')
  const [params, setParams] = useSearchParams()
  const [cockpitPreview, setCockpitPreview] = useState<{ symbol: string; name?: string } | null>(null)
  const asOf = params.get('date') ?? ''
  const setAsOf = (value: string) => setParams(prev => {
    const next = new URLSearchParams(prev)
    if (value) next.set('date', value)
    else next.delete('date')
    return next
  }, { replace: true })

  return (
    <div className="flex h-full min-h-0 flex-col">
      <nav aria-label="梯队类型" className="flex shrink-0 gap-1 border-b border-border px-4 py-2">
        {([
          { id: 'limit', label: '连板 / 连跌' },
          { id: 'emotion', label: '高标情绪' },
          { id: 'strength', label: '趋势强度' },
        ] as const).map(tab => (
          <button
            type="button"
            key={tab.id}
            aria-pressed={mode === tab.id}
            onClick={() => setMode(tab.id)}
            className={`rounded px-3 py-1.5 text-xs cursor-pointer ${mode === tab.id ? 'bg-accent/15 text-accent font-medium' : 'text-secondary hover:bg-surface'}`}
          >
            {tab.label}
          </button>
        ))}
      </nav>
      {mode !== 'strength' && (
        <RegulatoryCockpitBar
          asOf={asOf || undefined}
          onStockClick={(symbol, name) => setCockpitPreview({ symbol, name })}
          onDateJump={setAsOf}
        />
      )}
      <div className="min-h-0 flex-1">
        {mode === 'strength' ? (
          <StrengthLadder asOf={asOf} onDateChange={setAsOf} />
        ) : mode === 'emotion' ? (
          <HighBoardEmotionTab asOf={asOf} onDateChange={setAsOf} />
        ) : (
          <LimitBoardLadder asOf={asOf} setAsOf={setAsOf} />
        )}
      </div>
      <StockPreviewDialog
        symbol={cockpitPreview?.symbol ?? null}
        name={cockpitPreview?.name ?? ''}
        onClose={() => setCockpitPreview(null)}
      />
    </div>
  )
}

function useLimitBoardState(asOf: string) {
  const isAdmin = useCurrentUser()?.role === 'admin'
  const [params] = useSearchParams()
  const linkedDirection = params.get('direction') === 'up' ? 'up' : null
  const [direction, setDirection] = useState<Direction>(() => linkedDirection ?? storage.limitLadderDirection.get('up'))
  const [sealMode, setSealMode] = useState<'vol' | 'amount'>(() => storage.limitLadderSealMode.get('vol'))
  const [viewMode, setViewMode] = useState<'boards' | 'sector'>(() => storage.limitLadderViewMode.get('boards'))
  const [statsMode, setStatsMode] = useState<'primary' | 'raw'>(() => storage.limitLadderStatsMode.get('primary'))
  const [filterKeys, setFilterKeys] = useState<Set<FilterKey>>(() =>
    linkedDirection ? new Set(['limit_up', 'main', 'chinext']) : loadFilterKeys())
  const [extFields, setExtFields] = useState<ExtFieldConfig>(loadExtFields)
  const [showExtConfig, setShowExtConfig] = useState(false)
  const [showConcept, setShowConcept] = useState(() => storage.limitLadderShowExt.get({ concept: true, industry: true }).concept)
  const [showIndustry, setShowIndustry] = useState(() => storage.limitLadderShowExt.get({ concept: true, industry: true }).industry)
  const [selectedPrimarySector, setSelectedPrimarySector] = useState<string | null>(null)
  const [selectedTag, setSelectedTag] = useState<{ fieldKey: 'concept' | 'industry'; tag: string } | null>(null)

  const { data: monitorRulesData, refetch: refetchMonitorRules } = useQuery({
    queryKey: QK.monitorRules,
    queryFn: () => api.monitorRulesList(),
    enabled: isAdmin,
    staleTime: 30 * 1000,
  })
  const ladderRules = useMemo(() => {
    const all = monitorRulesData?.rules ?? []
    const m = new Map<string, typeof all[number]>()
    for (const r of all) if (r.type === 'ladder' && r.enabled && r.symbols[0]) m.set(r.symbols[0], r)
    return m
  }, [monitorRulesData])
  const monitoredSymbols = useMemo(() => new Set(ladderRules.keys()), [ladderRules])

  const extColumnsParam = useMemo(() => buildExtColumnsParam(extFields), [extFields])
  const query = useQuery({
    queryKey: [...QK.limitLadder(asOf || undefined), extColumnsParam, direction],
    queryFn: () => api.limitLadder(asOf || undefined, extColumnsParam, direction),
    staleTime: 5 * 60_000,
    placeholderData: (prev: any, prevQuery: any) => {
      const prevKey = prevQuery?.queryKey as readonly unknown[] | undefined
      return prevKey?.[1] === (asOf || undefined) && prevKey?.[3] === direction ? prev : undefined
    },
  })

  const rawTiers = query.data?.tiers ?? []
  const tiers = useMemo(() => filterTiers(rawTiers, filterKeys, extFields.bf), [rawTiers, filterKeys, extFields.bf])
  const resolvedExtFields = useMemo(() => resolveExtFields(extFields, showConcept, showIndustry), [extFields, showConcept, showIndustry])
  const sortedTiers = useMemo(
    () => tiers
      .map(t => ({ ...t, stocks: sortLadderStocks(t.stocks, { monitoredSymbols, sealMode, selectedTag, selectedPrimarySector, extFields: resolvedExtFields }) }))
      .filter(t => t.stocks.length > 0),
    [tiers, monitoredSymbols, sealMode, selectedTag, selectedPrimarySector, resolvedExtFields],
  )
  const sectorGroups = useMemo(() => viewMode === 'sector' ? buildSectorGroups(sortedTiers, direction) : [], [viewMode, sortedTiers, direction])
  const ladderNavItems = useMemo(
    () => toNavItems(viewMode === 'sector' ? sectorGroups.flatMap(g => g.stocks) : sortedTiers.flatMap(t => t.stocks)),
    [viewMode, sectorGroups, sortedTiers],
  )

  return {
    direction, setDirection, sealMode, setSealMode, viewMode, setViewMode,
    statsMode, setStatsMode, filterKeys, setFilterKeys, extFields, setExtFields,
    showExtConfig, setShowExtConfig, showConcept, setShowConcept, showIndustry, setShowIndustry,
    selectedPrimarySector, setSelectedPrimarySector, selectedTag, setSelectedTag,
    ladderRules, monitoredSymbols, refetchMonitorRules, query, rawTiers, tiers,
    resolvedExtFields, sortedTiers, sectorGroups, ladderNavItems,
  }
}

function LimitBoardLadder({ asOf, setAsOf }: { asOf: string; setAsOf: (value: string) => void }) {
  const s = useLimitBoardState(asOf)
  const { data, isLoading, isError, refetch, isFetching } = s.query
  const [previewSymbol, setPreviewSymbol] = useState<string | null>(null)
  const [previewName, setPreviewName] = useState('')
  const [previewNavList, setPreviewNavList] = useState<NavItem[]>([])
  const [dimensionTarget, setDimensionTarget] = useState<DimensionMembersTarget | null>(null)

  const toggleDirection = useCallback((d: Direction) => {
    s.setDirection(d)
    storage.limitLadderDirection.set(d)
    const defaultKeys = d === 'down' ? ['limit_down', 'main', 'chinext'] : ['limit_up', 'main', 'chinext']
    const allTabs = [...statusTabs(d), ...BOARD_TABS]
    const valid = defaultKeys.filter(k => allTabs.some(t => t.key === k)) as FilterKey[]
    s.setFilterKeys(new Set(valid))
    storage.limitLadderBoard.set(valid)
    s.setSelectedPrimarySector(null)
  }, [s.setDirection, s.setFilterKeys, s.setSelectedPrimarySector])

  const handleSelectSealMode = useCallback((m: 'vol' | 'amount') => { s.setSealMode(m); storage.limitLadderSealMode.set(m) }, [s.setSealMode])
  const handleToggleViewMode = useCallback((next: 'boards' | 'sector') => { s.setViewMode(next); storage.limitLadderViewMode.set(next) }, [s.setViewMode])
  const handleToggleStatsMode = useCallback((next: 'primary' | 'raw') => {
    s.setStatsMode(next); storage.limitLadderStatsMode.set(next); s.setSelectedPrimarySector(null); s.setSelectedTag(null)
  }, [s.setStatsMode, s.setSelectedPrimarySector, s.setSelectedTag])
  const handleSelectPrimarySector = useCallback((sector: string | null) => s.setSelectedPrimarySector(prev => prev === sector ? null : sector), [s.setSelectedPrimarySector])
  const toggleConcept = useCallback(() => s.setShowConcept(prev => { const next = !prev; storage.limitLadderShowExt.set({ concept: next, industry: s.showIndustry }); return next }), [s.setShowConcept, s.showIndustry])
  const toggleIndustry = useCallback(() => s.setShowIndustry(prev => { const next = !prev; storage.limitLadderShowExt.set({ concept: s.showConcept, industry: next }); return next }), [s.setShowIndustry, s.showConcept])
  const handleSelectTag = useCallback((sel: { fieldKey: 'concept' | 'industry'; tag: string } | null) => s.setSelectedTag(prev => prev?.fieldKey === sel?.fieldKey && prev?.tag === sel?.tag ? null : sel), [s.setSelectedTag])
  const toggleFilter = useCallback((key: FilterKey) => {
    s.setFilterKeys(prev => { const next = new Set(prev); if (next.has(key)) next.delete(key); else next.add(key); storage.limitLadderBoard.set([...next]); return next })
  }, [s.setFilterKeys])
  const handleSaveExtFields = useCallback((f: ExtFieldConfig) => { s.setExtFields(f); storage.limitLadderExtFields.set(f) }, [s.setExtFields])
  const handleOpenDimension = useCallback((kind: DimensionKind, value: string, sourceField?: string) => {
    if (sourceField) setDimensionTarget({ kind, value, sourceField, date: (data?.as_of ?? asOf) || undefined })
  }, [asOf, data?.as_of])

  const ladderNavItemsRef = useRef(s.ladderNavItems)
  ladderNavItemsRef.current = s.ladderNavItems
  const handleStockClick = useCallback((symbol: string, name?: string, navList?: NavItem[]) => {
    setPreviewSymbol(symbol); setPreviewName(name ?? ''); setPreviewNavList(navList ?? ladderNavItemsRef.current)
  }, [])

  const sealedDegrade = useSealedDegrade(asOf, data?.as_of, data?.sealed_ready, data?.sealed_counts)
  const dateValue = (data?.as_of ?? asOf) || new Date().toISOString().slice(0, 10)
  const hasContent = !isLoading && !isError && !!data && s.rawTiers.length > 0

  return (
    <div className="flex flex-col h-full">
      <LadderHeader
        direction={s.direction} onToggleDirection={toggleDirection} data={data} sealedDegrade={sealedDegrade}
        sealMode={s.sealMode} onSelectSealMode={handleSelectSealMode} viewMode={s.viewMode} onToggleViewMode={handleToggleViewMode}
        filterKeys={s.filterKeys} onToggleFilter={toggleFilter} showConcept={s.showConcept} onToggleConcept={toggleConcept}
        showIndustry={s.showIndustry} onToggleIndustry={toggleIndustry} onOpenExtConfig={() => s.setShowExtConfig(true)}
        onRefetch={() => refetch()} isFetching={isFetching}
      />
      <OverviewBar tiers={s.tiers} dateValue={dateValue} onDateChange={setAsOf} filterKeys={s.filterKeys} bf={s.extFields.bf} direction={s.direction} />

      {isLoading ? (
        <div className="flex flex-1 items-center justify-center"><RefreshCw className="h-5 w-5 animate-spin text-muted" /></div>
      ) : isError ? (
        <ErrorState title={s.direction === 'down' ? '连跌数据加载失败' : '连板数据加载失败'} hint="行情接口暂时不可用，请重试；多次失败可检查数据源配置与网络" retrying={isFetching} onRetry={() => refetch()} />
      ) : !hasContent ? (
        <EmptyState icon={Flame} title={s.direction === 'down' ? '暂无连跌数据' : '暂无连板数据'} hint={s.direction === 'down' ? '该日期无跌停股或 enriched 数据未就绪' : '该日期无涨停股或 enriched 数据未就绪'} />
      ) : (
        <>
          {(s.extFields.showConceptStats ?? true) && (
            s.statsMode === 'primary' ? (
              <PrimarySectorStats tiers={s.tiers} direction={s.direction} selectedSector={s.selectedPrimarySector} onSelectSector={handleSelectPrimarySector} statsMode={s.statsMode} onToggleStatsMode={handleToggleStatsMode} hasRawConceptField={!!s.resolvedExtFields.concept?.field} />
            ) : (
              <div className="space-y-1">
                <div className="flex items-center gap-2 px-4">
                  <button type="button" onClick={() => handleToggleStatsMode('primary')} className="text-[10px] text-accent hover:underline cursor-pointer">切回主驱动板块分布</button>
                </div>
                <TagStats title="概念分布（原始全标签）" tiers={s.tiers} extFields={s.resolvedExtFields} fieldKey="concept" color={{ text: [250, 204, 21], textLight: [161, 98, 7], bg: [234, 179, 8] }} selectedTag={s.selectedTag} onSelect={handleSelectTag} onDimensionClick={handleOpenDimension} direction={s.direction} />
              </div>
            )
          )}
          {(s.extFields.showIndustryStats ?? true) && s.statsMode === 'raw' && (
            <TagStats title="行业分布" tiers={s.tiers} extFields={s.resolvedExtFields} fieldKey="industry" color={{ text: [96, 165, 250], textLight: [29, 78, 216], bg: [59, 130, 246] }} selectedTag={s.selectedTag} onSelect={handleSelectTag} onDimensionClick={handleOpenDimension} direction={s.direction} />
          )}
          <div className="flex-1 overflow-y-auto px-4 py-3 space-y-2">
            {s.viewMode === 'sector' ? (
              s.sectorGroups.map(group => (
                <section key={group.sector} className={`rounded-r-lg border-l-2 ${group.isIndependent ? 'border-sky-500/40' : 'border-orange-500/60'} bg-surface/50`}>
                  <div className="flex items-center gap-2 px-3 py-2 border-b border-border/50">
                    <span className={`text-sm font-bold ${group.isIndependent ? 'text-sky-600 dark:text-sky-300' : 'text-orange-700 dark:text-orange-300'}`}>{group.sector}</span>
                    <span className="text-xs text-muted tabular-nums">{group.stocks.length} 只{group.maxBoards >= 2 ? ` · 最高 ${group.maxBoards} 板` : ''}</span>
                  </div>
                  <div className="grid grid-cols-[repeat(auto-fill,minmax(150px,1fr))] gap-3 p-3">
                    {group.stocks.map(st => (
                      <StockCard key={`${st.symbol}-${st.status}`} stock={st} extFields={s.resolvedExtFields} direction={s.direction} sealMode={s.sealMode} monitored={s.monitoredSymbols.has(st.symbol)} monitorRule={s.ladderRules.get(st.symbol)} onMonitorChange={s.refetchMonitorRules} hasDepth={sealedDegrade.hasDepth} onClick={handleStockClick} onDimensionClick={handleOpenDimension} active={previewSymbol === st.symbol} statsMode={s.statsMode} showBoardsBadge onSelectPrimarySector={handleSelectPrimarySector} />
                    ))}
                  </div>
                </section>
              ))
            ) : (
              s.sortedTiers.map(t => (
                <TierGroup key={t.boards} tier={t} defaultOpen={t.boards >= 1 || t.count <= 8} extFields={s.resolvedExtFields} filterKeys={s.filterKeys} bf={s.extFields.bf} onStockClick={handleStockClick} selectedTag={s.selectedTag} onSelectTag={handleSelectTag} onDimensionClick={handleOpenDimension} direction={s.direction} sealMode={s.sealMode} monitoredSymbols={s.monitoredSymbols} ladderRules={s.ladderRules} onMonitorChange={s.refetchMonitorRules} hasDepth={sealedDegrade.hasDepth} activeSymbol={previewSymbol} statsMode={s.statsMode} onSelectPrimarySector={handleSelectPrimarySector} />
              ))
            )}
          </div>
        </>
      )}

      <DimensionMembersDialog target={dimensionTarget} onClose={() => setDimensionTarget(null)} onStockClick={(symbol, name, navList) => { setDimensionTarget(null); handleStockClick(symbol, name, navList) }} />
      <StockPreviewDialog symbol={previewSymbol} name={previewName} onClose={() => { setPreviewSymbol(null); setPreviewNavList([]) }} navList={previewNavList} onNavigate={(sym, n) => { setPreviewSymbol(sym); setPreviewName(n ?? '') }} />
      <AnimatePresence>
        {s.showExtConfig && <ExtConfigDialog fields={s.extFields} onSave={handleSaveExtFields} onClose={() => s.setShowExtConfig(false)} />}
      </AnimatePresence>
    </div>
  )
}
