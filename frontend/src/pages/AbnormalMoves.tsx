import { MonitoringPeriod, windowText } from '@/components/AbnormalMove'
import { fmtSignedPct, formatAbnormalRule } from '@/components/limit-ladder/abnormalFormat'
import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useCurrentUser } from '@/lib/auth'
import { Link, Navigate, useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import {
  Activity, FlaskConical, HelpCircle, History, Power,
  RefreshCw, Ruler, Search, Settings2,
} from 'lucide-react'
import {
  api, type AbnormalIntradayRow, type AbnormalOverview, type AbnormalRow,
  type AbnormalStatus,
  type IntradaySignalKey,
} from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { storage } from '@/lib/storage'
import { toNavItems, type NavItem } from '@/lib/listNav'
import { fmtPrice, fmtPct, priceColorClass } from '@/lib/format'
import { boardTag } from '@/components/stock-table/primitives'
import { PageHeader } from '@/components/PageHeader'
import { StockPreviewDialog } from '@/components/StockPreviewDialog'
import { useQuoteStatus } from '@/lib/useSharedQueries'

/**
 * 异动监控 — 全时段异动中心, 盘中与多日偏移两个 tab:
 *
 * - 盘中异动 (盘中实时): enriched 当日信号聚合 — 涨停/炸板/翘板/跌停/新高/新低/放量
 * - 偏移异动 (多日累计): 沪深主板、创业板普通 A 股价格偏离、换手率与同向次数
 *   实时计算个股「偏离值/阈值」接近度, 找出处于异动边缘的标的。
 *
 * 偏移异动计算量可控: 主开关默认关闭, 开启后才发起轮询 (每 60s 一次); 关闭后
 * 保留展示上次计算结果 (含计算时间, 取自 localStorage)。规则口径通过工具栏「?」
 * 展开查看。告警走系统监控体系: 在「监控中心」创建异动监控规则后由后端持续评估,
 * 统一触发记录/站内通知/外部渠道推送。
 */

const WINDOW_KEYS = ['3d', 'turnover_3d', 'same_dir_10d', '10d', '30d'] as const
type WindowKey = (typeof WINDOW_KEYS)[number]

const WINDOW_LABELS: Record<WindowKey, string> = {
  '3d': '3日偏离',
  turnover_3d: '主板换手',
  same_dir_10d: '10日同向次数',
  '10d': '10日偏离',
  '30d': '30日偏离',
}

const STATUS_META: Record<AbnormalStatus, { label: string; cls: string; bar: string }> = {
  normal: { label: '正常', cls: 'text-secondary', bar: 'bg-muted' },
  pending_benchmark: { label: '基准待数据', cls: 'text-muted', bar: 'bg-muted' },
  data_gap: { label: '行情待数据', cls: 'text-muted', bar: 'bg-muted' },
  intraday_triggered: { label: '盘中预估触线', cls: 'border border-dashed border-warning text-warning', bar: 'bg-warning' },
  severe_triggered: { label: '严重异动已触发', cls: 'bg-danger/15 text-danger', bar: 'bg-danger' },
  ordinary_triggered: { label: '一般异动已触发', cls: 'bg-danger/15 text-danger', bar: 'bg-danger' },
  edge: { label: '异动边缘', cls: 'bg-warning/15 text-warning', bar: 'bg-warning' },
  watch: { label: '观察', cls: 'bg-elevated text-secondary', bar: 'bg-muted' },
}

const BOARDS = ['主板', '创业板', '科创板', '北交所'] as const

const REFRESH_MS = 60_000

type AbnormalTab = 'intraday' | 'deviation'

const TAB_META: Array<{ key: AbnormalTab; label: string; icon: typeof Activity; desc: string }> = [
  { key: 'intraday', label: '盘中异动', icon: Activity, desc: '当日量价信号 · 涨停/炸板/翘板/新高新低/放量' },
  { key: 'deviation', label: '偏移异动', icon: Ruler, desc: '多日累计偏离值 · 交易所异动规则接近度' },
]

// ---- 盘中信号元数据 (标签 + 配色, 与后端 _INTRADAY_SIGNALS 优先级同序) ----
const SIGNAL_KEYS: IntradaySignalKey[] = ['limit_up', 'broken', 'recovery', 'limit_down', 'new_high', 'new_low', 'volume_surge']

const SIGNAL_META: Record<IntradaySignalKey, { label: string; cls: string }> = {
  limit_up: { label: '涨停', cls: 'text-bull bg-bull/10 border-bull/25' },
  broken: { label: '炸板', cls: 'text-orange-400 bg-orange-400/10 border-orange-400/25' },
  recovery: { label: '翘板', cls: 'text-cyan-400 bg-cyan-400/10 border-cyan-400/25' },
  limit_down: { label: '跌停', cls: 'text-bear bg-bear/10 border-bear/25' },
  new_high: { label: '60日新高', cls: 'text-amber-400 bg-amber-400/10 border-amber-400/25' },
  new_low: { label: '60日新低', cls: 'text-sky-400 bg-sky-400/10 border-sky-400/25' },
  volume_surge: { label: '放量', cls: 'text-violet-400 bg-violet-400/10 border-violet-400/25' },
}

export function AbnormalMoves() {
  const [params] = useSearchParams()
  const isAdmin = useCurrentUser()?.role === 'admin'
  const [tab, setTab] = useState<AbnormalTab>('intraday')
  // navList: 弹窗切股的候选列表, 打开详情时由来源 tab 一并给出
  const [preview, setPreview] = useState<{ symbol: string; name: string; navList: NavItem[] } | null>(null)

  // 打开详情: 带上来源 tab 的候选列表, 切股限定在当前所见标的内
  const openStock = useCallback((symbol: string, name?: string, navList?: NavItem[]) => {
    setPreview({ symbol, name: name ?? symbol, navList: navList ?? [] })
  }, [])

  const handleNavigate = useCallback((sym: string, name?: string) => {
    setPreview(prev => (prev ? { ...prev, symbol: sym, name: name ?? sym } : prev))
  }, [])

  if (params.get('tab') === 'auction') {
    const search = new URLSearchParams(params)
    search.delete('tab')
    return <Navigate to={{ pathname: '/auction', search: search.toString() }} replace />
  }

  return (
    // 整页占满视口: 头部/tab固定, 只有各 tab 内容区滚动
    <div className="flex h-full min-h-0 flex-col">
      <div className="shrink-0">
        <PageHeader
          title="异动监控"
          subtitle="盘中量价信号与多日累计偏离"
          right={isAdmin &&
            <Link
              to="/monitor"
              className="inline-flex h-7 items-center gap-1 rounded border border-border bg-base px-2 text-[11px] text-secondary transition-colors hover:text-foreground"
              title="在监控中心创建「异动监控」规则: 后台持续评估, 触发时统一走触发记录/站内通知/外部渠道推送, 无需保持本页打开"
            >
              <Settings2 className="h-3 w-3" />
              告警规则
            </Link>
          }
        />
      </div>

      {/* tab 条: 交易时间线 盘中 → 偏移(多日) — 单行, 描述超宽截断 */}
      <div className="flex shrink-0 flex-nowrap items-center gap-3 px-5 pt-3">
        <div className="inline-flex shrink-0 items-center gap-0.5 rounded-full border border-border/50 bg-base/70 p-0.5">
          {TAB_META.map(t => {
            const Icon = t.icon
            const active = tab === t.key
            return (
              <button
                key={t.key}
                type="button"
                aria-pressed={active}
                onClick={() => setTab(t.key)}
                className={`inline-flex items-center gap-1.5 rounded-full px-3.5 py-1.5 text-xs transition-all ${
                  active
                    ? 'bg-accent/15 font-medium text-accent shadow-sm'
                    : 'text-secondary hover:text-foreground'
                }`}
              >
                <Icon className="h-3.5 w-3.5" />
                {t.label}
              </button>
            )
          })}
        </div>
        <span className="min-w-0 truncate text-[10px] text-muted">{TAB_META.find(t => t.key === tab)?.desc}</span>
      </div>

      <div className="flex min-h-0 flex-1 flex-col px-5 pb-4 pt-3">
        {tab === 'intraday' && (
          <IntradayView onPreview={(r, navList) => openStock(r.symbol, r.name ?? undefined, navList)} />
        )}
        {tab === 'deviation' && (
          <DeviationView onPreview={(r, navList) => openStock(r.symbol, r.name ?? undefined, navList)} />
        )}
      </div>

      {preview && (
        <StockPreviewDialog
          symbol={preview.symbol}
          name={preview.name}
          navList={preview.navList}
          onNavigate={handleNavigate}
          onClose={() => setPreview(null)}
        />
      )}
    </div>
  )
}

// ================================================================
// 盘中异动 tab
// ================================================================

function IntradayView({ onPreview }: {
  onPreview: (r: AbnormalIntradayRow, navList?: NavItem[]) => void
}) {
  const [params] = useSearchParams()
  const historyDate = params.get('date') || undefined
  const linkedSignal = params.get('signal') as IntradaySignalKey
  const [sigFilter, setSigFilter] = useState<'all' | IntradaySignalKey>(() => SIGNAL_KEYS.includes(linkedSignal) ? linkedSignal : 'all')
  const [boardFilter, setBoardFilter] = useState<'all' | (typeof BOARDS)[number]>('all')
  const [query, setQuery] = useState('')
  const [excludeSt, setExcludeSt] = useState(true)

  // 交易时段感知 (共享 Layout 的同 key 缓存, 无额外请求): 非交易时段停轮询
  const { data: quoteStatus } = useQuoteStatus()
  const q = useQuery({
    queryKey: QK.abnormalIntraday(500, historyDate),
    queryFn: () => api.abnormalIntraday(500, historyDate),
    // 非交易时段盘中信号不变, 60s → 5min 兜底 (开盘后自动恢复); 字段缺失保持原频率
    refetchInterval: historyDate ? false : () => (quoteStatus?.is_trading_hours === false ? 300_000 : REFRESH_MS),
  })
  const data = q.data
  const counts = data?.counts ?? {}

  const rows = useMemo(() => {
    let list = data?.rows ?? []
    if (sigFilter !== 'all') list = list.filter(r => r.signals.includes(sigFilter))
    if (boardFilter !== 'all') {
      // boardTag: 创/科/北有徽章, 主板返回 null
      const want = boardFilter === '主板' ? null
        : boardFilter === '创业板' ? '创'
          : boardFilter === '科创板' ? '科' : '北'
      list = list.filter(r => (boardTag(r.symbol)?.label ?? null) === want)
    }
    if (excludeSt) list = list.filter(r => !(r.name ?? '').toUpperCase().includes('ST'))
    const s = query.trim().toLowerCase()
    if (s) list = list.filter(r => `${r.symbol} ${r.name ?? ''}`.toLowerCase().includes(s))
    return list
  }, [data, sigFilter, boardFilter, excludeSt, query])

  // 切股导航列表: 当前筛选后的行序
  const navItems = useMemo(() => toNavItems(rows), [rows])
  // 行点击回调恒稳定 (ref 读导航列表): 行内闭包不随筛选/轮询重建, memo 行组件生效
  const navItemsRef = useRef(navItems)
  navItemsRef.current = navItems
  const handlePreviewRow = useCallback((row: AbnormalIntradayRow) => onPreview(row, navItemsRef.current), [onPreview])

  const total = (data?.rows ?? []).length

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-3">
      {/* 信号筛选 chips (带各类型计数) + 工具行 — 单行横向滚动, 不折行 */}
      <div className="flex shrink-0 flex-nowrap items-center gap-1.5 overflow-x-auto pb-0.5 [&>*]:shrink-0">
        <SigChip active={sigFilter === 'all'} onClick={() => setSigFilter('all')} label="全部" count={total} />
        {SIGNAL_KEYS.map(k => (
          <SigChip
            key={k}
            active={sigFilter === k}
            onClick={() => setSigFilter(k)}
            label={SIGNAL_META[k].label}
            count={counts[k] ?? 0}
            cls={SIGNAL_META[k].cls}
          />
        ))}
        <span className="ml-1 text-[10px] text-muted">
          数据截至 {data?.cache_date ?? '—'}
          {q.isFetching && ' · 更新中…'}
        </span>
        <div className="ml-auto flex items-center gap-2">
          <SegmentedControl
            value={boardFilter}
            onChange={v => setBoardFilter(v)}
            options={[
              { value: 'all' as const, label: '全板块' },
              ...BOARDS.map(b => ({ value: b, label: b })),
            ]}
          />
          <button
            type="button"
            onClick={() => q.refetch()}
            className="inline-flex h-7 items-center gap-1 rounded border border-border bg-base px-2 text-[11px] text-secondary transition-colors hover:text-foreground"
            title="立即刷新"
          >
            <RefreshCw className={`h-3 w-3 ${q.isFetching ? 'animate-spin' : ''}`} />
            刷新
          </button>
          <label className="flex items-center gap-1.5 text-[11px] text-secondary" title="过滤 ST/*ST 风险警示股票">
            <input type="checkbox" checked={excludeSt} onChange={e => setExcludeSt(e.target.checked)} className="h-3 w-3 accent-accent" />
            过滤ST
          </label>
          <div className="relative">
            <Search className="absolute left-2 top-1.5 h-3.5 w-3.5 text-muted" />
            <input
              value={query}
              onChange={e => setQuery(e.target.value)}
              placeholder="搜索代码/名称"
              className="h-7 w-40 rounded border border-border bg-base pl-7 pr-2 text-[11px] text-foreground"
            />
          </div>
        </div>
      </div>

      {/* 主表 */}
      <div className="min-h-0 flex-1 overflow-auto rounded-card border border-border bg-surface">
        <table className="w-full min-w-[900px] text-xs">
          <thead className="sticky top-0 z-10 bg-surface">
            <tr className="border-b border-border text-[10px] uppercase tracking-wider text-muted">
              <th className="w-10 px-2 py-2 text-right">#</th>
              <th className="px-2 py-2 text-left">代码 / 名称</th>
              <th className="px-2 py-2 text-right">现价</th>
              <th className="px-2 py-2 text-right">今日</th>
              <th className="px-2 py-2 text-left">信号</th>
              <th className="px-2 py-2 text-right" title="当日成交量 / 前5日平均成交量">量比</th>
              <th className="px-2 py-2 text-right" title="当日高低价差 / 前收盘价">振幅</th>
              <th className="px-2 py-2 text-right">换手</th>
            </tr>
          </thead>
          <tbody>
            {q.isLoading ? (
              <tr><td colSpan={8} className="px-3 py-10 text-center text-muted">正在加载盘中信号…</td></tr>
            ) : q.isError ? (
              <tr>
                <td colSpan={8} className="px-3 py-10 text-center">
                  <div className="flex flex-col items-center gap-2">
                    <span className="text-xs text-secondary">盘中信号加载失败，请检查数据源与网络</span>
                    <button
                      type="button"
                      onClick={() => q.refetch()}
                      disabled={q.isFetching}
                      className="inline-flex items-center gap-1.5 rounded-md border border-border px-2.5 py-1 text-xs text-accent transition-colors hover:bg-elevated disabled:opacity-50"
                    >
                      <RefreshCw className="h-3 w-3" />
                      重试
                    </button>
                  </div>
                </td>
              </tr>
            ) : rows.length === 0 ? (
              <tr><td colSpan={8} className="px-3 py-10 text-center text-muted">{data ? '当前筛选下没有命中标的' : '暂无数据'}</td></tr>
            ) : (
              rows.map((r, i) => (
                <IntradayRowView key={r.symbol} row={r} rank={i + 1} onPreview={handlePreviewRow} />
              ))
            )}
          </tbody>
        </table>
      </div>
    </div>
  )
}

