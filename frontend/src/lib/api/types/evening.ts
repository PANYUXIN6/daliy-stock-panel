import type { AbnormalMoveSummary } from './strategy'
export type { RecapPipelineBadge, RecapPipelineBadgeTone, RecapPipelineSummary } from './review'

export type AbnormalEcologyRegime = 'strict' | 'multi_wave_tolerant' | 'bypass_preferred' | 'neutral'

export interface AbnormalEcology {
  regime: AbnormalEcologyRegime
  stance_10d: 'tight' | 'neutral' | 'loose' | string
  severe_sample_count: number
  severe_5d_limit_down_rate: number | null
  severe_5d_new_high_rate: number | null
  severe_3d_avg_premium: number | null
  dodge_sample_count: number
  dodge_3d_avg_premium: number | null
}

export interface EveningBranchMidHealth {
  mid_sample_count: number
  mid_big_loss_rate: number | null
  mid_avg_change: number | null
  rotation_degraded: boolean
}

export interface EveningObservationV4Values {
  effective_identity_score?: number | null
  beta_pos?: number | null
  beta_neg?: number | null
  bypass_stalled?: boolean | null
  asymmetric_weakness?: boolean | null
}

export interface EveningRecord {
  symbol: string
  name: string
  selected: boolean
  purpose?: string | null
  wait_conditions?: string[]
  observation: EveningObservation
}
export type EveningDipStatus = 'full' | 'partial' | 'none'
export interface EveningDipCheck {
  check_id: string
  status: 'passed' | 'failed' | 'unknown' | 'not_applicable'
}
export interface EveningWavePoint {
  pivot_id: string
  kind: 'H' | 'L'
  price: number
  extreme_date: string
  confirmed_at: string
  known_at?: string
}
export interface EveningVariable {
  value?: unknown
  unit?: string
  formula?: string
  window?: unknown
  price_basis?: string
  as_of?: string
  data_version?: unknown
  rule_version?: string
  missing_reason?: string | null
}
export interface EveningBranch {
  id: string; name: string; rank: number; score: number; is_persistent: boolean
  mid_health?: EveningBranchMidHealth | null
  rotation_degraded?: boolean
}
export interface RankedEveningBranch extends EveningBranch {
  selected_count: number; member_count: number; missing_count: number
  dims: Record<'W' | 'H' | 'P6' | 'V' | 'vol_ratio' | 'n_cap', number | null>
}
export type TrackId = 'mainline' | 'gem_washout' | 'slow_climb'
export type PoolId = 'A' | 'B' | 'C' | 'W' | 'S'
export interface MindsetDecision {
  tier: string
  cycle_tier?: string
  reason: string
  no_open: boolean
  phase: string
  state: string
  sentiment_state: string | null
  pre_ok?: boolean | null
  pre_ok_reasons?: string[]
  position_cap?: number
  position_cap_deductions?: string[]
  loss_effect_trend?: string
  open_tracks?: { mainline_A: string[]; mainline_B: string[]; gem_washout: boolean; slow_climb: string[] }
  pools: { A: string[]; B: string[]; C: boolean }
  a_min_grade: 'A1' | 'A2'
  rebound_status?: 'rebound_pending' | 'confirmed' | 'falsified' | null
  flags?: {
    index_distortion: boolean | null
    high_low_switch_tolerate: boolean
    reversal_wave_lag_exempt?: boolean
  }
}
export interface EveningObservation {
  track?: TrackId
  primary_branch?: EveningBranch
  related_branches?: EveningBranch[]
  liquidity?: { a_base: number | null; threshold: number; passed: boolean | null }
  niche?: { id: string; label: string; rank: number; evidence: { divergence?: number | null; first?: string | null; excess?: number | null } }
  quota?: { decision: string; slot_limit: number; branch_limit: number }
  pool?: { id: PoolId; reason: string; reason_code: string }
  attack?: {
    grade: 'A1' | 'A2' | null
    position: string
    checks: Record<string, string>
    minute_coverage: {
      bars: number
      coverage: number
      positive_amount_ratio?: number | null
      vwap_hold_ratio?: number | null
      volume_ratio_5m?: number | null
    }
  }
  gem_washout?: { rule_version?: string; purity_score: number; vol_ratio_d1: number; dist_ma5: number; micro_available?: boolean }
  slow_climb?: { rule_version?: string; grade: 'T0' | 'T1' | 'T2'; slope: number; r2: number; max_drawdown_20d: number; contrarian_bonus?: number | null; rank_score?: number }
  next_day_plan?: { reference_prices: { reference: number | null; close: number }; support_price: number | null; stop_price: number; stop_basis: string; trigger: string }
  dragon_watch?: { tag: string; ma5: number; low_ref?: number | null; headroom_pct?: number | null } | null

