/**
 * 集中管理所有 React Query key。
 *
 * - 新增查询只需在此加一行，所有消费方自动引用。
 * - SSE invalidation 基于 SSE_INVALIDATE_PREFIXES 列表，新增 key 无需改 useQuoteStream。
 */

// ===== Query Key 工厂 =====

export const QK = {
  indexWaves: (start: string, end: string) => ['index-waves', start, end] as const,
  indexWaveRoot: ['index-waves'] as const,
  eveningBacktestRoot: ['evening-backtest'] as const,
  userEveningBacktests: (userId: string) => ['evening-backtest', userId] as const,
  eveningBacktest: (userId: string, params: object) => ['evening-backtest', userId, params] as const,
  eveningReportRoot: ['evening-report'] as const,
  eveningReport: (date: string, version = '', mode = 'live') => ['evening-report', 'report', mode, date, version] as const,
  eveningReportStatus: (date = '') => ['evening-report', 'status', date] as const,
  eveningIntradaySlot: (date: string, slot: '0925' | '1430') => ['evening-intraday-slot', date, slot] as const,
  eveningPersonalRoot: (userId: string) => ['evening-personal', userId] as const,
  eveningPersonal: (userId: string, date: string, version: string) => ['evening-personal', userId, 'report', date, version] as const,
  eveningHistory: (userId: string, month: string) => ['evening-personal', userId, 'history', month] as const,
  sectorReviewAvailability: ['sector-review', 'availability'] as const,
  sectorReview: (mode: string, params: object) => ['sector-review', mode, params] as const,
  sectorReviewMembers: (mode: string, params: object, sector: string, snapshot: string, page: number) => ['sector-review', 'members', mode, params, sector, snapshot, page] as const,
  aiCredits: (userId: string) => ['ai-credits', userId] as const,
  users: (search = '', offset = 0) => ['users', search, offset] as const,
  loginEvents: (userId = '', offset = 0) => ['login-events', userId, offset] as const,
  // 全局 / 共享 (Layout 预取)
  capabilities:   ['capabilities'] as const,
  settings:       ['settings'] as const,
  assistantToolPermissions: ['assistant-tool-permissions'] as const,
  endpoints:      ['endpoints'] as const,
  version:        ['version'] as const,
  preferences:    ['preferences'] as const,
  dataSources:    ['data-sources'] as const,
  dataIntegrity:  ['data-integrity'] as const,
  capabilityMatrix: ['capability-matrix'] as const,
  quoteStatus:    ['quote-status'] as const,
  quoteInterval:  ['quote-interval'] as const,
  overviewMarket: (asOf?: string) => ['overview-market', asOf ?? 'latest'] as const,
  etfReference: (asOf?: string) => ['etf-reference', asOf ?? 'latest'] as const,
  etfFlow: (date?: string, window = 60) => ['etf-flow', date ?? 'latest', window] as const,
  etfFlowAll: ['etf-flow'] as const,
  indexQuotes:    ['index-quotes'] as const,
  sidebarCoreIndexQuotes: ['index-quotes', 'sidebar', 'core'] as const,

  // Watchlist
  watchlist:            ['watchlist'] as const,
  watchlistGroups:      ['watchlist-groups'] as const,
  watchlistQuotes:      ['watchlist-quotes'] as const,
  watchlistEnriched:    (ext?: string) => ['watchlist-enriched', ext] as const,
  // 异动边缘总览 (开启监控时才查询, 参数为 min_closeness/limit)
  auctionRoot: ['auction-board'] as const,
  auctionOverviewRoot: ['auction-board', 'overview'] as const,
  auctionDates: ['auction-board', 'dates'] as const,
  auctionStatus: ['auction-board', 'status'] as const,
  auctionOverview: (date: string, userId: string, includeObservation = false) => ['auction-board', 'overview', date, userId, includeObservation] as const,
  auctionBenchmark: (date: string) => ['auction-benchmark', date] as const,
  abnormalOverview:     (minCloseness: number, limit: number) => ['abnormal-overview', minCloseness, limit] as const,
  // 盘中异动信号聚合 (异动监控「盘中」tab)
  abnormalIntraday:     (limit: number, date?: string) => ['abnormal-intraday', limit, date] as const,
  // 不用 watchlist- 前缀: 日K历史盘中几乎不变, 若被 SSE quotes_updated 高频失效
  // (expert 1s) 会导致全自选日K每秒重拉, staleTime 形同虚设。
  // 刷新点: staleTime 过期 + Watchlist 增删自选/改蜡烛天数时的手动失效;
  // 当日最后一根蜡烛由 Watchlist 用 enriched 实时 OHLC 前端修补 (零额外请求)。
  watchlistKlineBatch:  (symbols: string) => ['kline-batch', symbols] as const,
  // 不用 watchlist- 前缀: 避免被 SSE quotes_updated 高频失效。
  // 分时图按自己的间隔读取本地数据，无需跟随每次行情更新重查。
  minuteBatch:          (symbols: string) => ['minute-batch', symbols] as const,
  instrumentSearch:     (q: string, assetTypes?: string) => ['instrument-search', q, assetTypes ?? 'stock'] as const,

  // Screener
  screener:             ['screener'] as const,
  screenerStrategies:   (assetType: string = 'stock', timeframe: '1d' | '1m' | 'all' = '1d') => ['screener-strategies', assetType, timeframe] as const,
  screenerTasksRoot: ['screener-tasks'] as const,
  screenerTasks: (asset: string, asOf: string) => ['screener-tasks', asset, asOf] as const,
  screenerSnapshot: (asset: string, strategyId: string, asOf: string, ext: string) => ['screener-cached', 'manual', asset, strategyId, asOf, ext] as const,
  screenerCachedSummary: ['screener-cached', 'summary'] as const,
  screenerCachedRoot:    ['screener-cached'] as const,
  screenerRunStatus:     (runId: string) => ['screener-run-status', runId] as const,
  screenerCachedResult: (strategyId: string, asOf?: string, ext?: string) => ['screener-cached', 'strategy', strategyId, asOf ?? '', ext ?? ''] as const,
  screenerCached:       (asOf?: string, ext?: string) => ['screener-cached', 'all', asOf ?? '', ext ?? ''] as const,
  screenerKlineBatch:   (symbols: string) => ['screener-kline-batch', symbols] as const,
  marketSnapshot:       ['market-snapshot'] as const,
  limitLadder:          (asOf?: string) => ['limit-ladder', asOf] as const,
  highBoardEmotion:     (asOf?: string) => ['limit-ladder', 'high-board-emotion', asOf ?? 'latest'] as const,
  regulatoryStance:     (asOf?: string) => ['limit-ladder', 'regulatory-stance', asOf ?? 'latest'] as const,
  strengthLadder:       (asOf?: string) => ['limit-ladder', 'strength', asOf ?? 'latest'] as const,

  factorColumns:        ['screener-scoring-columns'] as const,
  strategyLinkOptions: (assetType?: 'stock' | 'etf') => assetType
    ? ['strategy-link-options', assetType] as const
    : ['strategy-link-options'] as const,
  strategyDetail:       (id: string) => ['strategy-detail', id] as const,

  // Data / Pipeline
  dataStatus:           ['data-status'] as const,
  pipelineJobs:         ['pipeline-jobs'] as const,
  pipelineJob:          (id: string) => ['pipeline-job', id] as const,
  extData:              ['ext-data'] as const,
  extDataRows:          (id: string, date?: string, limit?: number, columns?: string) => ['ext-data-rows', id, date, limit, columns] as const,
  dimensionMembers:     (id: string, field: string, value: string, date?: string) => ['dimension-members', id, field, value, date] as const,
  dimensionIntraday:    (id: string, field: string, value: string, date?: string) => ['dimension-intraday', id, field, value, date] as const,
  analysisMenus:        ['analysis-menus'] as const,
  analysisMenu:         (id: string) => ['analysis-menu', id] as const,

  // Kline
  kline:                (symbol: string, start: string, end: string, extColumns?: string) =>
                           ['kline', symbol, start, end, extColumns ?? ''] as const,
  earningsBreakout:      (symbol: string, start: string, end: string) => ['earnings-breakout', symbol, start, end] as const,
  klineGaps:             (symbol: string, end: string) => ['kline-gaps', symbol, end] as const,
  klineBoxes:            (symbol: string, period: string, start: string, end: string) => ['kline-boxes', symbol, period, start, end] as const,
  klineLatest:          (symbol: string) => ['kline-latest', symbol] as const,
  stockAnnouncements:   (symbol: string) => ['stock-announcements', symbol] as const,
  stockLevels:          (symbol: string, days?: number) => ['stock-levels', symbol, days ?? 120] as const,
  klineMinute:          (symbol: string, date: string) =>
                             ['kline-minute', symbol, date] as const,
  klineMinuteRange:     (symbol: string, days: number) =>
                             ['kline-minute-range', symbol, days] as const,
  indexDaily:           (symbol: string, start: string, end: string) =>
                             ['index-daily', symbol, start, end] as const,
  indexMinute:          (symbol: string, date: string) =>
                             ['index-minute', symbol, date] as const,

  // Schema
  extDataSchemaAll:     ['ext-data-schema-all'] as const,
  extSeriesAll:         ['ext-series'] as const,
  extSeries:            (columns: string, date?: string | null, symbols?: string) => ['ext-series', columns, date ?? '', symbols ?? ''] as const,
  tableSchema:          (table: string) => ['table-schema', table] as const,

  // Custom Signals
  customSignals:        ['custom-signals'] as const,
  customSignalsOptions: ['custom-signals-options'] as const,

  // Monitor (监控规则 + 触发记录)
  monitorRules:         ['monitor-rules'] as const,
  monitorRuleOptions:   ['monitor-rule-options'] as const,
  lots:                 ['lots'] as const,
  lotsKline:            (symbols: string) => ['lots-kline', symbols] as const,

  // 模拟盘 (多账户: 键按账户隔离; paperAll 作账户无关失效前缀)
  paperAll:             ['paper'] as const,
  paperAccounts:        ['paper', 'accounts'] as const,
  paperOverview:        (acc: string) => ['paper', 'overview', acc] as const,
  paperOrders:          (acc: string) => ['paper', 'orders', acc] as const,
  paperTrades:          (acc: string) => ['paper', 'trades', acc] as const,
  paperNav:             (acc: string) => ['paper', 'nav', acc] as const,
  paperStats:           (acc: string) => ['paper', 'stats', acc] as const,
  paperRounds:          (acc: string) => ['paper', 'rounds', acc] as const,
  paperCompare:         ['paper', 'compare'] as const,
  paperAutoRules:       (acc: string) => ['paper', 'auto-rules', acc] as const,
  alerts:               (source?: string) => ['alerts', source ?? ''] as const,
  alertsTotal:          ['alerts-total'] as const,

  // AI 大盘复盘
  reviewPrompt:         (userId: string) => ['review-prompt', userId] as const,
  reviewPublication:    (date?: string) => ['review-publication', date ?? 'today'] as const,
  dragonTiger:          (date?: string) => ['dragon-tiger', date ?? 'latest'] as const,
  reviewReports:        ['review-reports'] as const,

  // 概念涨幅轮动矩阵
  rpsRotation:          (days: number) => ['rps-rotation', days] as const,

  // 市场环境(Regime) — 日级离线计算, 后台重算完成后随 data_updated 失效
  regimeHistory:        (limit?: number, start?: string, end?: string) => ['regime-history', limit ?? 0, start ?? '', end ?? ''] as const,
  regimeObservations:   (date: string) => ['regime-observations', date] as const,
  regimeLatest:         ['regime-latest'] as const,
  regimeStates:         (days: number) => ['regime-states', days] as const,
  regimeCoverage:       ['regime-coverage'] as const,
  regimePhases:         (start?: string, end?: string) => ['regime-phases', start ?? '', end ?? ''] as const,
  regimeMainline:       (kind: string, start?: string, end?: string) => ['regime-mainline', kind, start ?? '', end ?? ''] as const,
  // 板块切换 (盘中轮动, 全量分钟聚合) — 30s 前端轮询刷新; seriesKey = 自定义展示板块清单,
  // filterKey = 自动活跃榜行数与排除名单 (会改变结果的参数必须进查询键)
  sectorRotation:       (kind: string, flow?: string, bucket?: number, seriesKey?: string, filterKey?: string) => ['sector-rotation', kind, flow ?? '', bucket ?? 5, seriesKey ?? '', filterKey ?? ''] as const,
  // 板块切换的指数叠加线 (核心四只, 默认上证) — 分钟取当日, 日K取昨收基准
  sectorRotationIndexMinute: (symbol: string, date?: string) => ['sector-rotation-index-minute', symbol, date ?? ''] as const,
  sectorRotationIndexDaily:  (symbol: string) => ['sector-rotation-index-daily', symbol] as const,
  // 扩展表 schema 清单（与 extDataSchemaAll 共享同一缓存键，消除平行重复请求）
  extSchemaAll:         ['ext-data-schema-all'] as const,
} as const

