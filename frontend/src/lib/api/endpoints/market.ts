import { COMPUTE_REQUEST_TIMEOUT_MS, DEFAULT_REQUEST_TIMEOUT_MS, request, requestKlineBatch } from '../client'
import type { PipelineJob } from '../types/data'
import type {
  BoxOscillationResponse,
  EarningsBreakoutResponse,
  EtfFlowBoard,
  EtfReference,
  HighBoardEmotionResult,
  IndexInstrument,
  KlineDailyLatestResponse,
  KlineDailyResponse,
  KlinePeriod,
  KlineRow,
  LimitLadderResult,
  MainlineFilter,
  MainlineResult,
  MarketSnapshotRow,
  MinuteKlineRow,
  MinuteKlineSession,
  OverviewMarket,
  PhaseSegments,
  PriceGapsResponse,
  PriceLimitInfo,
  Quote,
  RegimeCoverage,
  RegimeHistory,
  RegimeRow,
  RegimeStates,
  RegulatoryStanceResult,
  RpsRotationData,
  ScreenerCachedResult,
  ScreenerCachedSummary,
  ScreenerResult,
  ScreenerRunAllSummary,
  ScreenerRunStatus,
  ScreenerTaskStatus,
  ScreenerTasksSummary,
  SectorRotation,
  SentimentObservations,
  StrategyLoadError,
  StrengthLadderResult,
  WatchlistEntry,
  WatchlistGroup,
  WatchlistGroupColor,
  WatchlistImportResult,
} from '../types/market'
import type { DimensionIntradayResult } from '../types/data'
import type { FactorColumn, StrategyDetail } from '../types/strategy'