  board: string | null
  values: Record<string, number | boolean | string | null> & EveningObservationV4Values
  variables?: Record<string, EveningVariable>
  data_completeness?: { status: 'complete' | 'partial' | 'unknown'; missing_fields: string[] }
  eligibility?: { value: boolean | null; inputs: Record<string, boolean | null> }
  decision?: {
    steps: { step: string; status: 'passed' | 'failed' | 'unknown' | 'not_executed'; failed_reason_codes: string[]; unknown_reason_codes: string[] }[]
    all_reason_codes: string[]; comparison_eligible: boolean; comparison_group: [string, string, string] | null
    rank_within_niche: number | null; quota_limit: number | null
  }
  dip?: { status: EveningDipStatus; rule_version?: string; primary_reason?: string | null
    primary_reason_code?: string | null; reason_codes?: string[]; checks?: EveningDipCheck[]
  }
  wave?: {
    wave_quality?: { required_checks: Record<string, boolean | null> }
    data_status: 'known' | 'warming_up' | 'data_gap' | 'rebuilding'
    missing_from: string | null
    pullback_volume?: { start_exclusive: string; end: string; sessions: number; mean: number | null } | null
    first_wave_start: EveningWavePoint | null
    first_wave_high: EveningWavePoint | null
    first_pullback_low: EveningWavePoint | null
    provisional_extreme: { kind: 'H' | 'L'; price: number; extreme_date: string; idle_sessions: number } | null
    pullback_phase_at_time: 'pullback_ge_5pct' | 'recovered_lt_5pct' | 'window_closed' | null
    window_close_reason_codes: ('closed_by_start' | 'closed_by_new_high' | 'closed_by_stale')[]
  } | null
  risks?: string[]
  price_gaps?: { status: 'known' | 'unknown'; as_of: string; intervals: { date: string; direction: string; lower: number; upper: number }[]; reason?: string }
  abnormal_move?: AbnormalMoveSummary
}
export interface EveningPerformance {
  window: number
  target_date: string | null
  as_of: string | null
  return: number | null
  status: 'not_due' | 'overdue_pending_review' | 'unavailable' | 'evaluated'
  reason: string | null
  path?: {
    as_of?: string | null
    status: 'evaluated' | 'unavailable'; max_favorable_return: number | null; max_adverse_return: number | null
    valid_count: number; expected_count: number; missing_count: number; suspended_count: number
  }
  trading_constraints: string[]
  data_version: unknown
  reason_code?: string
  evaluated_at?: string
  evaluation_rule_version?: string
  return_unit?: 'ratio'
  adjust_method?: string
  adjust_base_date?: string | null
  adjust_rule_version?: string | null
  d_close_raw?: number | null
  target_close_raw?: number | null
  d_close_adjusted?: number | null
  target_close_adjusted?: number | null
  d_adjustment_multiplier?: number | null
  target_adjustment_multiplier?: number | null
  calendar_version?: unknown
  suspension_source?: string[]
  constraint_coverage?: Record<string, { st_status: 'known' | 'unknown'; st_unknown_reason: string | null; limit_up_status: 'known' | 'unknown'; limit_down_status: 'known' | 'unknown' }>
}
export interface EveningPersonalRecord {
  id: string; version: string; day: string; month: string; symbol: string; name: string
  report_kind: 'original'
  episode_id: string
  observation: EveningObservation | null
  performance: Record<'1' | '3' | '5', EveningPerformance>
  started_at: string; last_seen: string; ended_at: string | null
  first_reference: string
  historical: boolean
  appearance_seq?: number | null
  absence_count_at_recommendation?: number | null
  end_known_at?: string | null
  end_reason?: string | null
  count_key?: string[]
}
export interface EveningPersonal {
  user_id: string; date: string; version: string; ready: boolean; records: EveningPersonalRecord[]
}
export interface EveningPersonalHistory {
  user_id: string
  records: EveningPersonalRecord[]
}
export interface ConsolidationWatchSummary {
  total_count: number
  watch_count: number
  breakout_count: number
  new_count: number
  overlap_count: number
}

