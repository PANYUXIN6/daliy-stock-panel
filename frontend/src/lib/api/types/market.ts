// ===== Capabilities =====
export interface CapabilityLimits {
  rpm: number | null
  batch: number | null
  subscribe: number | null
}

export interface CapabilitiesResponse {
  label: string
  capabilities: Record<string, CapabilityLimits>
}
// ===== Kline =====
export interface MinuteKlineRow {
  datetime: string
  /** 分钟开盘价; 数据源未提供时为 null */
  open: number | null
  high: number
  low: number
  close: number
  volume: number
  amount: number | null
}

export interface MinuteKlineSession {
  date: string
  prev_close: number | null
  rows: MinuteKlineRow[]
}

export interface PriceLimitInfo {
  rate: number
  limit_up: number | null
  limit_down: number | null
  /** 注册制新股上市初期无涨跌幅窗口内为 true: 不画涨跌停带, y 轴按实际数据自适应 */
  no_limit?: boolean
  source: 'rule' | 'instrument'
}

export interface KlineRow {
  symbol?: string
  date: string
  open: number
  high: number
  low: number
  close: number
  volume?: number
  change_pct?: number
  ma5?: number | null
  ma20?: number | null
  ma60?: number | null
  bull_bear_line?: number | null
  macd_dif?: number | null
  macd_dea?: number | null
  macd_hist?: number | null
  rsi_14?: number | null
  vol_ratio_5d?: number | null
  /** 周期是否已经收盘；未完成K线仅展示，不参与箱体确认。 */
  is_complete?: boolean
  [key: string]: any
}

export interface PriceGap {
  date: string
  direction: 'up' | 'down'
  lower: number
  upper: number
  original_lower: number
  original_upper: number
}

export interface PriceGapsResponse {
  symbol: string
  status: 'ready' | 'no_prices'
  history_start: string | null
  as_of: string | null
  gaps: PriceGap[]
}

export type KlinePeriod = 'daily' | 'weekly' | 'monthly'

export interface BoxActivity {
  state: 'active' | 'weakening' | 'historical'
  state_change_date: string
  as_of: string
  upper_age_bars: number | null
  lower_age_bars: number | null
  roundtrip_age_bars: number | null
  last_roundtrip_confirmed_date: string | null
  reasons: string[]
}

export interface BoxActiveSegment {
  id: string
  start_date: string
  /** 最后一根可填充K；null仅表示该段在识别截止时仍开放。 */
  end_date: string | null
  start_reason: 'first_active' | 'reactivated' | 'returned'
  end_reason: 'activity_downgraded' | 'breakout_pending' | 'breakout' | 'data_interrupted' | null
  end_event_date: string | null
  duration_bars?: number
}

export interface BoxOscillation {
  id: string
  period: KlinePeriod
  level: 'short' | 'medium' | 'long'
  lower: number
  upper: number
  /** 支撑、压力的允许触碰区域；旧响应可能未提供。 */
  lower_zone?: [number, number]
  upper_zone?: [number, number]
  width: number
  /** 百分数值，例如 5 表示 5%。 */
  width_pct: number
  start_date: string
  end_date: string
  observed_until: string
  confirmed_date: string | null
  duration_bars: number
  /** 缺字段的旧响应不能据此推断当前活跃。候选为null。 */
  activity?: BoxActivity | null
  active_segments?: BoxActiveSegment[]
  thresholds?: {
    atr: number | null
    atr_date: string | null
    fallback_reason: 'atr_warmup_insufficient' | null
    touch_tolerance: number
    release_distance: number
    breakout_margin: number
  }
  status: 'candidate' | 'confirmed' | 'broken' | 'invalidated'
  upper_touches: { date: string; price: number; confirmed_date: string | null }[]
  lower_touches: { date: string; price: number; confirmed_date: string | null }[]
  missing_conditions: string[]
  parent_id: string | null
  /** 同范围的新震荡关联此前已结束的箱体；不会复用其触点。 */
  previous_box_id?: string | null
  breakout: {
    status: 'none' | 'pending' | 'confirmed' | 'returned'
    direction: 'up' | 'down' | null
    first_date: string | null
    confirmed_date: string | null
  }
  events: { type: 'breakout_pending' | 'breakout_confirmed' | 'returned'; date: string; direction: 'up' | 'down' }[]
  /** 突破后的区域回访，与原箱体的形成触点和回箱事件分开记录。 */
  revisits?: { kind: 'touch' | 'entered'; date: string; boundary: 'upper' | 'lower' }[]
}