export const marketEndpoints = {
  klineDaily: (symbol: string, days = 120, dateRange?: { start: string; end: string }, extColumns?: string, signal?: AbortSignal) =>
    request<KlineDailyResponse>(
      (dateRange
        ? `/api/kline/daily?symbol=${encodeURIComponent(symbol)}&start_date=${dateRange.start}&end_date=${dateRange.end}`
        : `/api/kline/daily?symbol=${encodeURIComponent(symbol)}&days=${days}`)
      + (extColumns ? `&ext_columns=${encodeURIComponent(extColumns)}` : ''),
      { signal, timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS },
    ),
  klineEarningsBreakout: (symbol: string, range: { start: string; end: string }, signal?: AbortSignal) =>
    request<EarningsBreakoutResponse>(`/api/kline/earnings-breakout?symbol=${encodeURIComponent(symbol)}&start_date=${range.start}&end_date=${range.end}`, { signal, timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS }),
  klineGaps: (symbol: string, end: string, signal?: AbortSignal) =>
    request<PriceGapsResponse>(`/api/kline/gaps?symbol=${encodeURIComponent(symbol)}&end_date=${end}`, { signal, timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS }),
  klineBoxes: (symbol: string, period: KlinePeriod, range: { start: string; end: string }, signal?: AbortSignal) =>
    request<BoxOscillationResponse>(`/api/kline/boxes?symbol=${encodeURIComponent(symbol)}&period=${period}&start_date=${range.start}&end_date=${range.end}`, { signal, timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS }),
  klineDailyLatest: (symbol: string, signal?: AbortSignal) =>
    request<KlineDailyLatestResponse>(
      `/api/kline/daily/latest?symbol=${encodeURIComponent(symbol)}`,
      { signal, timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS },
    ),
  klineDailyBatch: (symbols: string[], days = 12, signal?: AbortSignal) =>
    requestKlineBatch<KlineRow>('/api/kline/daily-batch', symbols, { days }, signal),
  klineMinuteBatch: (symbols: string[], date?: string, since?: string, signal?: AbortSignal) =>
    requestKlineBatch<MinuteKlineRow>('/api/kline/minute-batch', symbols,
      { date, since }, signal),
  instrumentSearch: (q: string, limit = 20, assetTypes?: string) =>
    request<{ results: { symbol: string; name: string; code: string; asset_type?: string }[] }>(
      `/api/kline/instruments/search?q=${encodeURIComponent(q)}&limit=${limit}${assetTypes ? `&asset_types=${encodeURIComponent(assetTypes)}` : ''}`,
    ),

  /** 批量查股票名称 (传入 symbol 列表, 返回 {symbol: name}) */
  instrumentNames: (symbols: string[]) =>
    request<{ names: Record<string, string> }>('/api/kline/instruments/names', {
      method: 'POST',
      body: JSON.stringify(symbols),
    }),
  klineMinute: (symbol: string, date?: string, live?: boolean, signal?: AbortSignal) =>
    request<{
      symbol: string
      name?: string
      stock_info?: { name?: string; total_shares?: number; float_shares?: number }
      date: string | null
      rows: MinuteKlineRow[]
      source?: 'local' | 'live' | 'none'
      asset_type?: 'stock' | 'etf' | 'index'
      price_limit?: PriceLimitInfo | null
      prev_close?: number | null
    }>(
      `/api/kline/minute?symbol=${encodeURIComponent(symbol)}${date ? `&date=${date}` : ''}${live ? '&live=1' : ''}`,
      { signal, timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS },
    ),
  minuteFetch: (symbol: string, date: string) =>
    request<{ status: 'started'; symbol: string; date: string; job_id: string; reused: boolean }>('/api/kline/minute/fetch', {
      method: 'POST',
      body: JSON.stringify({ symbol, date }),
    }),
  minuteFetchJob: (id: string) => request<PipelineJob>(`/api/kline/minute/fetch/${encodeURIComponent(id)}`),
  /** 最多返回最近 days 个已落库交易日的分时；只读本地 */
  klineMinuteRange: (symbol: string, days = 10, signal?: AbortSignal) =>
    request<{
      symbol: string
      name?: string
      asset_type: 'stock' | 'etf' | 'index'
      requested_days: number
      sessions: MinuteKlineSession[]
      source: 'local' | 'none'
    }>(
      `/api/kline/minute-range?symbol=${encodeURIComponent(symbol)}&days=${days}`,
      { signal, timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS },
    ),
  indexDaily: (symbol: string, days = 120, dateRange?: { start: string; end: string }) =>
    request<{
      symbol: string
      name?: string
      index_info?: IndexInstrument
      rows: KlineRow[]
      source?: string
    }>(
      dateRange
        ? `/api/index/daily?symbol=${encodeURIComponent(symbol)}&start_date=${dateRange.start}&end_date=${dateRange.end}`
        : `/api/index/daily?symbol=${encodeURIComponent(symbol)}&days=${days}`,
    ),
  indexMinute: (symbol: string, date?: string) =>
    request<{
      symbol: string
      name?: string
      date: string | null
      rows: MinuteKlineRow[]
      source?: string
    }>(
      `/api/index/minute?symbol=${encodeURIComponent(symbol)}${date ? `&date=${date}` : ''}`,
    ),
  syncIndexDaily: (days = 365) =>
    request<{ job_id: string; reused: boolean }>(
      `/api/index/sync_daily?days=${days}`,
      { method: 'POST' },
    ),
  /** 普通同步首次回溯 days 自然日、之后增量；extend 或 days>=365 向前扩展约 days 个交易日 */
  syncMinute: (days?: number, extend?: boolean) =>
    request<{ status: string; job_id: string }>('/api/kline/sync_minute', {
      method: 'POST',
      body: JSON.stringify({ ...(days ? { days } : {}), ...(extend ? { extend: true } : {}) }),
    }),
  /** 单标的按本地交易日历选最近 days 个交易日；默认复用分钟同步偏好数值 */
  syncMinuteSingle: (symbol: string, days?: number) =>
    request<{ status: string; job_id: string; symbol?: string }>('/api/kline/sync_minute_single', {
      method: 'POST',
      body: JSON.stringify({ symbol, ...(days != null ? { days } : {}) }),
    }),
  clearMinute: () =>
    request<{ status: string; removed: number }>('/api/kline/clear_minute', {
      method: 'POST',
      body: JSON.stringify({ confirm: true }),
    }),
  repairDaily: (startDate: string) =>
    request<{ status: string; job_id: string }>('/api/kline/repair_daily', {
      method: 'POST',
      body: JSON.stringify({ start_date: startDate }),
    }),
  rebuildEnriched: () =>
    request<{ status: string; job_id: string }>('/api/kline/rebuild_enriched', {
      method: 'POST',
    }),

  watchlistList: () => request<{ symbols: WatchlistEntry[] }>('/api/watchlist'),
  watchlistAdd: (symbol: string, note = '', groupId?: string | null) =>
    request<{ symbols: WatchlistEntry[] }>('/api/watchlist', {
      method: 'POST',
      body: JSON.stringify({ symbol, note, group_id: groupId ?? null }),
    }),
  watchlistBatchAdd: (symbols: string[], note = '', groupId?: string | null, groupIds?: string[]) =>
    request<{ symbols: WatchlistEntry[]; added: number }>('/api/watchlist/batch', {
      method: 'POST',
      body: JSON.stringify({
        symbols,
        note,
        group_id: groupId ?? null,
        group_ids: groupIds?.length ? groupIds : null,
      }),
    }),
  watchlistGroups: () =>
    request<{ groups: WatchlistGroup[] }>('/api/watchlist/groups'),
  watchlistGroupCreate: (name: string, color: WatchlistGroupColor) =>
    request<{ groups: WatchlistGroup[]; group: WatchlistGroup }>('/api/watchlist/groups', {
      method: 'POST',
      body: JSON.stringify({ name, color }),
    }),
  watchlistGroupRename: (groupId: string, name: string, color: WatchlistGroupColor) =>
    request<{ groups: WatchlistGroup[] }>(
      `/api/watchlist/groups/${encodeURIComponent(groupId)}`,
      { method: 'PUT', body: JSON.stringify({ name, color }) },
    ),
  watchlistGroupReorder: (orderedIds: string[]) =>
    request<{ groups: WatchlistGroup[] }>('/api/watchlist/groups/reorder', {
      method: 'PUT',
      body: JSON.stringify({ ordered_ids: orderedIds }),
    }),
  watchlistGroupDelete: (groupId: string) =>
    request<{ groups: WatchlistGroup[]; symbols: WatchlistEntry[] }>(
      `/api/watchlist/groups/${encodeURIComponent(groupId)}`,
      { method: 'DELETE' },
    ),
  watchlistGroupClear: (groupId: string) =>
    request<{ symbols: WatchlistEntry[] }>(
      `/api/watchlist/groups/${encodeURIComponent(groupId)}/clear`,
      { method: 'POST' },
    ),
  watchlistGroupTransfer: (symbols: string[], source_group_id: string | null, target_group_id: string, action: 'copy' | 'move') =>
    request<{ symbols: WatchlistEntry[] }>('/api/watchlist/groups/transfer', {
      method: 'POST', body: JSON.stringify({ symbols, source_group_id, target_group_id, action }),
    }),
  watchlistGroupAddMember: (groupId: string, symbol: string) =>
    request<{ symbols: WatchlistEntry[] }>(
      `/api/watchlist/groups/${encodeURIComponent(groupId)}/members/${encodeURIComponent(symbol)}`,
      { method: 'POST' },
    ),
  watchlistGroupRemoveMember: (groupId: string, symbol: string) =>
    request<{ symbols: WatchlistEntry[] }>(
      `/api/watchlist/groups/${encodeURIComponent(groupId)}/members/${encodeURIComponent(symbol)}`,
      { method: 'DELETE' },
    ),
  watchlistImportImage: (file: File, signal?: AbortSignal, quiet = false) => {
    const fd = new FormData()
    fd.append('file', file)
    return request<WatchlistImportResult>('/api/watchlist/import-image', {
      method: 'POST',
      body: fd,
      signal,
      quiet,
    })
  },
  watchlistImportCsv: (file: File, signal?: AbortSignal, quiet = false) => {
    const fd = new FormData()
    fd.append('file', file)
    return request<WatchlistImportResult>('/api/watchlist/import-csv', {
      method: 'POST',
      body: fd,
      signal,
      quiet,
    })
  },
  watchlistImportCodes: (text: string, signal?: AbortSignal) =>
    request<WatchlistImportResult>('/api/watchlist/import-codes', {
      method: 'POST',
      body: JSON.stringify({ text }),
      signal,
    }),
  watchlistRemove: (symbol: string) =>
    request<{ symbols: WatchlistEntry[] }>(
      `/api/watchlist/${encodeURIComponent(symbol)}`,
      { method: 'DELETE' },
    ),
  watchlistRemoveBatch: (symbols: string[]) =>
    request<{ symbols: WatchlistEntry[]; removed: number }>(
      '/api/watchlist/batch-remove',
      { method: 'POST', body: JSON.stringify({ symbols }) },
    ),
  watchlistMoveToTop: (symbol: string) =>
    request<{ symbols: WatchlistEntry[] }>(
      `/api/watchlist/${encodeURIComponent(symbol)}/top`,
      { method: 'POST' },
    ),
  watchlistQuotes: () => request<{ quotes: Quote[] }>('/api/watchlist/quotes'),
  watchlistEnriched: (extColumns?: string) =>
    request<{
      rows: any[]
      as_of: string | null
      elapsed_ms: number
      /** 按资产类型的行情日期 (ISO); 缺失 (旧后端) 时前端按不新鲜处理 */
      dates?: { stock: string | null; etf: string | null; index: string | null }
    }>(
      extColumns
        ? `/api/watchlist/enriched?ext_columns=${encodeURIComponent(extColumns)}`
        : '/api/watchlist/enriched',
    ),

  // timeframe='all' 时不传参数 → 后端不过滤周期, 返回日线+分钟合并列表
  screenerStrategies: async (assetType?: 'stock' | 'etf' | 'index', timeframe: '1d' | '1m' | 'all' = '1d') => {
    const data = await request<{ strategies: StrategyDetail[]; load_errors?: StrategyLoadError[] }>(
      `/api/strategies?${assetType ? `asset_type=${assetType}&` : ''}${timeframe !== 'all' ? `timeframe=${timeframe}` : ''}`,
    )
    return { presets: data.strategies, load_errors: data.load_errors }
  },
  screenerRunPreset: (strategy_id: string, pool?: string[], asOf?: string, extColumns?: string, assetType: 'stock' | 'etf' = 'stock', timeframe: '1d' | '1m' = '1d') =>
    request<ScreenerResult>('/api/screener/run_preset', {
      method: 'POST',
      timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS,
      body: JSON.stringify({ strategy_id, pool, as_of: asOf ?? null, ext_columns: extColumns || null, asset_type: assetType, timeframe }),
    }),
  screenerVerifyEarningsGap: (asOf?: string, pool?: string[]) =>
    request<{ job_id: string; reused: boolean }>('/api/screener/earnings-gap/verify', {
      method: 'POST',
      body: JSON.stringify({ as_of: asOf ?? null, ...(pool ? { pool } : {}) }),
    }),
  screenerRunAll: (asOf?: string, strategyIds?: string[], assetType: 'stock' | 'etf' = 'stock', timeframe: '1d' | '1m' = '1d') =>
    request<ScreenerRunAllSummary>(
      '/api/screener/run_all', {
        method: 'POST',
        timeoutMs: timeframe === '1d' ? DEFAULT_REQUEST_TIMEOUT_MS : COMPUTE_REQUEST_TIMEOUT_MS,
        body: JSON.stringify({ as_of: asOf ?? null, strategy_ids: strategyIds ?? null, asset_type: assetType, timeframe, summary_only: true, background: timeframe === '1d' }),
      },
    ),
  screenerTasks: (assetType: 'stock' | 'etf', asOf?: string) =>
    request<ScreenerTasksSummary>(`/api/screener/tasks?asset_type=${assetType}${asOf ? `&as_of=${asOf}` : ''}`, { quiet: true }),
  screenerSubmitTask: (strategyId: string, assetType: 'stock' | 'etf', asOf?: string) =>
    request<{ task: ScreenerTaskStatus | null; notice: string | null }>(`/api/screener/tasks/${encodeURIComponent(strategyId)}`, {
      method: 'POST', body: JSON.stringify({ asset_type: assetType, as_of: asOf || null }), quiet: true,
    }),
  screenerSnapshot: (strategyId: string, assetType: 'stock' | 'etf', asOf?: string, extColumns?: string) =>
    request<ScreenerCachedResult>(`/api/screener/cached-result/${encodeURIComponent(strategyId)}?${new URLSearchParams({ manual: 'true', asset_type: assetType, ...(asOf ? { as_of: asOf } : {}), ...(extColumns ? { ext_columns: extColumns } : {}) })}`),
  screenerSnapshots: (assetType: 'stock' | 'etf', asOf?: string, extColumns?: string) =>
    request<{ as_of: string | null; results: Record<string, { total: number; as_of: string; rows: any[] }>; today_ever_rows?: Record<string, Record<string, any>> }>(`/api/screener/cached?${new URLSearchParams({ manual: 'true', asset_type: assetType, ...(asOf ? { as_of: asOf } : {}), ...(extColumns ? { ext_columns: extColumns } : {}) })}`),
  screenerCachedSummary: () =>
    request<ScreenerCachedSummary>('/api/screener/cached-summary'),
  screenerRunStatus: (runId: string) =>
    request<ScreenerRunStatus>(`/api/screener/run-status/${encodeURIComponent(runId)}`, { quiet: true }),
  screenerCancelRun: (runId: string) =>
    request<ScreenerRunStatus>(`/api/screener/run-status/${encodeURIComponent(runId)}`, { method: 'DELETE' }),
  screenerCachedResult: (strategyId: string, extColumns?: string) =>
    request<ScreenerCachedResult>(
      extColumns
        ? `/api/screener/cached-result/${encodeURIComponent(strategyId)}?ext_columns=${encodeURIComponent(extColumns)}`
        : `/api/screener/cached-result/${encodeURIComponent(strategyId)}`,
    ),
  screenerCached: (extColumns?: string) =>
    request<{ as_of: string | null; results: Record<string, { total: number; as_of: string; rows: any[] }>; today_ever_matched: Record<string, string[]> | null; today_ever_rows: Record<string, Record<string, any>> | null; updated_at: number | null }>(
      extColumns
        ? `/api/screener/cached?ext_columns=${encodeURIComponent(extColumns)}`
        : '/api/screener/cached',
    ),
  marketSnapshot: () =>
    request<{ as_of: string | null; rows: MarketSnapshotRow[] }>('/api/screener/market-snapshot'),
  etfReference: (asOf?: string) => request<EtfReference>(`/api/index/etf-reference${asOf ? `?as_of=${encodeURIComponent(asOf)}` : ''}`),
  syncEtfReference: () => request<{ job_id: string; reused: boolean }>('/api/index/etf-reference/sync', { method: 'POST' }),
  etfFlow: (date?: string, window = 60) => request<EtfFlowBoard>(`/api/etf-flow?window=${window}${date ? `&trade_date=${encodeURIComponent(date)}` : ''}`),
  syncEtfFlow: (days = 22, fullHistory = false) => request<{ job_id: string; reused: boolean }>(`/api/etf-flow/sync?days=${days}&full_history=${fullHistory}`, { method: 'POST' }),
  overviewMarket: (asOf?: string) => request<OverviewMarket>(`/api/overview/market${asOf ? `?as_of=${asOf}` : ''}`),

  // 概念涨幅轮动矩阵: 每列(日期)各自把所有概念按当天涨幅从高到低排序
  rpsRotation: (days: number, kind?: 'concept' | 'industry', level?: number) =>
    request<RpsRotationData>(`/api/rps/rotation?days=${days}${kind ? `&kind=${kind}` : ''}${level ? `&level=${level}` : ''}`),

  // 市场环境(Regime)
  regimeHistory: (start?: string, end?: string, limit?: number) => {
    const params = new URLSearchParams()
    if (start) params.set('start', start)
    if (end) params.set('end', end)
    if (limit) params.set('limit', String(limit))
    const qs = params.toString()
    return request<RegimeHistory>(`/api/regime/history${qs ? `?${qs}` : ''}`)
  },
  regimeObservations: (date: string) => request<{ sentiment: SentimentObservations | null }>(`/api/regime/observations?date=${encodeURIComponent(date)}`),
  regimeLatest: () => request<{ row: RegimeRow | null }>('/api/regime/latest'),
  regimeStates: (days = 60) => request<RegimeStates>(`/api/regime/states?days=${days}`),
  regimeCoverage: () => request<RegimeCoverage>('/api/regime/coverage'),
  regimeRecompute: (start?: string, end?: string) => {
    const params = new URLSearchParams()
    if (start) params.set('start', start)
    if (end) params.set('end', end)
    const qs = params.toString()
    // 补算需扫 enriched 全市场数据, 大区间耗时超过默认超时, 放宽到 5 分钟
    return request<{ ok: boolean; computed: number; phase_days?: number; mainline_rows?: number }>(`/api/regime/recompute${qs ? `?${qs}` : ''}`, { method: 'POST', timeoutMs: 300_000 })
  },
  regimePhases: (start?: string, end?: string) => {
    const params = new URLSearchParams()
    if (start) params.set('start', start)
    if (end) params.set('end', end)
    const qs = params.toString()
    return request<PhaseSegments>(`/api/regime/phases${qs ? `?${qs}` : ''}`)
  },
  regimeMainline: (start?: string, end?: string, top = 10, kind: 'concept' | 'industry' = 'concept') => {
    const params = new URLSearchParams({ top: String(top), kind })
    if (start) params.set('start', start)
    if (end) params.set('end', end)
    return request<MainlineResult>(`/api/regime/mainline?${params.toString()}`)
  },
  regimeMainlineRecompute: () =>
    request<{ ok: boolean; rows: number }>('/api/regime/mainline/recompute', { method: 'POST' }),
  mainlineFilterUpdate: (payload: { min_members?: number; max_members?: number; blacklist?: string[]; exclude_st?: boolean }) =>
    request<MainlineFilter>('/api/settings/preferences/mainline-filter', {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),

  strengthLadder: (asOf?: string) => request<StrengthLadderResult>(
    `/api/screener/strength-ladder${asOf ? `?as_of=${encodeURIComponent(asOf)}` : ''}`,
  ),

  limitLadder: (asOf?: string, extColumns?: string, direction?: 'up' | 'down') => {
    const params = new URLSearchParams()
    if (asOf) params.set('as_of', asOf)
    if (extColumns) params.set('ext_columns', extColumns)
    if (direction === 'down') params.set('direction', 'down')
    const qs = params.toString()
    return request<LimitLadderResult>(
      `/api/screener/limit-ladder${qs ? `?${qs}` : ''}`,
    )
  },

  highBoardEmotion: (asOf?: string) => request<HighBoardEmotionResult>(
    `/api/screener/high-board-emotion${asOf ? `?as_of=${encodeURIComponent(asOf)}` : ''}`,
  ),

  regulatoryStance: (asOf?: string) => request<RegulatoryStanceResult>(
    `/api/screener/regulatory-stance${asOf ? `?as_of=${encodeURIComponent(asOf)}` : ''}`,
  ),

  factorColumns: () => request<{ columns: FactorColumn[] }>('/api/screener/scoring-columns'),
  // ===== 板块切换 (盘中轮动) =====
  sectorRotation: (params: { kind: 'concept' | 'industry'; flow?: string; top?: number; bucket?: number; seriesNames?: string[]; autoRows?: number; excludeSectors?: string[]; sortBy?: 'activity' | 'score' | 'pct' | 'rank_change' | 'momentum' | 'flow' }) => {
    const query = new URLSearchParams({ kind: params.kind })
    if (params.flow) query.set('flow', params.flow)
    if (params.top != null) query.set('top', String(params.top))
    if (params.bucket != null) query.set('bucket', String(params.bucket))
    if (params.seriesNames?.length) query.set('series_names', JSON.stringify(params.seriesNames))
    // autoRows/excludeSectors/sortBy 仅自动模式生效; excludeSectors 传空数组 = 清空名称过滤
    if (params.autoRows != null) query.set('auto_rows', String(params.autoRows))
    if (params.excludeSectors != null) query.set('exclude_sectors', JSON.stringify(params.excludeSectors))
    if (params.sortBy) query.set('sort_by', params.sortBy)
    return request<SectorRotation>(`/api/sector-rotation?${query}`)
  },

  dimensionIntraday: (id: string, opts: { field: string; value: string; date?: string }) => {
    const qs = new URLSearchParams({ field: opts.field, value: opts.value })
    if (opts.date) qs.set('date', opts.date)
    return request<DimensionIntradayResult>(`/api/ext-data/${encodeURIComponent(id)}/dimension-intraday?${qs.toString()}`)
  },
}
