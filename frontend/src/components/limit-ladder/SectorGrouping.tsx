import { useMemo, useState } from 'react'
import { ChevronDown, Layers } from 'lucide-react'
import type { LimitLadderStock, LimitLadderTier } from '@/lib/api'
import { useTheme } from '@/lib/theme'

export interface SectorLadderGroup {
  sector: string
  isIndependent: boolean
  maxBoards: number
  limitCount: number
  stocks: LimitLadderStock[]
}

/** 按主驱动板块聚类：按最高连板降序 → 主状态家数降序；独立走强归末尾，块内按高板→首板排列。 */
export function buildSectorGroups(
  tiers: LimitLadderTier[],
  direction: 'up' | 'down',
): SectorLadderGroup[] {
  const mainStatus = direction === 'down' ? 'limit_down' : 'limit_up'
  const buckets = new Map<string, { isIndependent: boolean; stocks: LimitLadderStock[]; maxBoards: number; limitCount: number }>()

  for (const tier of tiers) {
    for (const stock of tier.stocks) {
      const hasPrimary = !!stock.primary_sector
      const key = hasPrimary ? stock.primary_sector! : '独立走强'
      let bucket = buckets.get(key)
      if (!bucket) {
        bucket = { isIndependent: !hasPrimary, stocks: [], maxBoards: 0, limitCount: 0 }
        buckets.set(key, bucket)
      }
      const b = stock.boards ?? tier.boards
      bucket.stocks.push({ ...stock, boards: b })
      if (!stock.status || stock.status === mainStatus) {
        bucket.limitCount += 1
        if (b > bucket.maxBoards) bucket.maxBoards = b
      } else if (b > bucket.maxBoards) {
        bucket.maxBoards = b
      }
    }
  }

  return [...buckets.entries()]
    .map(([sector, b]) => ({
      sector,
      isIndependent: b.isIndependent,
      maxBoards: b.maxBoards,
      limitCount: b.limitCount,
      stocks: [...b.stocks].sort((a, c) => (c.boards ?? 0) - (a.boards ?? 0)),
    }))
    .sort((a, b) => {
      if (a.isIndependent !== b.isIndependent) return a.isIndependent ? 1 : -1
      if (b.maxBoards !== a.maxBoards) return b.maxBoards - a.maxBoards
      if (b.limitCount !== a.limitCount) return b.limitCount - a.limitCount
      if (b.stocks.length !== a.stocks.length) return b.stocks.length - a.stocks.length
      return a.sector.localeCompare(b.sector, 'zh-CN')
    })
}