function SigChip({ active, onClick, label, count, cls }: {
  active: boolean
  onClick: () => void
  label: string
  count: number
  cls?: string
}) {
  return (
    <button
      type="button"
      aria-pressed={active}
      onClick={onClick}
      className={`inline-flex items-center gap-1 rounded-full border px-2.5 py-1 text-[11px] transition-colors ${
        active
          ? (cls ?? 'border-accent/40 bg-accent/12 text-accent')
          : 'border-border bg-elevated text-secondary hover:text-foreground'
      }`}
    >
      <span className="font-mono text-xs font-semibold tabular-nums">{count}</span>
      {label}
    </button>
  )
}

const IntradayRowView = memo(function IntradayRowView({ row, rank, onPreview }: {
  row: AbnormalIntradayRow
  rank: number
  onPreview: (row: AbnormalIntradayRow) => void
}) {
  const board = boardTag(row.symbol)
  const clu = row.consecutive_limit_ups ?? 0
  return (
    <tr className="group border-b border-border/40 transition-colors last:border-0 hover:bg-elevated/50">
      <td className="px-2 py-1.5 text-right font-mono text-[10px] text-muted/70">{rank}</td>
      <td className="px-2 py-1.5">
        <button
          type="button"
          onClick={() => onPreview(row)}
          title="查看个股详情"
          className="flex min-w-0 items-center gap-1.5 text-left"
        >
          <span className="shrink-0 font-mono text-xs text-foreground transition-colors duration-150 group-hover:text-accent">{row.symbol}</span>
          <span className="min-w-0 max-w-40 truncate text-xs text-secondary transition-colors duration-150 group-hover:text-foreground">{row.name ?? '—'}</span>
          {board && (
            <span className={`shrink-0 rounded border px-1 text-[9px] font-bold leading-tight ${board.color}`}>
              {board.label}
            </span>
          )}
          {clu > 1 && (
            <span className="shrink-0 rounded border border-amber-500/30 bg-amber-500/10 px-1 text-[9px] font-bold leading-tight text-amber-500" title={`连续 ${clu} 日涨停`}>
              {clu}连板
            </span>
          )}
        </button>
      </td>
      <td className="px-2 py-1.5 text-right font-mono text-xs text-secondary">{fmtPrice(row.close)}</td>
      <td className={`px-2 py-1.5 text-right font-mono text-xs font-medium ${priceColorClass(row.change_pct)}`}>
        {fmtPct(row.change_pct)}
      </td>
      <td className="px-2 py-1.5">
        <div className="flex flex-wrap items-center gap-1">
          {row.signals.map(s => (
            <span key={s} className={`rounded border px-1 text-[9px] font-medium leading-tight ${SIGNAL_META[s].cls}`}>
              {SIGNAL_META[s].label}
            </span>
          ))}
        </div>
      </td>
      <td className="px-2 py-1.5 text-right font-mono text-xs tabular-nums text-secondary">
        {row.vol_ratio_5d != null ? row.vol_ratio_5d.toFixed(2) : '—'}
      </td>
      <td className="px-2 py-1.5 text-right font-mono text-xs tabular-nums text-secondary">
        {row.amplitude != null ? fmtPct(row.amplitude, 2) : '—'}
      </td>
      <td className="px-2 py-1.5 text-right font-mono text-xs tabular-nums text-secondary">
        {row.turnover_rate != null ? `${Number(row.turnover_rate).toFixed(2)}%` : '—'}
      </td>
    </tr>
  )
})