export interface ConsolidationWatchItem {
  symbol: string
  name: string
  board?: string | null
  anchor_date: string
  first_signal_date: string
  sessions_since_anchor: number
  is_new?: boolean
  state: 'watch' | 'breakout'
  grade: 'strong' | 'normal' | null
  held_ma5: boolean | null
  anchor_return: number
  close: number
  raw_close?: number | null
  change_pct?: number | null
  ma5: number | null
  bull_bear_line: number
  prior_upper_close: number
  distance_to_upper_close?: number | null
  range_pct: number
  volume_vs_anchor: number
  breakout_volume_ratio?: number | null
  anchor_body_mid?: number | null
  primary_branch?: EveningBranch | null
  selected_pool: PoolId | null
  financial_risk?: Record<string, unknown> | null
  abnormal_move?: AbnormalMoveSummary | null
  risks?: string[]
}

export interface ConsolidationWatch {
  rule_version: string
  summary?: ConsolidationWatchSummary
  items: ConsolidationWatchItem[]
}

export interface EveningReport {
  regime_route?: MindsetDecision
  mindset_decision?: MindsetDecision
  abnormal_ecology?: AbnormalEcology | null
  market_eye_ref?: { slot: string; trade_date: string; version: string } | null
  branches?: RankedEveningBranch[]
  attack_rule_version?: string
  industry_status?: string
  variable_definitions?: Record<string, EveningVariable>
  date: string
  trade_date: string
  next_trade_date: string | null
  cutoff: string
  generated_at: string
  version: string
  late_generation?: boolean
  recovery_note?: string | null
  kind: 'original'
  mode: 'live'
  status: 'published'
  rule_version: string
  selection_policy_version?: string
  dip_rule_version?: string
  wave_rule?: { version: string; parameters: Record<string, number> }
  storage_version?: string
  retention?: { audit_days: number; candidate_boundary_days: number; replay_scope: string; full_market_replay: boolean }
  summary?: string
  market: Record<string, unknown>
  records: EveningRecord[]
  selected: string[]
  consolidation_watch?: ConsolidationWatch | null
  limitations?: string[]
  statistics: {
    scope_count: number
    eligible_count: number
    branch_count: number
    pool_counts: Partial<Record<PoolId, number>> & Record<'A' | 'B' | 'C', number>
    track_counts?: Partial<Record<TrackId, number>>
    selected_count: number
    zero_selection_reasons: string[]
  }
  provenance: Record<string, unknown>
}

export interface EveningReportStatus {
  progress?: number
  date: string
  status: 'waiting' | 'ready' | 'generating' | 'published' | 'failed' | 'cancelled' | 'unpublished' | 'missing'
  latest_published_date?: string | null
  can_generate?: boolean
  can_regenerate?: boolean
  needs_force_overwrite?: boolean
  regenerating?: boolean
  reason?: string | null
  job_id?: string | null
  last_attempt_at?: string | null
  missing_dependencies?: string[]
}
export type WaveMode = 'causal' | 'retrospective'
export type IndexCode = '000001.SH' | '399006.SZ'
export type WaveLabel = { regime: string; wave: string; pattern: string; manual: boolean; start?: string; end?: string }
export interface IndexWaveBar {
  date: string; open: number; high: number; low: number; close: number
  pivot: number | null; confirmed_at: string | null; confirmed_pivot: number | null; segment: string
  causal: WaveLabel | null; retrospective: WaveLabel | null
}
export type IndexWaves = Record<IndexCode, IndexWaveBar[]>
export type DipEntryMode = 'intraday_dip_5m' | 'tail_1430' | 'support_touch'

export interface ConceptCoverage {
  exact_pit_days: number
  lagged_pit_days: number
  fallback_days: number
  first_pit_date: string | null
}

export interface BacktestMetric {
  n: number; evaluated: number; hit_count: number; defense_count: number
  win: number | null; hit: number | null; loss: number | null; broken: number | null
  median: number | null; odds: number | null
  locked_limit_down_count?: number
  status_counts?: Record<string, number>
}
export interface EveningBacktest {
  pool: string; notice: string; as_of: string; reports: number; sessions: number
  concept_coverage?: ConceptCoverage
  diagnostics: { day: string; reason: string }[]
  groups: { group: string; count: number; touch: number | null; touch_count: number; windows: BacktestMetric[] }[]
  samples: { day: string; symbol: string; name: string; group: string; status: string; access: string
    track?: PoolId; strategy_track?: TrackId; attack_grade?: "A1" | "A2" | null; slow_climb_grade?: "T0" | "T1" | "T2" | null
    entry_basis?: "next_open" | "support_touch" | "report_close" | "intraday_5m_confirm" | "intraday_dip_5m" | "tail_1430"
    entry: number | null; entry_date: string | null; gap: number | null; stopped_on?: string | null; stop_deferred_days?: number
    windows: { n: number; date: string | null; status: string; net: number | null; hit: boolean | null; broken: boolean | null }[] }[]
}