export function PrimarySectorStats({
  tiers,
  direction,
  selectedSector,
  onSelectSector,
  statsMode,
  onToggleStatsMode,
  hasRawConceptField,
}: {
  tiers: LimitLadderTier[]
  direction: 'up' | 'down'
  selectedSector: string | null
  onSelectSector: (sector: string | null) => void
  statsMode: 'primary' | 'raw'
  onToggleStatsMode: (mode: 'primary' | 'raw') => void
  hasRawConceptField: boolean
}) {
  const [expanded, setExpanded] = useState(false)
  const isDark = useTheme() === 'dark'
  const mainStatus = direction === 'down' ? 'limit_down' : 'limit_up'

  const stats = useMemo(() => {
    const counts = new Map<string, { count: number; maxBoards: number }>()
    let independentCount = 0
    for (const tier of tiers) {
      for (const stock of tier.stocks) {
        if (stock.status && stock.status !== mainStatus) continue
        if (stock.primary_sector) {
          const cur = counts.get(stock.primary_sector) ?? { count: 0, maxBoards: 0 }
          cur.count += 1
          cur.maxBoards = Math.max(cur.maxBoards, stock.boards ?? tier.boards)
          counts.set(stock.primary_sector, cur)
        } else {
          independentCount += 1
        }
      }
    }
    const list = [...counts.entries()].sort((a, b) => {
      if (b[1].count !== a[1].count) return b[1].count - a[1].count
      return b[1].maxBoards - a[1].maxBoards
    })
    return { list, independentCount }
  }, [tiers, mainStatus])

  if (stats.list.length === 0 && stats.independentCount === 0) return null

  const maxCount = stats.list[0]?.[1].count ?? 1
  const needsExpand = stats.list.length > 10

  return (
    <div className="px-4">
      <div className="flex items-center gap-1.5 mb-1.5 w-full">
        <button
          type="button"
          onClick={() => needsExpand && setExpanded(v => !v)}
          className={`flex items-center gap-1.5 ${needsExpand ? 'cursor-pointer' : 'cursor-default'}`}
        >
          <Layers className="h-3 w-3 text-orange-500/80" />
          <span className="text-[10px] tracking-wider text-muted">主驱动板块分布</span>
          <span className="text-[10px] text-muted/60">{stats.list.length}</span>
        </button>
        {hasRawConceptField && (
          <div className="ml-2 inline-flex rounded bg-elevated/60 p-0.5 text-[10px]">
            <button
              type="button"
              onClick={() => onToggleStatsMode('primary')}
              className={`rounded px-1.5 py-px cursor-pointer ${statsMode === 'primary' ? 'bg-accent/15 text-accent font-medium' : 'text-muted hover:text-secondary'}`}
            >
              主驱动
            </button>
            <button
              type="button"
              onClick={() => onToggleStatsMode('raw')}
              className={`rounded px-1.5 py-px cursor-pointer ${statsMode === 'raw' ? 'bg-accent/15 text-accent font-medium' : 'text-muted hover:text-secondary'}`}
            >
              原始全标签
            </button>
          </div>
        )}
        {selectedSector && (
          <button
            type="button"
            onClick={() => onSelectSector(null)}
            className="text-[10px] text-accent hover:underline cursor-pointer"
          >
            清除筛选({selectedSector})
          </button>
        )}
        {needsExpand && (
          <button
            type="button"
            onClick={() => setExpanded(v => !v)}
            className="text-[10px] text-muted/60 hover:text-muted ml-auto flex items-center gap-0.5 cursor-pointer"
          >
            {expanded ? '收起' : '展开'}
            <ChevronDown className={`h-3 w-3 transition-transform ${expanded ? 'rotate-180' : ''}`} />
          </button>
        )}
      </div>

      <div className={`flex flex-wrap gap-1.5 pt-0.5 pl-1 ${expanded ? 'pb-2' : 'pb-0.5 max-h-[3.5rem] overflow-hidden'}`}>
        {stats.list.map(([name, info]) => {
          const intensity = Math.max(0.18, info.count / maxCount)
          const isSelected = selectedSector === name
          return (
            <button
              key={name}
              type="button"
              onClick={() => onSelectSector(isSelected ? null : name)}
              className="text-[11px] px-2 py-1 rounded-sm whitespace-nowrap cursor-pointer hover:brightness-110 transition-all"
              style={{
                color: isSelected
                  ? (isDark ? '#fff' : 'rgb(154,52,18)')
                  : (isDark ? `rgba(251,146,60,${0.65 + intensity * 0.35})` : `rgba(154,52,18,${0.75 + intensity * 0.25})`),
                backgroundColor: isSelected
                  ? `rgba(249,115,22,${isDark ? 0.65 : 0.25})`
                  : `rgba(249,115,22,${intensity * (isDark ? 0.2 : 0.14)})`,
                outline: isSelected ? `1px solid rgba(249,115,22,0.8)` : 'none',
                outlineOffset: 1,
              }}
            >
              {name}
              <span className="ml-1 opacity-75">{info.count}</span>
              {info.maxBoards >= 2 && (
                <span className="ml-1 text-[9px] opacity-65">最高{info.maxBoards}板</span>
              )}
            </button>
          )
        })}
        {stats.independentCount > 0 && (
          <button
            type="button"
            onClick={() => onSelectSector(selectedSector === '独立走强' ? null : '独立走强')}
            className={`text-[11px] px-2 py-1 rounded-sm whitespace-nowrap cursor-pointer border ${
              selectedSector === '独立走强'
                ? 'border-sky-500/70 bg-sky-500/20 text-sky-700 dark:text-sky-200'
                : 'border-border bg-elevated/40 text-muted hover:text-secondary'
            }`}
          >
            独立走强 <span className="ml-0.5 opacity-70">{stats.independentCount}</span>
          </button>
        )}
      </div>
    </div>
  )
}
