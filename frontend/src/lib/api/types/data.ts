// ===== Pipeline =====
export type PipelineTaskStatus = 'pending' | 'running' | 'succeeded' | 'failed' | 'skipped' | 'cancelled'
export interface PipelineTask {
  id?: string
  label?: string
  status: PipelineTaskStatus
  progress?: number
  started_at?: string | null
  finished_at?: string | null
  last_progress_at?: string | null
  duration_s?: number | null
  message?: string | null
  error?: string | null
}

export interface IndexMinuteGap {
  symbol: string
  date: string
  reason: string
}

export interface IndexMinuteResult {
  status: 'complete' | 'partial' | 'skipped' | 'error' | string
  as_of?: string
  days?: string[]
  expected_pairs: number
  initially_complete: number
  repaired_pairs: number
  still_missing: number
  timed_out: boolean
  gaps: IndexMinuteGap[]
  /** 跳过原因，或核验/部分补采出现中途异常时的错误摘要 */
  reason?: string | null
}

export interface PipelineJob {
  id: string
  request_key?: string | null
  status: 'pending' | 'running' | 'succeeded' | 'failed'
  stage: string
  progress: number          // 0-100 整体进度
  stage_pct: number         // 0-100 当前阶段内进度
  log: { ts: string; stage: string; msg: string }[]
  started_at: string | null
  finished_at: string | null
  duration_s: number | null
  last_progress_at?: string | null
  /** 独立子任务状态，可同时有多个运行中任务；历史记录可能没有此字段。 */
  tasks?: Record<string, PipelineTask>
  stage_timings?: Record<string, number>
  outcome?: 'succeeded' | 'failed' | 'cancelled' | null
  result: {
    days?: number
    unavailable?: Record<string, string>
    warmup_unavailable?: Record<string, string>
    universe_size?: number
    daily_days?: number
    adj_factor_symbols?: number
    /** 独立除权因子同步: 本轮写入/合并的因子行数 */
    adj_written?: number
    enriched_days?: number
    index_count?: number
    index_daily_rows?: number
    index_minute?: IndexMinuteResult | null
    minute_rows?: number
    /** 单标的、指定日期的分钟补采行数。 */
    rows?: number
    skipped_stages?: string[]
    history_completion?: {
      start_date: string
      end_date: string
      today_deferred: boolean
      daily_rows: number
      factor_rows: number
      unverified_days: number
      unverified_rows: number
    }
    analysis?: {
      as_of: string
      is_complete_day: boolean
      radar_ready: boolean
      radar_history_min: number
      radar_history_max: number
    }
  } | null
  error: string | null
}

export type PipelineJobSummary = Omit<PipelineJob, 'log'>

// ===== Data status =====
export type IntegrityAsset = 'stock' | 'etf' | 'index'
export type DailyDataRevisions = Partial<Record<IntegrityAsset, string>>

export interface IntegrityReport {
  version: 1
  id: string
  checked_at: string
  start_date: string
  end_date: string
  lookback_days: number
  asset_types: IntegrityAsset[]
  status: 'clean' | 'issues' | 'uncertain' | 'empty'
  repairable_count: number
  uncertain_count: number
  no_data_assets: IntegrityAsset[]
  backup_dir?: string
  repair_error?: string
  data_revisions?: DailyDataRevisions
  issues: {
    asset_type: IntegrityAsset
    asset_label: string
    date: string
    kind: string
    kind_label: string
    reason: string
    repairable: boolean
    symbols: string[]
    symbol_count: number
  }[]
}

interface TableStats {
  rows: number
  earliest_date: string | null
  latest_date: string | null
  symbols_covered: number
  trading_days: number
}

interface InstrumentsStats {
  rows: number
  symbols_covered: number
  latest_as_of: string | null
  named: number
}

export interface DataStatus {
  daily: TableStats | null
  enriched: TableStats | null
  index_daily: TableStats | null
  index_enriched: TableStats | null
  index_instruments: InstrumentsStats | null
  etf_daily: TableStats | null
  etf_enriched: TableStats | null
  etf_instruments: InstrumentsStats | null
  minute: TableStats | null
  adj_factor: TableStats | null
  instruments: InstrumentsStats | null
  financials: { rows: number; tables: Record<string, { rows: number; symbols: number }> } | null
  storage: {
    daily_files: number
    daily_size_mb: number
    enriched_files: number
    enriched_size_mb: number
    index_daily_files?: number
    index_daily_size_mb?: number
    index_enriched_files?: number
    index_enriched_size_mb?: number
    index_instruments_files?: number
    index_instruments_size_mb?: number
    etf_daily_files?: number
    etf_daily_size_mb?: number
    etf_enriched_files?: number
    etf_enriched_size_mb?: number
    etf_instruments_files?: number
    etf_instruments_size_mb?: number
    etf_adj_factor_files?: number
    etf_adj_factor_size_mb?: number
    minute_files: number
    minute_size_mb: number
    adj_factor_files: number
    adj_factor_size_mb: number
    instruments_files: number
    instruments_size_mb: number
    financials_files?: number
    financials_size_mb?: number
    ext_data_files?: number
    ext_data_size_mb?: number
    total_size_mb: number
  }
  next_pipeline_run: string | null
  next_instruments_run: string | null
  last_pipeline_run: string | null
  last_instruments_run: string | null
  checked_at: string
  indicators_ready?: boolean
}