export interface BoxOscillationResponse {
  symbol: string
  asset_type: 'stock' | 'etf' | 'index'
  period: KlinePeriod
  status: 'ready' | 'no_prices' | 'insufficient_data'
  history_start: string | null
  as_of: string | null
  as_of_close?: number | null
  rows: KlineRow[]
  boxes: BoxOscillation[]
  /** 截至最新完成收盘、满足主图门槛的活跃箱体，按展示优先级排列。 */
  active_box_ids?: string[]
  diagnostics: string[]
  config: {
    pivot_window: number
    min_bars: number
    min_display_bars?: number
    medium_bars: number
    long_bars: number
    touch_tolerance_ratio: number
    release_distance_ratio?: number
    dedup_tolerance_ratio?: number
    fine_pivot_window?: number | null
    min_width_retention_ratio?: number
    breakout_margin_ratio: number
    breakout_closes: number
    activity_short_bars?: number
    activity_long_bars?: number
    touch_atr_cap?: number
    release_atr_cap?: number
    breakout_atr_cap?: number
  }
}

export interface EarningsBreakoutResponse {
  symbol: string
  source: string
  status: 'ready' | 'no_versions' | 'data_insufficient' | 'no_calendar' | 'no_prices' | 'unsupported'
  reports: number
  eligible_reports: number
  events: { date: string; period_end: string; available_date: string; observed_at: string;
    comparison_observed_at: string; availability_basis: string; net_income: number; net_income_yoy: number }[]
  markers: { date: string; icon: 9 | 42; event_date: string }[]
}

export interface KlineDailyResponse {
  symbol: string
  asset_type?: 'stock' | 'etf' | 'index'
  name?: string
  stock_info?: { name?: string; asset_type?: 'stock' | 'etf' | 'index'; total_shares?: number; float_shares?: number; ext?: Record<string, unknown> }
  rows: KlineRow[]
  source?: string
}

export interface KlineDailyLatestResponse {
  symbol: string
  row: KlineRow | null
  source: 'live' | 'none'
}

// ===== Watchlist =====
export interface WatchlistEntry {
  symbol: string
  added_at: string
  note?: string
  name?: string | null
  /** 所属分组 id 列表 (同一标的可属于多个分组; 空数组=未分组) */
  group_ids?: string[]
}

export type WatchlistGroupColor =
  | 'sky'
  | 'blue'
  | 'indigo'
  | 'violet'
  | 'fuchsia'
  | 'rose'
  | 'orange'
  | 'amber'
  | 'lime'
  | 'emerald'
  | 'teal'
  | 'cyan'

export interface WatchlistGroup {
  id: string
  name: string
  color: WatchlistGroupColor
}

export interface WatchlistImportCandidate {
  code: string
  symbol: string | null
  name: string | null
  matched: boolean
  already_in_watchlist: boolean
}

export interface WatchlistImportResult {
  provider: string
  codes: string[]
  candidates: WatchlistImportCandidate[]
  matched_count: number
  unmatched_count: number
}

export interface Quote {
  symbol: string
  price?: number
  pct?: number
  close?: number
  change_pct?: number
  [key: string]: any
}

export interface IndexInstrument {
  symbol: string
  name?: string | null
  code?: string | null
  asset_type?: 'index'
  [key: string]: any
}

export interface IndexQuote {
  symbol: string
  name?: string | null
  last_price?: number | null
  close?: number | null
  prev_close?: number | null
  change_pct?: number | null
  change_amount?: number | null
  open?: number | null
  high?: number | null
  low?: number | null
  volume?: number | null
  amount?: number | null
  timestamp?: number | null
  [key: string]: any
}

// ===== Screener =====
export interface ScreenerStrategy {
  id: string
  name: string
  description: string
  source?: string
  /** 支持的周期, 如 ['1d'] / ['1m'] (分钟策略) */
  timeframes?: string[]
  realtime_supported?: boolean
}

export interface StrategyLoadError {
  file: string
  error: string
}

export interface ScreenerResult {
  as_of: string
  strategy: string | null
  rows: any[]
  total: number
  elapsed_ms: number
  verification?: EarningsGapVerification
}

export interface EarningsGapCandidate extends Record<string, any> {
  symbol: string
  date: string
  name?: string | null
  verification_status: 'pending' | 'confirmed' | 'excluded'
  verification_reason: string
}

export interface EarningsGapVerificationSummary {
  status: 'not_checked' | 'running' | 'completed' | 'failed'
  job_id?: string | null
  candidate_count: number
  confirmed_count: number
  pending_count: number
  excluded_count: number
  checked_at?: string | null
}

export interface EarningsGapVerification extends EarningsGapVerificationSummary {
  candidates: EarningsGapCandidate[]
}

export interface ScreenerResultSummary {
  total: number
  as_of: string
  /** 渐进式 run_all 写入的计算时间戳 (Unix ms); 监控实时叠加等来源无此字段 */
  computed_at?: number | null
  verification?: EarningsGapVerificationSummary
}

export interface ScreenerCachedSummary {
  as_of: string | null
  results: Record<string, ScreenerResultSummary>
  today_ever_counts: Record<string, number>
  updated_at: number | null
}