/** 单股单日分钟落盘后，只刷新该股票的单日、多日和包含它的批量查询。 */
export function minuteCollectionAffectsQuery(key: readonly unknown[], symbol: string, date: string): boolean {
  switch (key[0]) {
    case 'kline-minute':
      return key[1] === symbol && (key[2] === date || key[2] === '')
    case 'kline-minute-range':
      return key[1] === symbol
    case 'minute-batch':
      return typeof key[1] === 'string' && key[1].split(',').includes(symbol)
    default:
      return false
  }
}

// ===== SSE 应该 invalidate 的 key 前缀列表 =====
// 新增需要 SSE 推送的查询，只需在此加一行
//
// 策略页不使用宽泛前缀: useQuoteStream 只对今日明细合并刷新价格展示，
// 摘要和历史不随行情 tick 刷新；监控重算仍由 strategy_results_updated 通知。

export const SSE_INVALIDATE_PREFIXES = [
  // 精确前缀: 只命中自选页的实时数据 (quotes/enriched)。不能用宽泛的 'watchlist' ——
  // 会误伤 ['watchlist'] (自选列表) 和 ['watchlist-groups'] (分组配置, 只随手动操作变化)。
  // 旧设置里的 'watchlist' 单开关由 useQuoteStream 兼容读取。
  'watchlist-quotes',
  'watchlist-enriched',
  'quote-status',
  'index-quotes',
  'overview-market',
  'limit-ladder',
  // 概念/行业分析的全市场快照 (#419): 后端读最新日内缓存, 行情更新后需重取,
  // 否则停留页面时板块聚合数值一直停留旧值。仅两页打开时才实际发请求。
  'market-snapshot',
] as const