// ================================================================
// 偏移异动 tab (原有异动边缘监控, 逻辑保持不变)
// ================================================================

function DeviationView({ onPreview }: {
  onPreview: (r: AbnormalRow, navList?: NavItem[]) => void
}) {
  const isAdmin = useCurrentUser()?.role === 'admin'
  // 主开关: 默认关闭, 开启后才轮询计算 (仅控制本页计算, 后台告警由监控规则驱动)
  const [enabled, setEnabled] = useState(() => storage.abnormalEnabled.get(false))
  // 规则口径面板 (工具栏「?」)
  const [rulesOpen, setRulesOpen] = useState(false)
  // 上次计算结果: 开启时每次成功计算都落本地, 关闭后仍展示
  const [lastResult, setLastResult] = useState<AbnormalOverview | null>(
    () => {
      const saved = storage.abnormalLastResult.get(null) as AbnormalOverview | null
      return saved?.rule_version === 'abnormal-rule-v1' ? saved : null
    },
  )
  const [windowFilter, setWindowFilter] = useState<'all' | WindowKey>('all')
  const [direction, setDirection] = useState<'both' | 'up' | 'down'>('both')
  const [boardFilter, setBoardFilter] = useState<'all' | (typeof BOARDS)[number]>('all')
  const [minCloseness, setMinCloseness] = useState(0.5)
  const [query, setQuery] = useState('')
  const [watchlistOnly, setWatchlistOnly] = useState(false)
  const { data: quoteStatus } = useQuoteStatus()
  const overview = useQuery({
    queryKey: QK.abnormalOverview(minCloseness, 300),
    queryFn: () => api.abnormalOverview(minCloseness, 300),
    enabled, // 关闭时零计算
    // 非交易时段偏离快照不变, 60s → 5min 兜底 (开盘后自动恢复); 字段缺失保持原频率
    refetchInterval: () => (enabled && quoteStatus?.is_trading_hours !== false ? REFRESH_MS : 300_000),
    // 拖动 closeness 滑杆换 key 时沿用上一份结果, 不整表闪空
    placeholderData: (prev: any) => prev,
  })
  // 自选过滤在关闭 (查看上次结果) 时也可用: 自选列表是轻量接口, 不涉及全市场计算
  const watchlist = useQuery({
    queryKey: QK.watchlist,
    queryFn: api.watchlistList,
    enabled: watchlistOnly,
    staleTime: 30_000,
  })

  const toggleEnabled = (v: boolean) => {
    setEnabled(v)
    storage.abnormalEnabled.set(v)
    if (v) {
      overview.refetch()
    }
  }

  const data = overview.data
  useEffect(() => {
    if (!data) return
    setLastResult(data)
    storage.abnormalLastResult.set(data)
  }, [data])

  // 展示数据源: 开启 → 实时结果; 关闭 → 上次计算结果 (可能为空)
  const view = enabled ? data : lastResult
  const stale = !enabled && lastResult != null

  const watchSymbols = useMemo(() => {
    const set = new Set((watchlist.data?.symbols ?? []).map(e => e.symbol))
    return set
  }, [watchlist.data])

  const rows = useMemo(() => {
    let list = view?.rows ?? []
    if (windowFilter !== 'all') {
      list = list.filter(r => {
        const w = r.windows[windowFilter]
        return w != null && w.closeness >= minCloseness
      })
    }
    if (direction !== 'both') {
      list = list.filter(r => {
        return WINDOW_KEYS.some(key => {
          if (key === 'turnover_3d' || (windowFilter !== 'all' && windowFilter !== key)) return false
          const w = r.windows[key]
          if (!w) return false
          if (key === 'same_dir_10d') return (w[direction] ?? 0) / w.threshold >= minCloseness
          return w.closeness >= minCloseness && (direction === 'up' ? w.value > 0 : w.value < 0)
        })
      })
    }
    if (boardFilter !== 'all') list = list.filter(r => r.board === boardFilter)
    if (watchlistOnly) list = list.filter(r => watchSymbols.has(r.symbol))
    const q = query.trim().toLowerCase()
    if (q) {
      list = list.filter(r => `${r.symbol} ${r.name ?? ''}`.toLowerCase().includes(q))
    }
    return list
  }, [view, windowFilter, direction, boardFilter, watchlistOnly, watchSymbols, query, minCloseness])

  // 切股导航列表: 当前筛选后的行序
  const navItems = useMemo(() => toNavItems(rows), [rows])
  // 行点击回调恒稳定 (ref 读导航列表): 搜索/筛选敲键时 memo 行组件不再全表重渲染
  const navItemsRef = useRef(navItems)
  navItemsRef.current = navItems
  const handlePreviewRow = useCallback((row: AbnormalRow) => onPreview(row, navItemsRef.current), [onPreview])

  const counts = view?.counts
  const updating = overview.isFetching

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-3">
      {/* 规则口径面板 (工具栏「?」展开) */}
      {rulesOpen && (
        <div className="shrink-0 rounded-card border border-border bg-surface p-3">
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
            {ruleChips()}
          </div>
          <p className="mt-2.5 border-t border-border/60 pt-2 text-[10px] leading-relaxed text-muted">
            沪市主板、深市主板、创业板分别对照上证A指、深证A指、创业板综指。主板换手须同时满足日均换手达到前五日均值的30倍、累计换手达20%。盘中预估以盘后收盘和交易所通知为准。
          </p>
        </div>
      )}

      {/* 未开启且无历史结果: 说明 + 开启入口 (有上次结果时直接展示数据, 见下方 stale 横幅) */}
      {!enabled && !stale ? (
        <div className="flex min-h-0 flex-1 flex-col overflow-y-auto">
          <div className="m-auto rounded-card border border-border bg-surface p-8 text-center">
            <FlaskConical className="mx-auto h-8 w-8 text-muted/50" />
            <div className="mt-3 text-sm font-medium text-foreground">监控未开启</div>
            <p className="mx-auto mt-2 max-w-lg text-xs leading-relaxed text-muted">
              开启后监控沪深主板和创业板非 ST 股票，查看价格偏离、主板换手率和同向异动次数。
              计算量较大, 默认关闭; 每次计算的结果会保留, 关闭后仍可查看 (不再实时更新)。
            </p>
            {isAdmin && <p className="mx-auto mt-2 max-w-lg text-[11px] leading-relaxed text-muted/80">
              需要告警推送时, 在<Link to="/monitor?new=abnormal" className="text-accent hover:underline">监控中心</Link>
              新建「异动监控」规则 —— 后台持续评估, 触发时统一走触发记录 / 站内通知 / 外部渠道推送,
              与本页开关互不影响。
            </p>}
            <button
              type="button"
              onClick={() => toggleEnabled(true)}
              className="mt-5 inline-flex h-9 items-center gap-2 rounded-btn bg-accent px-4 text-xs font-medium text-white"
            >
              <Power className="h-4 w-4" />
              开启监控
            </button>
          </div>
        </div>
      ) : (
        <>
          {/* 关闭后展示上次计算结果 */}
          {stale && (
            <div className="flex shrink-0 flex-wrap items-center gap-2 rounded-card border border-warning/25 bg-warning/5 px-3 py-2">
              <History className="h-3.5 w-3.5 shrink-0 text-warning" />
              <span className="text-[11px] font-medium text-warning">已暂停计算 · 展示上次结果</span>
              <span className="text-[11px] text-secondary">
                上次计算 {fmtCalcTime(lastResult.asof)} · 数据截至 {lastResult.cache_date ?? '—'}
                {lastResult.includes_today ? ' (含今日收盘)' : ''}
              </span>
              <button
                type="button"
                onClick={() => toggleEnabled(true)}
                className="ml-auto inline-flex h-7 shrink-0 items-center gap-1 rounded border border-accent/40 bg-accent/10 px-2.5 text-[11px] font-medium text-accent transition-colors hover:bg-accent/15"
              >
                <Power className="h-3 w-3" />
                开启实时计算
              </button>
            </div>
          )}

          {/* 统计 + 控制 */}
          <div className="flex shrink-0 flex-wrap items-center gap-2">
            <StatusChip label="已触发" count={counts?.triggered} tone="danger" />
            <StatusChip label="盘中预估触线" count={counts && (counts.intraday_triggered ?? 0)} tone="warning" />
            <StatusChip label="基准待数据" count={counts && (counts.pending_benchmark ?? 0)} tone="muted" />
            <StatusChip label="异动边缘" count={counts && (counts.edge ?? 0)} tone="warning" />
            <StatusChip label="观察" count={counts && (counts.watch ?? 0)} tone="muted" />
            {enabled && (
              <span className="text-[10px] text-muted">
                数据截至 {data?.cache_date ?? '—'}
                {data && (data.is_intraday_estimate ? ' · 盘中预估，以收盘与交易所通知为准' : ' · 盘后收盘')}
              </span>
            )}
            <div className="ml-auto flex items-center gap-2">
              <button
                type="button"
                aria-pressed={rulesOpen}
                aria-label="查看异动规则口径"
                title="交易所异动规则口径 (阈值 / 偏离值计算方式)"
                onClick={() => setRulesOpen(v => !v)}
                className={`inline-flex h-7 w-7 items-center justify-center rounded border transition-colors ${
                  rulesOpen
                    ? 'border-accent/40 bg-accent/10 text-accent'
                    : 'border-border bg-base text-secondary hover:text-foreground'
                }`}
              >
                <HelpCircle className="h-3.5 w-3.5" />
              </button>
              {enabled && (
                <button
                  type="button"
                  onClick={() => overview.refetch()}
                  className="inline-flex h-7 items-center gap-1 rounded border border-border bg-base px-2 text-[11px] text-secondary transition-colors hover:text-foreground"
                  title="立即刷新"
                >
                  <RefreshCw className={`h-3 w-3 ${updating ? 'animate-spin' : ''}`} />
                  刷新
                </button>
              )}
              {/* 主开关: 开启后才开始轮询计算 */}
              <button
                type="button"
                role="switch"
                aria-checked={enabled}
                aria-label="启用异动监控计算"
                onClick={() => toggleEnabled(!enabled)}
                className={`inline-flex h-7 items-center gap-2 rounded border px-2.5 text-[11px] font-medium transition-colors ${
                  enabled
                    ? 'border-accent/40 bg-accent/12 text-accent'
                    : 'border-border bg-base text-secondary hover:text-foreground'
                }`}
              >
                <Power className="h-3 w-3" />
                {enabled ? '监控中 · 每60秒计算' : '开启监控'}
              </button>
            </div>
          </div>

          <div className="flex shrink-0 flex-wrap items-center gap-2">
            <SegmentedControl
              value={windowFilter}
              onChange={v => setWindowFilter(v)}
              options={[
                { value: 'all', label: '全部窗口' },
                ...WINDOW_KEYS.map(w => ({ value: w, label: WINDOW_LABELS[w] })),
              ]}
            />
            <SegmentedControl
              value={direction}
              onChange={v => setDirection(v)}
              options={[
                { value: 'both', label: '双向' },
                { value: 'up', label: '正向' },
                { value: 'down', label: '负向' },
              ]}
            />
            <SegmentedControl
              value={boardFilter}
              onChange={v => setBoardFilter(v)}
              options={[
                { value: 'all' as const, label: '全板块' },
                ...(['主板', '创业板'] as const).map(b => ({ value: b, label: b })),
              ]}
            />
            <label className="flex items-center gap-1.5 text-[11px] text-secondary" title="只看自选列表中的标的">
              <input
                type="checkbox"
                checked={watchlistOnly}
                onChange={e => setWatchlistOnly(e.target.checked)}
                className="h-3 w-3 accent-accent"
              />
              只看自选
            </label>
            <label className="flex items-center gap-1.5 text-[11px] text-secondary" title="接近度下限 (|偏离|/阈值)">
              接近度 ≥ {(minCloseness * 100).toFixed(0)}%
              <input
                type="range"
                min={30}
                max={100}
                step={5}
                value={minCloseness * 100}
                onChange={e => setMinCloseness(Number(e.target.value) / 100)}
                className="h-1 w-24 accent-accent"
              />
            </label>
            <div className="relative ml-auto">
              <Search className="absolute left-2 top-1.5 h-3.5 w-3.5 text-muted" />
              <input
                value={query}
                onChange={e => setQuery(e.target.value)}
                placeholder="搜索代码/名称"
                className="h-7 w-40 rounded border border-border bg-base pl-7 pr-2 text-[11px] text-foreground"
              />
            </div>
          </div>

          {/* 主表: 剩余空间内滚动 (页面本身不滚动) */}
          <div className="min-h-0 flex-1 overflow-auto rounded-card border border-border bg-surface">
            <table className="w-full min-w-[860px] text-xs">
              <thead className="sticky top-0 z-10 bg-surface">
                <tr className="border-b border-border text-[10px] uppercase tracking-wider text-muted">
                  <th className="w-10 px-2 py-2 text-right">#</th>
                  <th className="px-2 py-2 text-left">代码 / 名称</th>
                  <th className="px-2 py-2 text-right">现价</th>
                  <th className="px-2 py-2 text-right">今日</th>
                  {WINDOW_KEYS.map(w => (
                    <th key={w} className="px-2 py-2 text-right">
                      {WINDOW_LABELS[w]}
                      <span className="ml-1 normal-case text-muted/60">(阈值)</span>
                    </th>
                  ))}
                  <th
                    className="px-2 py-2 text-right"
                    title="相对基准价不触发严重异动的最大涨幅及对应触发规则（盘中为今日、盘后为明日）"
                  >
                    安全涨幅
                    <span className="ml-1 normal-case text-muted/60">(规则)</span>
                  </th>
                  <th
                    className="w-36 px-2 py-2 text-left"
                    title="取五项指标中的最高接近度。盘中触线以盘后收盘与交易所通知为准"
                  >
                    接近度
                    <span className="ml-1 normal-case text-muted/60">(最高档)</span>
                  </th>
                  <th className="px-2 py-2 text-center">状态</th>
                </tr>
              </thead>
              <tbody>
                {overview.isLoading ? (
                  <tr>
                    <td colSpan={12} className="px-3 py-10 text-center text-muted">
                      正在计算沪深主板与创业板异动…
                    </td>
                  </tr>
                ) : enabled && overview.isError ? (
                  <tr>
                    <td colSpan={12} className="px-3 py-10 text-center">
                      <div className="flex flex-col items-center gap-2">
                        <span className="text-xs text-secondary">偏离计算请求失败，请重试</span>
                        <button
                          type="button"
                          onClick={() => overview.refetch()}
                          disabled={overview.isFetching}
                          className="inline-flex items-center gap-1.5 rounded-md border border-border px-2.5 py-1 text-xs text-accent transition-colors hover:bg-elevated disabled:opacity-50"
                        >
                          <RefreshCw className="h-3 w-3" />
                          重试
                        </button>
                      </div>
                    </td>
                  </tr>
                ) : rows.length === 0 ? (
                  <tr>
                    <td colSpan={12} className="px-3 py-10 text-center text-muted">
                      {view ? '当前没有满足条件的标的' : '暂无数据'}
                    </td>
                  </tr>
                ) : (
                  rows.map((r, i) => (
                    <AbnormalRowView
                      key={r.symbol}
                      row={r}
                      rank={i + 1}
                      direction={direction}
                      onPreview={handlePreviewRow}
                    />
                  ))
                )}
              </tbody>
            </table>
          </div>
        </>
      )}
    </div>
  )

  function ruleChips() {
    return (view?.rules ?? FALLBACK_RULES).map((rule, i) => {
      // 对称窗口 (3日) 显示 ±X%; 严重异动窗口正负阈值不同, 显示 +X%/−Y%
      const thr = (['3d', '10d', '30d'] as const).map(w => {
        const t = rule.thresholds[w]
        const s = t.up === t.down ? `±${fmtThreshold(t.up)}` : `+${fmtThreshold(t.up)}/−${fmtThreshold(t.down)}`
        return `${w.replace('d', '日')}${s}`
      }).join(' / ')
      return (
        <div key={i} className="rounded border border-border bg-base px-2.5 py-2">
          <div className="text-[11px] font-medium text-foreground">
            {rule.board}
            {rule.st && <span className="ml-1 text-danger">ST</span>}
          </div>
          <div className="mt-0.5 font-mono text-[10px] text-muted">{thr} · {rule.note}</div>
        </div>
      )
    })
  }
}