export type ScreenerRunPhase = 'queued' | 'waiting' | 'running' | 'cancelling' | 'cancelled' | 'done'

/** 日线任务提交后立即返回；通过 run_id 查询计算状态。 */
export interface ScreenerRunAllSummary {
  phase?: ScreenerRunPhase
  run_id?: string
  as_of: string | null
  results: Record<string, ScreenerResultSummary>
  /** 尚未算完的策略 (后台继续, 逐个写入缓存) */
  pending?: string[]
  /** 全部算完时为 true */
  complete?: boolean
  /** 后台执行出错时的错误信息 (部分结果仍会返回) */
  error?: string | null
  errors?: Record<string, string>
  /** 本次执行起点 (Unix ms, 后端时钟), 用于判断缓存结果是否属于本轮 */
  started_at?: number | null
}

export interface ScreenerRunStatus {
  phase?: ScreenerRunPhase
  run_id: string
  results: Record<string, ScreenerResultSummary>
  pending: string[]
  errors: Record<string, string>
  error: string | null
  done: boolean
  started_at_ms: number
}

export interface ScreenerTaskStatus extends ScreenerRunStatus {
  metadata: { strategy_id: string; asset_type: 'stock' | 'etf'; timeframe: '1d' | '1m'; as_of: string }
}
export interface ScreenerTasksSummary extends ScreenerCachedSummary {
  tasks: Record<string, ScreenerTaskStatus>
}

export interface ScreenerCachedResult {
  result: ScreenerResult | null
  today_ever_rows: Record<string, any> | null
  strategy_ids_by_symbol: Record<string, string[]>
  updated_at: number | null
}

export interface MarketSnapshotRow {
  symbol: string
  name?: string | null
  close?: number | null
  change_pct?: number | null
  amount?: number | null
  volume?: number | null
  turnover_rate?: number | null
  vol_ratio_5d?: number | null
  total_shares?: number | null
  float_shares?: number | null
  market_cap?: number | null
  float_market_cap?: number | null
  consecutive_limit_ups?: number | null
  [key: string]: any
}

export interface OverviewDimensionRankItem {
  name: string
  count: number
  avg_pct: number
  up_count: number
  down_count: number
  amount: number
  /** 该维度组首个命中的扩展字段 "configId.field" (成分股弹窗直连; 无扩展源时缺失) */
  source_field?: string | null
  leader?: {
    symbol?: string | null
    name?: string | null
    change_pct?: number | null
  } | null
}

export interface SentimentObservation {
  key: string
  label: string
  group: 'breadth' | 'activity' | 'price' | 'speculation' | 'external'
  unit: string
  value: number | null
  denominator: number | null
  status: 'available' | 'unavailable'
  percentile_reason?: string | null
  missing_reason?: string | null
  percentile: number | null
  history_sample_count: number
  history_coverage: number
  change_5d: number | null
  extreme_streak: number
  extreme_side: 'low' | 'high' | null
}

export interface MarketCohortPerformance {
  value: number | null
  unit: string
  source_date: string | null
  as_of: string
  pool: number | null
  valid: number | null
  suspended: number | null
  missing: number | null
  limited: number | null
  complete: boolean
  usable: boolean
  missing_reason: string | null
  price_basis: string
  data_version: string | null
  rule_version: string
  formula: string
}

export interface MarketSentimentClassification {
  version: string
  as_of: string
  phase: string
  heat_level: 'low' | 'medium' | 'high' | 'unknown'
  quality_level: 'good' | 'divergent' | 'fragile' | 'unknown'
  sentiment_direction: 'improving' | 'deteriorating' | 'mixed' | 'unknown'
  sentiment_state: 'hot_fragile' | 'hot' | 'warm' | 'cold' | 'repair' | 'mixed' | 'unknown'
  direction_votes: { key: string; value: number | null; prior_mean: number | null; change: number | null; vote: number | null; prior_dates: string[] }[]
  evidence: {
    limit_up: number | null; broken_rate: number | null; seal_rate: number | null
    limit_down: number | null; ge2_count: number | null; promo_rate: number | null
    promo_pool: number | null; limit_up_amount: number | null
    previous_limit_up_premium: MarketCohortPerformance
    previous_broken_performance: MarketCohortPerformance
  }
  unknown_reasons: string[]
  universe: { exclude_st: boolean | null; method_version: string | null }
}

export interface SentimentObservations {
  version: string
  as_of: string
  universe: { exclude_st: boolean | null; suspension_rule: string }
  coverage: { sample_count: number | null; valid_change_count?: number | null; method_current: boolean; is_complete_day?: boolean; is_closed_day?: boolean; market_coverage_verified?: boolean; completeness_note?: string }
  observations: SentimentObservation[]
  context: string[]
  limitations: string[]
  classification?: MarketSentimentClassification
}