export interface EnrichedField {
  name: string
  type: string
  desc: string
}

// ===== 扩展数据 =====
export interface ExtDataField {
  name: string
  dtype: string
  label: string
}

/** 拉取接口鉴权方式; Key 本体存 secrets_store, 不出现在配置里 */
export interface ExtPullAuth {
  type: 'none' | 'bearer' | 'header' | 'query'
  header?: string
  param?: string
}

export interface PullConfig {
  url: string
  method: string
  headers?: Record<string, string>
  body?: string | null
  response_path: string
  field_map?: Record<string, string>
  schedule_minutes: number
  schedule_time?: string | null
  schedule_period?: 'daily' | 'weekly' | 'monthly'
  schedule_day?: number
  schedule_trading_only?: boolean
  enabled: boolean
  last_run?: string | null
  last_status?: string | null
  last_message?: string | null
  last_rows?: number | null
  next_run?: string | null
  time_window_start?: string | null
  time_window_end?: string | null
  /** 接口按日查询的参数名 (如 "date"): 配置后支持历史回补 */
  date_param?: string | null
  /** 日期参数值的格式: iso=YYYY-MM-DD / compact=YYYYMMDD / ts_s=unix秒 / ts_ms=unix毫秒 (该交易日北京 00:00) */
  date_format?: string
  /** 日内序列表时间列名 (如 "ts"): 配置后同 symbol 允许多行 (按 symbol+时间列去重), 用于集合竞价等多盘数据 */
  time_field?: string | null
  since_param?: string | null
  granularity?: 'auto' | 'intraday' | 'daily'
  auth?: ExtPullAuth | null
  /** 单次拉取请求超时 (秒), 默认 30 */
  timeout_seconds?: number
  /** 分页协议 (仅 GET): 页码参数名 (如 "page"), 配置后按页循环拉取 */
  page_param?: string | null
  /** 每页条数参数名 (如 "pageSize"), 配合 page_size 一起发送 */
  page_size_param?: string | null
  /** 每页条数值 (>0 且配置 page_size_param 才发送); 也用于短页判停 */
  page_size?: number
  /** 起始页码 (有的接口从 0 计数), 默认 1 */
  page_start?: number
  /** 分页安全上限, 默认 20 (防接口永远返回数据拖死循环) */
  max_pages?: number
}

export interface ExtDataBackfillResult {
  status: string
  total_days: number
  fetched: number
  skipped_existing: number
  empty: number
  failed: { date: string; reason: string }[]
  rows_written: number
}

export interface ExtDataDetectUrlRequest {
  url: string
  method?: string
  headers?: Record<string, string>
  body?: string
  response_path?: string
  field_map?: Record<string, string>
  /** 探测超时 (秒), 默认 30 */
  timeout_seconds?: number
}

export interface ExtDataDetectUrlResult {
  status: string
  total_rows: number
  response_path: string
  response_path_candidates: string[]
  fields: ExtDataField[]
  symbol_candidates: string[]
  code_candidates: string[]
  preview: Record<string, unknown>[]
}

export interface ExtDataConfig {
  id: string
  label: string
  mode: 'snapshot' | 'timeseries'
  fields: ExtDataField[]
  description?: string
  symbol_map?: Record<string, string>
  code_map?: Record<string, string>
  created_at: string
  updated_at: string
  latest_sync_date?: string | null
  date_range?: string[] | null
  pull?: PullConfig | null
}

export interface ExtDataConfigPreview {
  id: string
  label: string
  mode: 'snapshot' | 'timeseries'
  fields: ExtDataField[]
  field_count: number
  conflict: boolean
  requires_key: boolean
  has_pull: boolean
  pull_url?: string | null
  pull_method?: string | null
  warnings: string[]
}

export interface ExtDataRowsResult {
  id: string
  label: string
  mode: 'snapshot' | 'timeseries'
  date: string | null
  total: number
  limit: number
  fields: ExtDataField[]
  rows: Record<string, any>[]
}

export interface DimensionMembersResult {
  id: string
  label: string
  date: string | null
  field: string
  value: string
  total: number
  limit: number
  rows: Record<string, any>[]
}

export interface DimensionIntradayPoint {
  time: string
  sector: number | null
  market: number | null
}

export interface DimensionIntradayResult {
  status: 'ok' | 'no_data' | 'empty'
  reason?: string | null
  date?: string | null
  basis?: 'prev_close' | 'first_close' | 'mixed' | null
  member_count?: number
  members_with_minute?: number
  points: DimensionIntradayPoint[]
}

export interface AnalysisColumn {
  field: string
  label?: string
  type?: 'string' | 'number' | 'percent' | 'amount' | 'date'
  width?: number | null
  sortable?: boolean
  precision?: number | null
  format?: string | null
  aggregate?: 'count' | 'avg' | 'sum' | 'min' | 'max' | null
  visible?: boolean
}

export interface AnalysisMenu {
  id: string
  label: string
  icon: string
  data_source: string
  template: 'dimension_rank' | 'ranking' | 'table'
  dimension_field?: string | null
  rank_field?: string | null
  group_columns: AnalysisColumn[]
  detail_columns: AnalysisColumn[]
  default_sort?: { field: string; order: 'asc' | 'desc' } | null
  visible: boolean
  order: number
  created_at?: string | null
  updated_at?: string | null
  builtin?: boolean
}