/** 上次计算时间 (服务端 asof 秒级时间戳 → 本地日期时间) */
function fmtCalcTime(asofSec: number): string {
  const d = new Date(asofSec * 1000)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

function fmtThreshold(v: number | undefined): string {
  if (v == null) return '—'
  return `${(v * 100).toFixed(0)}%`
}

/** 全窗口里接近度最高的窗口 */
function dominantWindow(r: AbnormalRow): { key: WindowKey; value: number; threshold: number; closeness: number } | undefined {
  let best: { key: WindowKey; value: number; threshold: number; closeness: number } | undefined
  for (const w of WINDOW_KEYS) {
    const info = r.windows[w]
    if (info && (!best || info.closeness > best.closeness)) best = { key: w, ...info }
  }
  return best
}

const PRICE_WINDOW_KEYS = ['3d', '10d', '30d', 'same_dir_10d'] as const

/** 仅基于价格窗口判定是否应隐藏正向安全涨幅（含数据缺口与负向主导守卫） */
function shouldHidePositiveHeadroom(row: AbnormalRow, direction: 'both' | 'up' | 'down'): boolean {
  if (row.price_gap || row.status === 'pending_benchmark' || row.status === 'data_gap') {
    return true
  }
  if (direction === 'down') {
    return true
  }
  let maxPosCloseness = 0
  let dominantPrice: { key: (typeof PRICE_WINDOW_KEYS)[number]; info: NonNullable<AbnormalRow['windows'][string]> } | undefined
  for (const key of PRICE_WINDOW_KEYS) {
    const info = row.windows[key]
    if (!info) continue
    if (!dominantPrice || info.closeness > dominantPrice.info.closeness) {
      dominantPrice = { key, info }
    }
    const posCloseness = key === 'same_dir_10d'
      ? (info.threshold > 0 ? (info.up ?? 0) / info.threshold : 0)
      : (info.value > 0 ? info.closeness : 0)
    if (posCloseness > maxPosCloseness) {
      maxPosCloseness = posCloseness
    }
  }
  if (!dominantPrice) return false
  const isPriceDominantNegative = dominantPrice.key === 'same_dir_10d'
    ? (dominantPrice.info.down ?? 0) > (dominantPrice.info.up ?? 0)
    : dominantPrice.info.value < 0
  return maxPosCloseness < 0.5 && isPriceDominantNegative
}

const AbnormalRowView = memo(function AbnormalRowView({ row, rank, direction, onPreview }: {
  row: AbnormalRow
  rank: number
  direction: 'both' | 'up' | 'down'
  onPreview: (row: AbnormalRow) => void
}) {
  const board = boardTag(row.symbol)
  const dominant = dominantWindow(row)
  const meta = STATUS_META[row.status]
  return (
    <tr className="group border-b border-border/40 transition-colors last:border-0 hover:bg-elevated/50">
      <td className="px-2 py-1.5 text-right font-mono text-[10px] text-muted/70">{rank}</td>
      <td className="px-2 py-1.5">
        {/* 仅代码/名称可点击打开详情 (与自选列表一致), 其余单元格不可点 */}
        <button
          type="button"
          onClick={() => onPreview(row)}
          title="查看个股详情"
          className="flex min-w-0 items-center gap-1.5 text-left"
        >
          <span className="shrink-0 font-mono text-xs text-foreground group-hover:text-accent transition-colors duration-150">{row.symbol}</span>
          <span className="min-w-0 max-w-40 truncate text-xs text-secondary group-hover:text-foreground transition-colors duration-150">{row.name ?? '—'}</span>
          {board && (
            <span className={`shrink-0 rounded px-1 text-[9px] font-bold leading-tight border ${board.color}`}>
              {board.label}
            </span>
          )}
          {row.st && (
            <span className="shrink-0 rounded border border-danger/30 bg-danger/10 px-1 text-[9px] font-bold text-danger">
              ST
            </span>
          )}
        </button>
      </td>
      <td className="px-2 py-1.5 text-right font-mono text-xs text-secondary">{fmtPrice(row.close)}</td>
      <td className={`px-2 py-1.5 text-right font-mono text-xs font-medium ${priceColorClass(row.rt_pct)}`}>
        {fmtPct(row.rt_pct)}
      </td>
      {WINDOW_KEYS.map(w => {
        const info = row.windows[w]
        // 接近度取最高档: 来源窗口颜色加重 (加粗), 其余窗口淡化, 以此区分「哪一档」
        const isDominant = dominant?.key === w
        // 后端 threshold 已按偏离方向取对应侧 (严重异动负向阈值更严)
        if (w === 'turnover_3d' || w === 'same_dir_10d') return (
          <td key={w} className="whitespace-nowrap px-2 py-1.5 text-right font-mono">
            {info ? windowText(w, info) : w === 'turnover_3d' && row.turnover_status === 'not_applicable' ? '不适用' : '待数据'}
          </td>
        )
        const sign = info && info.value >= 0 ? '+' : '−'
        const keepClear = w === '10d' || w === '30d'
        return (
          <td key={w} className="px-2 py-1.5 text-right">
            {info ? (
              <span
                className={`font-mono text-xs tabular-nums ${priceColorClass(info.value)} ${isDominant ? 'font-semibold' : keepClear ? 'opacity-85' : 'opacity-50'}`}
                title={`阈值 ${sign}${fmtThreshold(info.threshold)} · 接近度 ${(info.closeness * 100).toFixed(0)}%${isDominant ? ' · 本行接近度来源' : ''}`}
              >
                {fmtPct(info.value)}
                <span className="ml-1 text-[9px] text-muted/60">/{sign}{fmtThreshold(info.threshold)}</span>
              </span>
            ) : (
              <span className="text-muted/40">—</span>
            )}
          </td>
        )
      })}
      <td className="whitespace-nowrap px-2 py-1.5 text-right">
        {(() => {
          const hr = row.headroom
          if (!hr || hr.severe_cap_pct == null || shouldHidePositiveHeadroom(row, direction)) {
            return <span className="font-mono text-xs text-muted/40">—</span>
          }
          const ruleText = formatAbnormalRule(hr.binding_window ?? '10d', row.board, hr.same_dir_threshold)
          const dayLabel = hr.mode === 'today' ? '今日安全涨幅' : '明日安全涨幅'
          const triggerPriceText = hr.severe_trigger_price != null && hr.severe_trigger_price > 0
            ? ` · 触线 ${hr.severe_trigger_price.toFixed(2)}元`
            : ''
          const ordText = hr.ordinary_cap_pct != null
            ? ` ｜ 一般异动(${formatAbnormalRule('3d', row.board)}) ${fmtSignedPct(hr.ordinary_cap_pct)}`
            : ''
          return (
            <div
              className="flex flex-col items-end leading-tight"
              title={`${dayLabel} ${fmtSignedPct(hr.severe_cap_pct)}${triggerPriceText} · 规则 ${ruleText}${ordText}`}
            >
              <span className={`font-mono text-xs tabular-nums ${hr.limit_triggers_severe ? 'font-semibold text-danger' : 'text-foreground'}`}>
                {fmtSignedPct(hr.severe_cap_pct)}
              </span>
              <span className="text-[10px] text-muted">{ruleText}</span>
            </div>
          )
        })()}
      </td>
      <td className="px-2 py-1.5">
        <div
          className="flex items-center gap-1.5"
          title="取五项指标中的最高接近度。盘中触线以盘后收盘与交易所通知为准"
        >
          <div className="h-1.5 w-20 overflow-hidden rounded-full bg-elevated">
            <div
              className={`h-full rounded-full transition-all ${meta.bar}`}
              style={{ width: `${Math.min(100, (dominant?.closeness ?? 0) * 100)}%` }}
            />
          </div>
          <span className="font-mono text-[10px] tabular-nums text-secondary">
            {((dominant?.closeness ?? 0) * 100).toFixed(0)}%
          </span>
        </div>
      </td>
      <td className="px-2 py-1.5 text-center">
        <span className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${meta.cls}`}>{meta.label}</span>
        <MonitoringPeriod move={row} />
      </td>
    </tr>
  )
})

function StatusChip({ label, count, tone }: { label: string; count?: number; tone: 'danger' | 'warning' | 'muted' }) {
  const toneCls =
    tone === 'danger'
      ? 'border-danger/30 bg-danger/8 text-danger'
      : tone === 'warning'
        ? 'border-warning/30 bg-warning/8 text-warning'
        : 'border-border bg-elevated text-secondary'
  return (
    <span className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11px] ${toneCls}`}>
      <span className="font-mono text-sm font-semibold tabular-nums">{count ?? '—'}</span>
      {label}
    </span>
  )
}

function SegmentedControl<T extends string>({ value, onChange, options }: {
  value: T
  onChange: (v: T) => void
  options: Array<{ value: T; label: string }>
}) {
  return (
    <div className="inline-flex h-7 overflow-hidden rounded border border-border bg-base">
      {options.map(o => (
        <button
          key={o.value}
          type="button"
          aria-pressed={value === o.value}
          onClick={() => onChange(o.value)}
          className={`px-2.5 text-[11px] transition-colors ${
            value === o.value ? 'bg-accent/10 text-accent' : 'text-muted hover:text-foreground'
          }`}
        >
          {o.label}
        </button>
      ))}
    </div>
  )
}

/** 后端数据未到时的规则表兜底 (与后端 RULES_META 同步维护)
 *  阈值为 {正, 负} 双侧: 3日对称, 严重异动 10日+100%/−50%、30日+200%/−70% (负向更严)
 *  2026-07-06 起主板风险警示(ST)股票与普通股票同标准 (原±15%特别规定已废止) */
const FALLBACK_RULES: Array<{ board: string; st: boolean; thresholds: Record<string, { up: number; down: number }>; note: string }> = [
  { board: '主板', st: false, thresholds: { '3d': { up: 0.2, down: 0.2 }, '10d': { up: 1.0, down: 0.5 }, '30d': { up: 2.0, down: 0.7 } }, note: '10日同向4次' },
  { board: '创业板', st: false, thresholds: { '3d': { up: 0.3, down: 0.3 }, '10d': { up: 1.0, down: 0.5 }, '30d': { up: 2.0, down: 0.7 } }, note: '10日同向3次' },

]
