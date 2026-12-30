import { AbnormalBadge } from '@/components/AbnormalMove'
import { useId, useState, type MouseEvent, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { Link, useInRouterContext } from 'react-router-dom'
import type {
  ConsolidationWatchItem,
  EveningRecord,
  EveningReport,
  EveningPersonalRecord,
  MarketSentimentClassification,
  RecapPipelineBadge,
  RecapPipelineSummary,
  StageId,
} from '@/lib/api'
import type { ColumnConfig } from '@/lib/list-columns'
import { fmtPct, fmtPrice, fmtVolume, priceColorClass } from '@/lib/format'
import { StockDataTable } from '@/components/stock-table/StockDataTable'
import { useTableSort } from '@/components/stock-table/useTableSort'
import { SentimentClassification } from '@/components/SentimentClassification'
import { Modal } from '@/components/Modal'
import { EveningFilters, emptyEveningFilters, matchesEveningFilters, poolLabels, nicheLabels, boardLabels, dipLabel, eveningControl } from './EveningFilters'
import { EveningObservationDetails, EveningPerformanceDetails } from './EveningObservationDetails'
import { ConsolidationOverlapBadge, ConsolidationWatchSection } from './ConsolidationWatchSection'

/** 只消费归档入选顺序；不从完整候选数据中补名额或重新排名。 */
export function selectedReportStocks(report: EveningReport): EveningRecord[] {
  const bySymbol = new Map(report.records.map(row => [row.symbol, row]))
  return [...new Set(report.selected)].flatMap(symbol => {
    const row = bySymbol.get(symbol)
    return row ? [row] : []
  })
}

function plain(text: string): string {
  return text
    .replace(/MA(\d+)/g, '$1日均线')
    .replace(/ATR(?:_?\d+)?/g, '日常波动参考')
    .replace(/完整比较组|完整组/g, '同题材股票')
    .replace(/核心身份|身份/g, '跟踪判断')
    .replace(/地位分/g, '走势比较分数')
    .replace(/轮次/g, '题材阶段')
    .replace(/韧性/g, '抗跌表现')
}
function uniqueReasons(reasons: string[]) { return [...new Set(reasons.filter(Boolean).map(plain))] }

const routeLabels: Record<string, string> = {
  ...nicheLabels, dragon_turnover: '总龙换手', second_wave: '二波启动', catch_up_switch: '高低切补涨',
}
const numericColumns = [
  ['raw_close', '报告日收盘'], ['change_pct', '当日涨跌幅'], ['return_5d', '5日涨幅'],
  ['return_20d', '20日涨幅'], ['amount_day', '成交额'],
]
const columns: ColumnConfig[] = [
  { id: 'stock', source: { type: 'builtin', key: 'symbol' }, label: '股票', visible: true },
  { id: 'theme', source: { type: 'computed', key: 'theme' }, label: '分支 / 生态位', visible: true },
  ...numericColumns.map(([id, label]): ColumnConfig => ({ id, label, source: { type: 'computed', key: id }, visible: true, align: 'right' })),
  { id: 'reason', source: { type: 'computed', key: 'reason' }, label: '入池依据 / 次日预案', visible: true },
  { id: 'abnormal', source: { type: 'computed', key: 'abnormal_move' }, label: '异动状态', visible: true },
  { id: 'risk', source: { type: 'computed', key: 'risk' }, label: '风险与待核验', visible: true },
]
const sortableColumns = new Set(numericColumns.map(([id]) => id))
function sortValue(row: EveningRecord, column: ColumnConfig) {
  const value = row.observation.values[column.id]
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}
function riskNotes(row: EveningRecord) { return uniqueReasons(row.observation.risks ?? []) }

const shadowToneClasses: Record<RecapPipelineBadge['tone'], string> = {
  positive: 'border-emerald-500/35 bg-emerald-500/10 text-emerald-400 hover:bg-emerald-500/20',
  warning: 'border-warning/40 bg-warning/10 text-warning hover:bg-warning/20',
  danger: 'border-danger/40 bg-danger/10 text-danger hover:bg-danger/20',
  neutral: 'border-accent/35 bg-accent/10 text-accent hover:bg-accent/20',
}

function ShadowBadge({ badge, date, fallbackStage }: {
  badge: RecapPipelineBadge
  date: string
  fallbackStage: StageId
}) {
  const inRouter = useInRouterContext()
  const stage = badge.stage || fallbackStage
  const href = `/review?date=${encodeURIComponent(date)}&stage=${encodeURIComponent(stage)}`
  const title = badge.stale_upstream
    ? `${badge.reason}（上游已更新，结论可能过期 · 点击查看白盒依据）`
    : `${badge.reason}（点击查看白盒依据）`
  const resolvedTone = badge.tone ?? (badge.polarity === 'positive_karwei' ? 'positive' : badge.polarity === 'negative_warning' ? 'danger' : 'neutral')
  const cls = `inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-medium leading-tight transition-colors ${shadowToneClasses[resolvedTone] ?? shadowToneClasses.neutral}`
  const onClick = (e: MouseEvent) => { e.stopPropagation() }
  const content = (
    <>
      <span>AI {badge.tag}</span>
      {badge.stale_upstream && <span className="opacity-75">· 过期</span>}
    </>
  )
  return inRouter
    ? <Link to={href} title={title} onClick={onClick} data-shadow-badge={stage} className={cls}>{content}</Link>
    : <a href={href} title={title} onClick={onClick} data-shadow-badge={stage} className={cls}>{content}</a>
}

/** 浏览筛选和排序仅处理归档中的最终名单；历史回看表现由外层按需加载。 */
export function EveningReportContent({ report, recapSummary, waveBadges, renderActions, reportNotes, onOpenStock, onOpenDetails, personalRecords = [] }: {
  report: EveningReport
  recapSummary?: RecapPipelineSummary | null
  waveBadges?: ReactNode
  reportNotes?: string[]
  renderActions?: (row: EveningRecord, selected: EveningRecord[], closeDetails: () => void) => ReactNode
  onOpenStock?: (row: EveningRecord, selected: EveningRecord[]) => void
  onOpenDetails?: () => void
  personalRecords?: EveningPersonalRecord[]
}) {
  const activeRecapSummary = recapSummary?.status === 'ok' ? recapSummary : null
  const summaryDate = activeRecapSummary?.date || report.trade_date || report.date
  const selected = selectedReportStocks(report)
  const [filters, setFilters] = useState({ ...emptyEveningFilters })
  const [detail, setDetail] = useState<string | null>(null)
  const detailTitleId = useId()
  const sort = useTableSort<EveningRecord>(sortValue)
  const recordsBySymbol = new Map(personalRecords.map(record => [record.symbol, record]))
  const selectedSymbols = new Set(selected.map(row => row.symbol))
  const consolidationWatch = report.consolidation_watch ?? null
  const consolidationBySymbol = new Map(
    (consolidationWatch?.items ?? []).map(item => [item.symbol, item]),
  )
  const reportRecordsBySymbol = new Map(report.records.map(row => [row.symbol, row]))
  const handleOpenConsolidationStock = onOpenStock
    ? (item: ConsolidationWatchItem, list: ConsolidationWatchItem[]) => {
      const toRecord = (target: ConsolidationWatchItem): EveningRecord =>
        reportRecordsBySymbol.get(target.symbol) ?? {
          symbol: target.symbol,
          name: target.name,
          selected: false,
          observation: { board: target.board ?? null, values: {} },
        }
      onOpenStock(toRecord(item), list.map(toRecord))
    }
    : undefined
  const route = report.regime_route
  const branches = report.branches ?? []
  const themes = branches.map(b => ({ id: b.id, name: b.name }))
  const visible = sort.sortRows(selected.filter(row => matchesEveningFilters(row, filters)), columns)
  const detailRow = selected.find(row => row.symbol === detail)
  function openDetails(symbol: string) {
    setDetail(symbol)
    onOpenDetails?.()
  }
  const closeDetails = () => setDetail(null)
  const emptyReasons = uniqueReasons(report.statistics.zero_selection_reasons)
  const sentiment = report.market.sentiment as { classification?: MarketSentimentClassification } | undefined
  const classification = sentiment?.classification
  const renderCell = (row: EveningRecord, column: ColumnConfig) => {
    const observation = row.observation
    const plan = observation.next_day_plan
    const className = 'px-3 py-3 align-top'
    if (column.id === 'stock') {
      const stockBadge = activeRecapSummary?.stock_badges?.[row.symbol]
      const consolidationItem = consolidationBySymbol.get(row.symbol)
      return <td className={`${className} sticky left-0 z-[1] w-32 min-w-32 max-w-32 bg-surface sm:w-40 sm:min-w-40 sm:max-w-40`} data-report-stock={row.symbol}>
        <button className="block max-w-[104px] truncate text-left font-semibold text-foreground underline-offset-4 hover:text-accent hover:underline focus-visible:outline-accent sm:max-w-40" onClick={() => onOpenStock ? onOpenStock(row, visible) : openDetails(row.symbol)} aria-label={`${row.name}查看当前行情`}>{row.name}</button>
        <div className="mt-1 font-mono text-xs text-muted">{row.symbol}</div><div className="mt-1 text-[11px] text-secondary">{boardLabels[observation.board ?? ''] ?? '交易板块待核验'}</div>
        {stockBadge && <div className="mt-1"><ShadowBadge badge={stockBadge} date={summaryDate} fallbackStage="core_expectation" /></div>}
        {consolidationItem && <div className="mt-1"><ConsolidationOverlapBadge item={consolidationItem} /></div>}
        <div className="mt-1 text-[11px] text-secondary sm:hidden">{observation.niche?.label} · {observation.pool?.reason}</div>
        <button className="mt-1 min-h-8 text-xs font-medium text-accent underline-offset-4 hover:underline" aria-haspopup="dialog" onClick={() => openDetails(row.symbol)}>查看详情</button>
      </td>
    }
    if (column.id === 'theme') {
      const trackLabel = observation.pool?.id === 'W' ? '创业板首板洗盘' : observation.pool?.id === 'S' ? `趋势慢爬 · ${observation.slow_climb?.grade ?? ''}` : null
      return <td className={className}><div>{observation.primary_branch?.name ?? trackLabel ?? '—'}</div><div className="text-xs text-secondary">{observation.niche?.label ?? trackLabel ?? '生态位待核验'}</div></td>
    }
    if (column.id === 'abnormal') return <td className={`${className} min-w-36 text-xs`}><AbnormalBadge move={observation.abnormal_move} /></td>
    if (column.id === 'reason') {
      const watch = observation.dragon_watch
      const headroomPct = watch && typeof watch.headroom_pct === 'number' && Number.isFinite(watch.headroom_pct) ? watch.headroom_pct : null
      return <td className={`${className} min-w-60 max-w-72`}><p className="text-xs leading-5">{observation.attack?.grade ?? observation.slow_climb?.grade} {observation.pool?.reason}</p>
        {observation.pool?.id === 'B' && <p>低吸 · {dipLabel(observation.dip)}</p>}
        {plan && <p className="text-xs text-secondary">参考 {fmtPrice(plan.reference_prices.reference)} · 止损 {fmtPrice(plan.stop_price)}</p>}
        {watch && <p className="text-xs text-accent">{watch.tag} · MA5 {fmtPrice(watch.ma5)}{headroomPct !== null ? ` · 异动${fmtPct(headroomPct, 1)}` : ''}</p>}</td>
    }
    if (column.id === 'risk') { const notes = riskNotes(row); return <td className={`${className} min-w-56 max-w-72`}><p className="text-xs leading-5 text-warning">{notes.slice(0, 2).join('；') || '无新增价格风险提示'}</p>{notes.length > 2 && <button className="min-h-8 text-xs text-accent" aria-haspopup="dialog" onClick={() => openDetails(row.symbol)}>另有 {notes.length - 2} 项，查看详情</button>}</td> }
    const value = sortValue(row, column)
    const percent = column.id === 'change_pct' || column.id.startsWith('return_')
    return <td className={`${className} whitespace-nowrap text-right font-mono text-xs ${percent ? priceColorClass(value) : 'text-foreground'}`} title={value === null ? '必要数据缺失，不能补零' : undefined}>{value === null ? '—' : percent ? fmtPct(value) : column.id === 'amount_day' ? fmtVolume(value) : column.id === 'raw_close' ? fmtPrice(value) : value.toFixed(0)}</td>
  }
  return <section className="space-y-4" aria-label="后续观察名单">
    {waveBadges}
    <header className="space-y-1">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <h2 className="text-lg font-semibold text-foreground">{report.trade_date}</h2>
        <span className="text-sm text-secondary">本期观察 {selected.length} 只</span>
        {report.industry_status === 'missing' && <span className="text-xs text-warning">行业缺失</span>}
      </div>
      {(report.late_generation || report.recovery_note) && <p className="text-xs text-warning">{report.recovery_note ?? '迟到生成'} · 实际生成时间：{report.generated_at}</p>}
    </header>
    {route && <section aria-label="周期路由" className={`rounded-lg border p-4 ${route.no_open ? 'border-warning/50 bg-warning/5' : 'border-border bg-surface'}`}>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <h3 className="font-semibold">{route.reason}</h3>
        {activeRecapSummary?.mindset_badge && <ShadowBadge badge={activeRecapSummary.mindset_badge} date={summaryDate} fallbackStage="index_style" />}
        {route.pre_ok !== undefined && <span className={`text-xs ${route.pre_ok === false ? 'font-medium text-warning' : 'text-secondary'}`}>盘前准入：{route.pre_ok === true ? '通过' : route.pre_ok === false ? '熔断' : '样本待核验'}</span>}
        {typeof route.position_cap === 'number' && <span className="text-xs text-secondary">参考总仓位上限：{(route.position_cap * 100).toFixed(0)}%</span>}
      </div>
      {route.no_open ? <p className="mt-1 text-sm text-secondary">全部入选股票进入 C 观察池。</p> :
        <dl className="mt-2 grid gap-2 text-sm sm:grid-cols-2 lg:grid-cols-4">{(['A', 'B'] as const).map(id => <div key={id}>
          <dt className="font-medium">{poolLabels[id]}{id === 'A' && route.a_min_grade === 'A1' && ' · 仅 A1'}</dt>
          <dd className="text-secondary">{route.pools[id].map(k => routeLabels[k] ?? k).join('、') || '关闭'}</dd>
        </div>)}
        {route.open_tracks && <><div><dt className="font-medium">W 创业板洗盘</dt><dd className="text-secondary">{route.open_tracks.gem_washout ? '开放（≤3只）' : '关闭'}</dd></div>
          <div><dt className="font-medium">S 趋势慢爬</dt><dd className="text-secondary">{route.open_tracks.slow_climb.length ? `开放（${route.open_tracks.slow_climb.join('/')}）` : '关闭'}</dd></div></>}
        </dl>}
    </section>}
    {classification ? <SentimentClassification data={classification} /> : <p className="text-xs text-muted">情绪分类资料暂不可用。</p>}
    <EveningFilters value={filters} onChange={setFilters} themes={themes} />
    <ol className="flex flex-wrap gap-2" aria-label="入围分支">{branches.map(b => {
      const branchBadge = activeRecapSummary?.branch_badges?.[b.id] ?? activeRecapSummary?.branch_badges?.[b.name]
      return <li key={b.id} className="inline-flex flex-wrap items-center gap-1.5 rounded border border-border px-3 py-1.5 text-xs">
        <span><strong>{b.rank} · {b.name}</strong> · {b.is_persistent ? '持续主线' : '新晋分支'} · {b.selected_count === 0 ? '已入围，0只入选' : `入选 ${b.selected_count} 只`}</span>
        {branchBadge && <ShadowBadge badge={branchBadge} date={summaryDate} fallbackStage="branch_verdict" />}
      </li>
    })}</ol>
    <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-secondary"><span role="status">当前显示 {visible.length} / 本报告 {selected.length} 只</span><button className={eveningControl} disabled={!sort.sort} onClick={sort.reset}>恢复原报告顺序</button></div>
    {selected.length === 0 ? <div className="rounded-lg border border-border bg-surface px-5 py-6">
      <p className="font-medium text-foreground">暂无符合条件的观察股票</p>
      <p className="mt-2 text-sm leading-6 text-secondary">{emptyReasons.length ? emptyReasons.join('；') : '本期观察名单为空，具体原因未记录。'}</p>
    </div> : visible.length === 0 ? <div className="rounded-lg border border-border bg-surface px-5 py-8 text-center"><p>没有符合当前筛选的股票</p><p className="mt-2 text-xs text-secondary">本报告仍有 {selected.length} 只观察股票，清除筛选可恢复显示。</p></div> : (Object.keys(poolLabels) as (keyof typeof poolLabels)[]).filter(id => {
      if (id === 'A' || id === 'B' || id === 'C') return true
      if (filters.pool === id || visible.some(r => r.observation.pool?.id === id)) return true
      return id === 'W' ? Boolean(route?.open_tracks?.gem_washout) : Boolean(route?.open_tracks?.slow_climb?.length)
    }).map(id => {
      const rows = visible.filter(r => r.observation.pool?.id === id)
      return <section key={id} aria-label={poolLabels[id]}><h3 className="mb-2 font-semibold">{poolLabels[id]} · {rows.length} 只</h3>{rows.length ? <StockDataTable columns={columns} rows={rows} renderCell={renderCell} sort={sort.sort} onSortToggle={sort.toggle} sortableColumnIds={sortableColumns} minWidth={1280} className="overflow-x-auto rounded-lg border border-border bg-surface [&_th:first-child]:sticky [&_th:first-child]:left-0 [&_th:first-child]:z-[2] [&_th:first-child]:bg-elevated" /> : <p className="text-xs text-muted">当日无匹配股票</p>}</section>
    })}
    {consolidationWatch && (
      <ConsolidationWatchSection
        watch={consolidationWatch}
        tradeDate={report.trade_date}
        selectedSymbols={selectedSymbols}
        onOpenStock={handleOpenConsolidationStock}
      />
    )}
    {detailRow && createPortal(<Modal key={detailRow.symbol} onClose={closeDetails} labelledBy={detailTitleId}
      panelClassName="flex max-h-[85dvh] w-[calc(100vw-2rem)] max-w-4xl flex-col overflow-hidden break-words rounded-xl border border-border bg-surface text-foreground shadow-xl">
      <header className="flex shrink-0 items-start justify-between gap-4 border-b border-border p-4 sm:px-6 sm:py-5">
        <div className="min-w-0"><h3 id={detailTitleId} className="text-base font-semibold text-foreground sm:text-lg">{detailRow.name} · 观察详情</h3><p className="mt-1 text-xs text-secondary">{detailRow.symbol} · 报告日期 {report.trade_date}</p></div>
        <button className={`${eveningControl} shrink-0`} onClick={closeDetails}>关闭详情</button>
      </header>
      <div className="min-h-0 space-y-5 overflow-y-auto overscroll-contain p-4 sm:p-6">
        <EveningObservationDetails observation={detailRow.observation} definitions={report.variable_definitions} />
        {!!riskNotes(detailRow).length && <div className="text-sm leading-6 text-warning"><p className="font-medium">风险与待核验</p><ul className="list-inside list-disc">{riskNotes(detailRow).map(reason => <li key={reason}>{reason}</li>)}</ul></div>}
        {!!detailRow.wait_conditions?.length && <p className="text-sm text-secondary">后续观察：{uniqueReasons(detailRow.wait_conditions).join('；')}</p>}
        {recordsBySymbol.get(detailRow.symbol) && <EveningPerformanceDetails record={recordsBySymbol.get(detailRow.symbol)!} />}
      </div>
      {renderActions && <footer className="shrink-0 border-t border-border p-4 sm:px-6">{renderActions(detailRow, visible, closeDetails)}</footer>}
    </Modal>, document.body)}
    {(reportNotes ?? report.limitations ?? []).length > 0 && <p className="text-xs leading-5 text-secondary">报告说明：{uniqueReasons(reportNotes ?? report.limitations ?? []).join('；')}</p>}
  </section>
}
