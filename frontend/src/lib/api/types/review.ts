import type { EveningDipStatus, EveningObservation } from './evening'
import type { OverviewMarket, WatchlistGroup } from './market'

// ===== 大盘复盘 =====
export interface ReviewPublication {
  as_of: string
  published: boolean
  published_at: string | null
  overview: OverviewMarket | null
}

// ===== 龙虎榜 (fuyao 专有, 复盘页) =====
export interface DragonTigerStockItem {
  thscode: string
  ticker?: string | null
  name?: string | null
  change?: number | null      // 当日涨跌幅 (小数制)
  net_value?: number | null   // 龙虎榜净买入 (元)
  net_rate?: number | null    // 净买占比 (小数制)
  buy_value?: number | null   // 买入额 (元)
  sell_value?: number | null  // 卖出额 (元)
  hot_rank?: number | null    // 同花顺人气排名 (小=靠前)
  range_days?: number | null  // 1=当日榜 3=3日榜
  hot_money_net_value?: number | null
  hot_money_item_net_value?: number | null  // 游资榜 rows 专用: 该席位在该股的净买入
  org_net_value?: number | null
  org_net_rate?: number | null
  org_buy_num?: number | null
  org_sell_num?: number | null
  concept_list?: { name?: string }[] | null
}

export interface DragonTigerHotMoney {
  name?: string | null
  buying?: number | null                    // 席位合计净买入 (元)
  rows?: DragonTigerStockItem[] | null      // 关联股票 (字段同 stock item)
}

export interface DragonTigerPayload {
  state: 'ok' | 'fallback_prev' | 'source_unavailable' | 'no_data'
  requested_date?: string | null
  trade_date?: string | null
  message?: string
  all?: { trade_date?: string | null; stock_count?: number | null; count?: number | null; stock_items?: DragonTigerStockItem[] }
  org?: { trade_date?: string | null; stock_count?: number | null; count?: number | null; stock_items?: DragonTigerStockItem[] }
  hot_money?: { trade_date?: string | null; count?: number | null; hot_money_items?: DragonTigerHotMoney[] }
}

// ===== 盘前风向标 (fuyao 专有, 复盘页) =====
export interface AuctionRow {
  symbol: string
  name: string
  trade_date: string
  prev_close: number
  auction_price: number
  open_gap_pct: number
  auction_volume: number
  auction_amount: number
  vol_ma5_prev: number | null
  auction_vol_ratio: number | null
  quote_ts: number | null
  collected_at: string
  day0_oc_pct: number | null
  day0_pct: number | null
  watchlisted: boolean
  group_ids: string[]
  evening_selected: boolean
  branch_name?: string | null
  evening_pool?: string | null
  evening_niche?: string | null
  reference_price?: number | null
  stop_price?: number | null
  theme_name?: string | null
  wave_phase?: NonNullable<EveningObservation['wave']>['pullback_phase_at_time']
  dip_status: EveningDipStatus | null
}

export interface AuctionOverview {
  date: string
  previous_trade_date: string | null
  report_available: boolean
  groups: WatchlistGroup[]
  items: AuctionRow[]
}

export interface AuctionStatus {
  date: string
  enabled: boolean
  provider: string
  usable: boolean
  window: 'waiting' | 'open' | 'closed' | 'non_trading' | 'calendar_unknown'
  last_collected_at: string | null
  last_trade_date: string | null
  last_count: number
  last_error: string | null
}

export interface AuctionBenchmarkItem {
  thscode: string
  ticker?: string | null
  name?: string | null
  auction_pct?: number | null   // 竞价涨跌幅 (百分数原值, 如 9.97 = +9.97%)
  tags?: string[]               // 同花顺概念标签
  day0_oc?: number | null       // 当日开盘买→收盘卖 (小数制, 服务端由本地日K enrich)
  day0_pct?: number | null      // 当日全天涨跌幅 (小数制)
  d1_pct?: number | null        // 次日收盘→收盘 (小数制; 最新交易日无次日为 null)
}

export interface AuctionBenchmarkPayload {
  state: 'ok' | 'fallback_prev' | 'source_unavailable' | 'no_data'
  requested_date?: string | null
  trade_date?: string | null
  count?: number
  message?: string
  items?: AuctionBenchmarkItem[]
}

// ===== 四步白盒复盘与长期记忆库 =====
export type StageId =
  | 'index_style'
  | 'abnormal_ecology'
  | 'branch_verdict'
  | 'core_expectation'

export type VerificationStatus = 'unassessed' | 'pending' | 'verified' | 'deprecated'

export type MemoryInjectionStatus = 'full' | 'degraded'

export interface CardDataRequirements {
  all_of?: string[]
  any_of?: string[]
  optional?: string[]
}