export interface SentimentRadarSnapshot {
  as_of: string
  axes: Pick<SentimentObservation, 'key' | 'label' | 'percentile'>[]
}

export interface OverviewMarket {
  sentiment?: SentimentObservations | null
  previous_sentiment_radar?: SentimentRadarSnapshot | null
  as_of: string | null
  quote_status: {
    enabled?: boolean
    running?: boolean
    quote_age_ms?: number | null
    is_trading_hours?: boolean
    [key: string]: any
  }
  indices: IndexQuote[]
  breadth: {
    total: number
    up: number
    down: number
    flat: number
    up_pct: number | null
    down_pct: number | null
    avg_pct?: number | null
    median_pct?: number | null
    strong_up?: number
    strong_down?: number
  }
  amount: { total: number | null; avg: number | null }
  boards: { board: string; count: number; up: number; down: number; up_pct: number; amount: number }[]
  limit: { limit_up: number; broken: number; failed: number; limit_down: number; max_boards: number; seal_rate?: number | null; tiers: { boards: number; count: number; stocks?: { symbol: string; name?: string; amount?: number }[] }[]; sealed_ready?: boolean; fake_up?: number; fake_down?: number }
  distribution: { label: string; count: number; pct: number }[]
  trend: { above_ma5: number; above_ma20: number; above_ma60: number; above_ma5_pct: number | null; above_ma20_pct: number | null; above_ma60_pct: number | null; new_high: number; new_low: number }
  activity: { avg_turnover: number; high_turnover: number; high_vol_ratio: number; vol_ratio: number }
  radar: { key: string; label: string; value: number | null }[]
  emotion: { score: number | null; label: string }
  top_gainers: MarketSnapshotRow[]
  top_losers: MarketSnapshotRow[]
  turnover_leaders: MarketSnapshotRow[]
  active_leaders: MarketSnapshotRow[]
  concept_rank: { leading: OverviewDimensionRankItem[]; lagging: OverviewDimensionRankItem[] }
  industry_rank: { leading: OverviewDimensionRankItem[]; lagging: OverviewDimensionRankItem[] }
}

// ===== 概念涨幅轮动矩阵 =====
// dates: 日期字符串列表(最新在最前); columns: {日期: [[概念名, 涨幅小数], ...]} 每列各自降序
export interface RpsRotationData {
  dates: string[]
  columns: Record<string, [string, number][]>
  concept_count: number
}

// ===== 市场环境(Regime) =====
export type RegimeState = 'unavailable' | 'strong' | 'lean_strong' | 'range' | 'lean_weak' | 'weak'

export interface RegimeRow {
  method_version?: string | null
  method_current?: boolean
  is_complete_day?: boolean | null
  sentiment?: SentimentObservations | null
  date: string
  state: RegimeState
  score: number | null
  limit_up: number
  limit_down: number
  broken_limit: number
  max_consecutive: number
  seal_rate: number | null
  up_count: number
  down_count: number
  up_ratio: number | null
  index_pct: number
  above_ma20_pct: number | null
  total_amount: number | null
  avg_turnover: number | null
  // 4 个子维度分(0-100, 重算后才有; 旧数据可能缺) — 综合分的加权来源
  avg_pct?: number
  median_pct?: number
  strong_up_pct?: number
  strong_down_pct?: number
  profit_score?: number | null
  speculation_score?: number | null
  resilience_score?: number | null
  trend_score?: number | null
  // 情绪周期阶段与梯队指标(重算后才有; 旧数据可能缺)
  phase?: MarketPhase | null
  first_board?: number | null
  ge2_count?: number | null
  ge3_count?: number | null
  ge5_count?: number | null
  ladder_completeness?: number | null
  promo_rate?: number | null
  promo_pool?: number | null
}

export interface RegimeHistory {
  rows: RegimeRow[]
  total: number
}

export interface RegimeStateItem {
  state: RegimeState
  label: string
  count: number
  pct: number
}

export interface RegimeStates {
  distribution: RegimeStateItem[]
  days: number
}

export interface RegimeCoverage {
  rows: number
  earliest_date: string | null
  latest_date: string | null
}

// ── 市场阶段(情绪周期) 与 主线 ──
export type MarketPhase = 'ice' | 'ignite' | 'rally' | 'climax' | 'ebb' | 'repair' | 'unclassified' | 'unknown'
export interface MainlineMemberStat {
  member: string
  top5_days: number
  score_sum: number
  max_boards: number
  leader_symbol: string
}

export interface PhaseSegment {
  phase: MarketPhase
  label: string
  start: string
  end: string
  days: number
  avg_height: number | null
  avg_first_board: number | null
  avg_ge2: number | null
  avg_promo: number | null
  avg_seal_rate: number | null
  top_mainlines: MainlineMemberStat[]
}

export interface PhaseSegments {
  segments: PhaseSegment[]
  total: number
}