// 后台落盘事件不受实时行情显示开关影响；仅失效受影响的数据集。
export const DATASET_QUERY_PREFIXES: Record<string, readonly string[]> = {
  daily_integrity: ['data-integrity'],
  index_waves: ['index-waves', 'evening-backtest'],
  evening_backtest: ['evening-backtest'],
  evening_report: ['auction-board', 'evening-backtest', 'evening-report', 'monitor-rules'],
  evening_intraday_slot: ['evening-intraday-slot', 'auction-board', 'monitor-rules'],
  evening_report_tracking: ['evening-backtest', 'evening-personal'],
  etf_reference: ['etf-reference'],
  etf_flow: ['etf-flow'],
  daily: ['auction-board', 'index-waves', 'evening-backtest', 'sector-review', 'kline-boxes', 'kline-gaps', 'earnings-breakout', 'kline', 'kline-latest', 'kline-batch', 'index-daily', 'index-quotes', 'screener-kline-batch', 'watchlist-enriched', 'overview-market', 'limit-ladder', 'market-snapshot', 'stock-levels', 'lots-kline', 'sector-rotation-index-daily', 'screener-cached', 'regime-history', 'regime-observations', 'regime-latest', 'regime-states', 'regime-coverage', 'regime-phases', 'regime-mainline', 'rps-rotation'],
  minute: ['kline-minute', 'kline-minute-range', 'index-minute', 'minute-batch', 'sector-rotation', 'sector-rotation-index-minute', 'dimension-intraday', 'etf-flow'],
  financials: ['financials', 'earnings-breakout'],
  regime: ['overview-market', 'regime-history', 'regime-observations', 'regime-latest', 'regime-states', 'regime-coverage', 'regime-phases', 'regime-mainline'],
  mainline: ['regime-mainline', 'regime-phases'],
  ext_data: ['ext-series', 'sector-review', 'ext-data', 'ext-data-rows', 'ext-data-schema-all', 'ext-schema-all', 'dimension-members', 'dimension-intraday', 'market-snapshot', 'watchlist-enriched', 'kline', 'kline-latest', 'kline-batch', 'screener-kline-batch', 'screener-cached', 'rps-rotation', 'sector-rotation'],
  review: ['review-publication', 'review-reports'],
  dragon_tiger: ['dragon-tiger'],
  auction_snapshot: ['auction-board'],
  auction_benchmark: ['auction-benchmark', 'auction-board'],
  calendar: ['index-waves', 'evening-backtest', 'sector-review', 'kline-boxes', 'etf-flow', 'evening-report'],
  index: ['index-waves', 'evening-backtest', 'sector-review', 'kline-boxes'],
  etf: ['sector-review', 'kline-boxes'],
  // ST/主线过滤配置先于重算发布；其他页面也必须立即重读口径有效性。
  config: ['auction-board', 'overview-market', 'regime-history', 'regime-observations', 'regime-latest', 'regime-states', 'regime-coverage', 'regime-phases', 'regime-mainline', 'sector-review', 'preferences', 'settings', 'capabilities', 'capability-matrix', 'data-sources', 'quote-status', 'quote-interval', 'monitor-rules', 'monitor-rule-options', 'screener-strategies', 'screener-cached', 'strategy-detail', 'watchlist', 'watchlist-groups', 'watchlist-enriched', 'watchlist-quotes', 'screener-scoring-columns'],
}

export function dataUpdateQueryPrefixes(datasets: readonly string[]): Set<string> {
  const affected = datasets.includes('all') ? Object.keys(DATASET_QUERY_PREFIXES) : datasets
  return new Set(['data-status', 'pipeline-jobs', 'pipeline-job',
    ...affected.flatMap(dataset => DATASET_QUERY_PREFIXES[dataset === 'enriched' ? 'daily' : dataset] ?? []),
  ])
}