export interface MemoryDraftCard {
  stage: StageId
  title: string
  condition: string
  principle: string
  invalidation_condition?: string
  source_note: string
}

export interface MemoryCardCreate {
  stage: StageId
  title: string
  condition: string
  principle: string
  invalidation_condition?: string
  verification_status?: VerificationStatus
  enabled?: boolean
  source_note?: string
  data_requirements?: CardDataRequirements | null
}

export interface MemoryCardUpdate {
  stage?: StageId
  title?: string
  condition?: string
  principle?: string
  invalidation_condition?: string
  verification_status?: VerificationStatus
  enabled?: boolean
  source_note?: string
  data_requirements?: CardDataRequirements | null
}

export interface MemoryCard {
  id: string
  stage: StageId
  title: string
  condition: string
  principle: string
  invalidation_condition?: string
  verification_status?: VerificationStatus
  revision?: number
  data_requirements?: CardDataRequirements | null
  enabled: boolean
  source_note: string
  updated_at: string
}

export interface InjectedMemorySnapshot {
  id: string
  stage: StageId
  title: string
  condition: string
  principle: string
  invalidation_condition?: string
  verification_status?: VerificationStatus
  revision?: number
  data_requirements?: CardDataRequirements | null
  enabled?: boolean
  source_note?: string
  updated_at?: string
  injection_status?: MemoryInjectionStatus
  missing_data?: string[]
  runtime_constraint?: string | null
}

export interface SkippedMemory {
  id: string
  revision?: number
  verification_status?: VerificationStatus
  title: string
  missing_data?: string[]
  reason: string
}

export interface MemoryListResponse {
  seeded: boolean
  cards: MemoryCard[]
}

export interface UpstreamTag {
  stage: StageId
  verdict_tag: string
  summary_80c: string
}

export type BranchVerdictTag = '真主线扩张' | '主线证伪降级轮动' | '一波流套利'

export interface BranchVerdict {
  sector_id: string
  sector_name: string
  tag: BranchVerdictTag | string
  reason: string
}

export interface StockWarning {
  symbol: string
  name: string
  tag: string
  reason: string
}

export interface StageOutputBase {
  stage: StageId
  verdict_tag: string
  summary_80c: string
  key_points: string[]
  cited_memory_ids: string[]
  invalidation?: string | null
  branch_verdicts?: BranchVerdict[]
  stock_warnings?: StockWarning[]
}

export interface RecapStageResult {
  status: 'done' | 'error'
  elapsed_ms: number
  data_slice: Record<string, unknown>
  upstream_tags: UpstreamTag[]
  injected_memories_snapshot: InjectedMemorySnapshot[]
  skipped_memories?: SkippedMemory[]
  output: StageOutputBase | null
  stale_upstream: boolean
  error: string | null
}

export interface RecapPipelineArchive {
  as_of: string
  status: 'completed' | 'partial' | 'failed'
  updated_at: string
  evening_report_available: boolean
  degraded_without_evening_report: boolean
  stages: Partial<Record<StageId, RecapStageResult>>
}

export type RecapPipelineArchiveResponse =
  | { status: 'ok'; archive: RecapPipelineArchive }
  | { status: 'not_run'; date: string }

export type RecapPipelineBadgeTone = 'positive' | 'warning' | 'danger' | 'neutral'

export interface RecapPipelineBadge {
  tag: string
  reason: string
  tone: RecapPipelineBadgeTone
  stage: StageId
  stale_upstream: boolean
}

export interface RecapPipelineSummary {
  status: 'ok' | 'not_run'
  date: string
  mindset_badge: RecapPipelineBadge | null
  branch_badges: Record<string, RecapPipelineBadge>
  stock_badges: Record<string, RecapPipelineBadge>
}

export interface RecapPushChannelResult {
  channel: string
  status: 'sent' | 'failed' | 'skipped' | string
}

export interface RecapPushResult {
  pushed: boolean
  channels: RecapPushChannelResult[]
}

export type RecapPipelineStreamEvent =
  | { type: 'ping' }
  | { type: 'stage_start'; stage: StageId; index: number }
  | {
      type: 'stage_slice'
      stage: StageId
      data_slice: Record<string, unknown>
      upstream_tags: UpstreamTag[]
      injected_memories_snapshot: InjectedMemorySnapshot[]
      skipped_memories?: SkippedMemory[]
    }
  | { type: 'stage_done'; stage: StageId; output: StageOutputBase; elapsed_ms: number }
  | { type: 'error'; stage?: StageId; code?: string; message: string }
  | { type: 'done'; as_of?: string; status?: 'completed' | 'partial' | 'failed' }