export interface MainlineRow {
  date: string
  kind: string
  member: string
  limit_up_count: number
  ge2_count: number
  max_boards: number
  boards_sum: number
  rungs_filled: number
  leader_symbol: string
  score: number
  rank: number
}

export interface MainlineLeader {
  member: string
  top1_days: number
  avg_score: number
  max_boards: number
}

export interface MainlineFilter {
  min_members: number
  max_members: number
  blacklist: string[]
  exclude_st: boolean
}

export interface MainlineResult {
  rows: MainlineRow[]
  leaders: MainlineLeader[]
  membership_note: string
  filter: MainlineFilter
}
// ===== 趋势强度梯队 =====
export interface StrengthLadderStock {
  symbol: string
  name: string | null
  close: number
  change_pct: number | null
  momentum_20d: number
  vol_ratio_5d: number | null
  status: 'high' | 'volume' | 'momentum'
}

export interface StrengthLadderResult {
  as_of: string | null
  tiers: { level: number; minimum: number; maximum: number | null; count: number; stocks: StrengthLadderStock[] }[]
  total: number
  eligible: number
  /** 全市场有效价格中距离60日极值不超过0.5%的数量。 */
  counts: { near_high: number; near_low: number }
  warnings: string[]
}

// ===== Limit Ladder & High-Board Emotion =====
export interface AbnormalBadge {
  code: 'breakthrough' | 'tripped_severe' | 'dodge_severe' | 'dodge_same_dir' | 'dodge_ordinary' | 'next_day_warning' | 'halt_check' | string
  label: string
  tone?: 'danger' | 'warning' | 'accent' | 'info' | string
  cap_pct?: number | null
  trigger_price?: number | null
  binding_window?: string | null
}

export interface LadderAbnormalHeadroom {
  mode: 'today' | 'next_day' | string
  severe_cap_pct: number | null
  severe_trigger_price: number | null
  ordinary_cap_pct: number | null
  ordinary_trigger_price: number | null
  remaining_severe_from_last_pct: number | null
  remaining_ordinary_from_last_pct: number | null
  binding_window: string | null
  severe_reasons?: string[]
  limit_triggers_severe: boolean | null
  limit_triggers_ordinary: boolean | null
  same_dir_up: number | null
  same_dir_threshold: number | null
  key_monitoring?: {
    active: boolean
    triggered_on?: string | null
    monitoring_start?: string | null
    day_count?: number
    total_days?: number
  } | null
}

export interface AbnormalWindowMetric {
  value: number | null
  threshold: number
  closeness: number | null
  span?: number
  up?: number
  down?: number
  total?: number | null
}

export interface LimitLadderStock {
  symbol: string
  name?: string | null
  close?: number | null
  change_pct?: number | null
  boards?: number | null
  consecutive_limit_ups?: number | null
  consecutive_limit_downs?: number | null
  status?: 'limit_up' | 'broken' | 'failed' | 'limit_down' | 'recovery' | null
  /** 五档 sealed: real=真封板, fake=假涨停(已归炸板), pending=待确认, null=降级/无能力 */
  sealed_status?: 'real' | 'fake' | 'pending' | null
  /** 封单量(买一/卖一量), 仅真封板有值 */
  sealed_vol?: number | null
  /** 最终状态为涨跌停且当天开高低收四价相同 */
  is_one_word?: boolean
  /** 主驱动板块归因 */
  primary_sector?: string | null
  secondary_sectors?: string[]
  is_independent?: boolean
  industry_l2?: string | null
  primary_sector_stats?: {
    score: number
    peer_lu: number
    peer_ge2: number
    peer_strong: number
    member_count: number
  } | null
  /** 异动空间与博弈行为 */
  headroom?: LadderAbnormalHeadroom | null
  abnormal_badges?: AbnormalBadge[]
  abnormal_windows?: Record<string, AbnormalWindowMetric> | null
}

export interface LimitLadderTier {
  boards: number
  count: number
  stocks: LimitLadderStock[]
}

export interface LimitLadderResult {
  as_of: string
  tiers: LimitLadderTier[]
  /** 双方向涨跌停计数(修正后, 不论当前 direction) */
  counts?: { up: number; down: number }
  /** 双方向涨跌停原始计数(修正前, 供弹窗对比) */
  counts_raw?: { up: number; down: number }
  /** sealed 数据是否就绪(false→前端显示降级标识) */
  sealed_ready?: boolean
  /** sealed 数据 age(秒), null=盘后定版或无数据 */
  sealed_age?: number | null
  /** sealed 修正统计: real=真封板, fake=假涨停(归炸板), pending=待确认 */
  sealed_counts?: { real: number; fake: number; pending: number }
  /** 涨停侧 sealed 明细 */
  sealed_counts_up?: { real: number; fake: number; pending: number }
  /** 跌停侧 sealed 明细 */
  sealed_counts_down?: { real: number; fake: number; pending: number }
}

export interface HighBoardEmotionStock {
  symbol: string
  name: string | null
  board: '主板' | '创业板' | string
  close: number | null
  change_pct: number | null
  boards: number
  is_limit_up?: boolean
  tier: 'severe' | 'ordinary' | 'approaching'
  sub_reason: string
  triggered_rules?: string[]
  is_halted: boolean
  halt_info?: RegulatoryHaltCheck | null
  key_monitoring?: LadderAbnormalHeadroom['key_monitoring']
  high_risk_severe: boolean
  severe_closeness: number
  max_pos_closeness: number
  windows: Record<string, AbnormalWindowMetric>
  headroom: LadderAbnormalHeadroom | null
  abnormal_badges: AbnormalBadge[]
  primary_sector: string | null
  secondary_sectors: string[]
  is_independent: boolean
  industry_l2: string | null
}

export interface HighBoardEmotionGroup {
  id: 'severe' | 'ordinary' | 'approaching'
  label: string
  subtitle: string
  count: number
  stocks: HighBoardEmotionStock[]
}

export interface HighBoardEmotionResult {
  as_of: string | null
  is_intraday_estimate: boolean
  counts: { severe: number; ordinary: number; approaching: number; total: number }
  groups: HighBoardEmotionGroup[]
}

export interface RegulatoryHaltCheck {
  symbol: string
  name: string | null
  halt_date: string
  pre_halt_date: string
  kind: 'untriggered_halt' | 'immediate_severe_halt' | string
  pre_halt_boards: number
  pre_halt_10d_dev: number | null
  pre_halt_closeness: number | null
  announcement_tag: string | null
  announcement_title: string | null
  is_matter_halt: boolean
  is_active_halt: boolean
}

export interface RegulatorySevereEvent {
  symbol: string
  name: string | null
  trigger_date: string
  reasons: string[]
  trigger_boards: number
  t1_date: string | null
  t1_halted: boolean
  t1_open_pct: number | null
  t1_close_pct: number | null
  t1_limit_up: boolean
  t1_limit_down: boolean
}

export interface RegulatoryPatternSample {
  symbol: string
  name: string | null
  prev_date: string
  date: string
  prev_boards: number
  halted: boolean
  open_pct: number | null
  close_pct: number | null
  is_limit_up: boolean
  is_limit_down: boolean
}

export interface RegulatoryPatternSummary {
  pool_count: number
  valid_count: number
  avg_open_pct: number | null
  avg_close_pct: number | null
  big_loss_rate: number | null
  limit_down_count: number
  promo_count: number
  samples: RegulatoryPatternSample[]
}

export interface RegulatoryStanceResult {
  as_of: string
  window_days: number
  window_start: string | null
  window_end: string | null
  stance: 'tight' | 'neutral' | 'loose'
  stance_label: string
  insufficient_sample: boolean
  stance_summary: string
  stance_reasons: string[]
  emotion_signal: {
    code: 'ebbing_confirmed' | 'ebbing_warning' | 'space_breakthrough' | 'rule_arbitrage' | 'normal' | string
    label: string
    summary: string
    max_boards_today: number
    peak_boards_3d: number
  }
  halt_checks: RegulatoryHaltCheck[]
  severe_tolerance: {
    total_events: number
    with_t1_count: number
    not_halted_count: number
    halted_count: number
    t1_avg_close_pct: number | null
    t1_promo_count: number
    t1_positive_count: number
    t1_limit_down_count: number
    samples: RegulatorySevereEvent[]
  }
  pattern_premiums: {
    high_board_relay: RegulatoryPatternSummary
    dodge_abnormal: RegulatoryPatternSummary
    breakthrough: RegulatoryPatternSummary
  }
  recent_5d_dodge_limit_downs: RegulatoryPatternSample[]
}
export interface EtfReference {
  state: 'ready' | 'no_data'
  as_of: string | null
  checked_at: string | null
  update_failed: boolean
  failure_stage?: string | null
  rows: { date: string; ratio: number; etf_assets_yuan: number; float_cap_yuan: number }[]
}

export interface EtfFlowAggregate {
  net_flow_yuan: number | null
  available_flow_yuan: number | null
  covered: number
  expected: number
}
export interface EtfFlowDay extends EtfFlowAggregate {
  broad: EtfFlowAggregate
  date: string
  amount_yuan: number | null
  amount_covered: number
  index_close: number | null
  signal: boolean | null
  categories: Record<string, EtfFlowAggregate>
}
export interface EtfMinutePoint {
  time: string
  amount_yuan: number | null
  cumulative_yuan: number | null
  covered: number
  index_close: number | null
}
export interface EtfMinuteAverage {
  time: string
  amount_yuan: number | null
  cumulative_yuan: number | null
  samples: number
  cumulative_samples: number
}
export interface EtfMinuteProfile {
  date: string
  as_of: string | null
  amount_yuan: number | null
  covered: number
  expected: number
  complete: boolean
  points: EtfMinutePoint[]
  ranking: { symbol: string; name: string; category: string; amount_yuan: number | null;
    change_pct: number | null; weight: number | null; minutes: number; expected_minutes: number }[]
}
export interface EtfFlowBoard {
  state: 'ready' | 'no_data'
  selected_date: string
  calendar_through: string | null
  calendar_current: boolean
  dates: string[]
  updated_at: string | null
  status: { checked_at?: string; state?: 'ready' | 'partial' | 'failed'; errors?: string[]; flow_as_of?: string | null; target_date?: string }
  sources: { daily?: string; minute?: string; nav?: string; shares?: string }
  catalog_as_of: string | null
  funds: { symbol: string; name: string; category: string; list_date: string; classification: string }[]
  categories: string[]
  daily: EtfFlowDay[]
  coverage: { start: string | null; end: string | null; flow_days: number; daily_days: number;
    minute_days: number; minute_start: string | null; minute_end: string | null; comparison_days: number }
  history: {
    daily: { target_start: string; start: string | null; end: string | null; expected_days: number; amount_days: number;
      flow_days: number; flow_start: string | null; flow_end: string | null; broad_flow_days: number; missing_flow_dates: string[] }
    minute: { start: string | null; end: string | null; observed_days: number; complete_days: number; expected_days: number;
      complete_start: string | null; missing_dates: string[]; symbols: { symbol: string; start: string | null; end: string | null; days: number }[] }
  }
  intraday: EtfMinuteProfile
  previous: EtfMinuteProfile | null
  average: EtfMinuteAverage[]
  signal_average: EtfMinuteAverage[]
  normal_average: EtfMinuteAverage[]
  cases: EtfMinuteProfile[]
  threshold_yuan: number
}
// ===== 板块切换 (盘中轮动, 全量分钟聚合) =====
export interface SectorRotationPoint {
  time: string
  rotation: number
  /** 分钟覆盖不足、无法比较领涨梯队时为 false；rotation 保留 0 以兼容旧调用方。 */
  rotation_available?: boolean
  leader: string
  leader_pct: number | null
  market_pct: number | null
  /** 该桶上穿 0 轴 (转强) 的板块数 */
  cross_up?: number
  /** 该桶下穿 0 轴 (转弱) 的板块数 */
  cross_down?: number
}

/** 0 轴穿越事件 (涨跌切换): dir=up 转强 / down 转弱 */
export interface SectorCrossEvent {
  time: string
  name: string
  dir: 'up' | 'down'
  pct: number | null
}

export interface SectorRotationSector {
  name: string
  pct_now: number | null
  pct_prev: number | null
  rank_now: number | null
  rank_prev: number | null
  rank_change: number | null
  flow: number | null
  score: number | null
  n_members: number
  n_members_with_bars: number
}

export interface SectorRotation {
  status: 'ok' | 'no_data' | 'empty'
  reason?: string
  date?: string
  kind?: 'concept' | 'industry'
  basis?: string
  flow_field?: string | null
  flow_available?: boolean
  bucket_minutes?: number
  member_count?: number
  /** 内置属性板块排除名单 (供前端编辑器预填/恢复默认) */
  default_exclude_sectors?: string[]
  /** 自动活跃榜成员数上限 */
  max_auto_members?: number
  as_of?: string
  /** 分类、当日曾有行情、最新分钟桶有行情的板块数；不代表分钟历史完整。 */
  coverage?: {
    known_sectors: number
    day_sectors: number
    latest_sectors: number
  }
  timeline: SectorRotationPoint[]
  /** 0 轴穿越事件 (全市场板块, 最新在前, 封顶 120 条) */
  cross_events?: SectorCrossEvent[]
  sectors: SectorRotationSector[]
  /** 热度板块 × 分钟桶涨幅矩阵 (行序同 sectors, 供热力图按分钟轮动展示) */
  series?: {
    buckets: string[]
    /** 展示板块名 (活跃榜 TopN 或自定义监控清单, 涨幅走势线模式共用) */
    sectors: string[]
    /** matrix[行][列] = 该板块该桶涨幅; 无行情为 null */
    matrix: (number | null)[][]
  }
  /** 全部板块清单按活跃度降序 (近 30 分钟成分股成交额合计; 量额缺失为 null 排后; 永不剔除) */
  universe?: SectorRotationUniverseItem[]
}

export interface SectorRotationUniverseItem {
  name: string
  pct_now: number | null
  activity: number | null
  n_members: number
  n_members_with_bars: number
  /** 被自动活跃榜过滤 (排除名单/成员数超限); 仅影响自动选取, 仍可手动加入自定义 */
  excluded?: boolean
}
// ===== API surface =====
export type SectorReviewMode = 'event' | 'countertrend'
export interface SectorReviewParams {
  kind: 'industry' | 'concept'
  dimension_id: string
  level: number
  benchmark: string
  as_of?: string
  window?: number
  event_date?: string
  view_as_of?: string
}
export interface SectorReviewDimension {
  dimension_id: string; config_id: string; field: string; label: string
  kind: 'industry' | 'concept'; levels: number[]; mode: string
}
export interface SectorReviewAvailability {
  status: 'ready' | 'partial' | 'unavailable'
  default_date: string | null; latest_local_date: string | null
  calendar: { start: string; end: string; days: string[] } | null
  dimensions: SectorReviewDimension[]
  benchmarks: { symbol: string; name: string }[]
  etf: { status: string; reason: string }; warnings: string[]
}
export interface SectorReviewDownDays {
  wins: number; comparable_days: number; benchmark_down_days: number | null
  known_down_days: number; ratio: number | null; mean_excess: number | null
  complete: boolean; small_sample: boolean
}
export interface SectorReviewPeriod {
  sector_return: number | null; benchmark_return: number | null; relative_return: number | null
  classification: string; down_days: SectorReviewDownDays; return_days: number; required_days: number
}
export interface SectorReviewObservation {
  date: string | null; status: string; offset?: number
  day_return?: number | null; benchmark_return?: number | null; relative_return?: number | null
  median_return?: number | null; breadth_up?: number | null; breadth_diff?: number | null
  breadth_expanding?: number | null; amount?: number | null; amount_ratio?: number | null
  amount_share?: number | null; share_delta?: number | null
  members?: number; return_count?: number; amount_count?: number
  daily_classification?: string; strength?: boolean | null; same_day_up?: boolean | null
  amount_expansion?: boolean | null; sector_amount_expansion?: boolean | null; majority_up?: boolean | null
  daily_resonance_candidate?: boolean | null; daily_independent_strength?: boolean | null
  relative_lead?: boolean | null
  relative_return_delta?: number | null; breadth_up_delta?: number | null; amount_ratio_delta?: number | null
  core_up_count?: number | null; core_count?: number; core_amount_share?: number | null
}
export interface SectorReviewMemberObservation {
  date: string; price: number | null; day_return: number | null
  amount: number | null; amount_ratio: number | null; reason: string | null
}
export interface SectorReviewCore {
  symbol: string; name: string | null; formation_mean_amount: number
  observations: SectorReviewMemberObservation[]
}
export interface SectorReviewRow extends SectorReviewPeriod {
  sector_id: string; name: string; path: string
  original_members: number; formed_members: number; exclusions: Record<string, number>
  eligible_for_comparison: boolean; data_complete: boolean; missing_reasons: Record<string, number>
  member_up_ratio: number | null; member_median_return: number | null; member_return_count: number
  latest: SectorReviewObservation; observations: SectorReviewObservation[]; core_members: SectorReviewCore[]
  candidate?: boolean | null; earliest_observed_strength_date?: string | null; confirmed_first_strength_date?: string | null
  first_strength_offset?: number | null; strength_streak?: number | null; streak_complete?: boolean
  background?: Record<string, SectorReviewPeriod>; background_label?: string | null
}
export interface SectorReviewResult {
  status: 'ready' | 'partial' | 'unavailable'
  context: { mode: SectorReviewMode; kind: string; dimension_id: string | null; dimension_label?: string; level: number | null; benchmark: string; benchmark_name?: string; as_of: string | null; event_date: string | null; view_as_of: string | null; window: number | null; formation_date?: string; window_start?: string }
  rules_version: string; snapshot_id: string | null; membership_basis: string; calculation_basis: string
  membership_observed_at?: string; membership_fingerprint?: string; input_versions?: Record<string, string>; computed_at?: string
  rows: SectorReviewRow[]; warnings: string[]
  coverage: { total_sectors: number; evaluated_sectors: number; complete_sectors: number; original_market_members?: number; formed_market_members?: number; exchanges?: string[]; market_exclusions?: Record<string, number>; excluded_by_policy?: number }
  benchmark_evidence?: { date: string; day_return: number | null; amount: number | null; amount_ratio: number | null; pre_returns: Record<string, number | null>; low_vs_prev_close: number | null; close_position: number | null; prior20_close_high: number | null; labels: Record<string, boolean | null> }
  response_overview?: { same_day_candidates: number; same_day_independent_strength?: number; first_strength_counts: Record<string, number>; window_finished: boolean; overlap_note: string }
  etf?: { status: string; reason: string }
}
export interface SectorReviewMembers {
  snapshot_id: string; sector_id: string; page: number; page_size: number; total: number
  rows: { symbol: string; name: string | null; formation_eligible: boolean; exclusion_reason: string | null; is_core: boolean; window_return: number | null; observations: SectorReviewMemberObservation[] }[]
}
