export interface PaperAccount {
  id: string
  name?: string
  initial_cash: number
  cash: number
  commission_pct: number
  stamp_tax_pct: number
  slippage_bps: number
  queue_limit_orders?: boolean
  status: 'active' | 'frozen'
  created_at: string
}

/** 多账户横向对比行 (GET /api/paper/compare): 概览 + 回合统计 + 定版净值
 *  holdings_count 起的对比字段为后端加法扩展, 旧响应可能缺失 → 可选 */
export interface PaperCompareRow {
  account: string
  name: string
  status: 'active' | 'frozen'
  initial_cash: number
  fees: { commission_pct: number; stamp_tax_pct: number; slippage_bps: number }
  total: number
  cash: number
  market_value: number
  total_pnl: number
  pnl_pct: number | null
  rounds: number
  win_rate: number
  profit_loss_ratio: number | null
  avg_holding_days: number
  realized_pnl: number
  max_drawdown: number | null
  nav: Array<{ date: string; nav: number }>
  /** 对比展示字段 (后端增量, 旧响应可缺) */
  holdings_count?: number
  created_at?: string | null
  last_nav_date?: string | null
  /** 最近两个定版净值的涨跌 (百分数值, 1.5 = +1.5%) */
  day_change_pct?: number | null
  auto_rules?: Array<{ name: string; match_kind: string; match_id: string; side: 'buy' | 'sell' | 'auto'; enabled: boolean }>
  auto_enabled?: number
  /** 盘中实时估算 (后端增量, 当日快照就绪才有): live_* 为快照价口径 */
  live_total?: number | null
  live_pnl_pct?: number | null
  estimating?: boolean
}

/** FIFO 配对回合 (GET /api/paper/rounds): 开仓成本含买入费, 平仓净额扣卖出费 */
export interface PaperRound {
  symbol: string
  open_date: string
  close_date: string
  qty: number
  pnl: number
  pnl_pct: number
  holding_days: number
}

export type PaperAutoMatchKind = 'strategy' | 'rule' | 'evening_plan'
export type PaperAutoSizeMode = 'fixed_amount' | 'pct_equity' | 'evening_cap'

/** 对比批量创建的单个来源 (POST /api/paper/arena/batch_create) */
export interface PaperArenaSource {
  name?: string
  match_kind: PaperAutoMatchKind
  match_id: string
  side?: 'buy' | 'sell' | 'auto'
  size_mode?: PaperAutoSizeMode
  size_value?: number
  order_type?: 'market' | 'next_open' | 'close'
  cooldown_days?: number
  /** 最大同时持仓标的数 (0 = 不限); 对齐回测 max_positions 口径 */
  max_positions?: number
  respect_recap_warnings?: boolean
}

export interface PaperHolding {
  symbol: string
  asset_type: string
  qty: number
  avg_cost: number
  last_price: number
  market_value: number
  pnl: number
  pnl_pct: number
  available_qty: number
  evening_stop_price?: number | null
}

export interface PaperOverview {
  initialized: boolean
  account_id?: string
  account_name?: string
  status?: 'active' | 'frozen'
  queue_limit_orders?: boolean
  cash?: number
  market_value?: number
  total?: number
  total_pnl?: number
  initial_cash?: number
  estimating?: boolean
  holdings?: PaperHolding[]
  fees?: { commission_pct: number; stamp_tax_pct: number; slippage_bps: number }
}

export interface PaperOrder {
  id: string
  symbol: string
  asset_type: string
  side: 'buy' | 'sell'
  qty: number
  order_type: 'market' | 'next_open' | 'close'
  status: 'pending' | 'filled' | 'cancelled' | 'expired'
  ref_price?: number | null
  postponed: number
  source: string
  created_at: string
  filled_at?: string | null
  fill_price?: number | null
  fees?: number | null
  reason?: string | null
}

export interface PaperAutoRule {
  id: string
  name: string
  match_kind: PaperAutoMatchKind
  match_id: string
  /** auto = 跟随策略/晚报信号方向 (入场买入, 出场/破位止损全平); 支持 strategy / evening_plan */
  side: 'buy' | 'sell' | 'auto'
  size_mode: PaperAutoSizeMode
  size_value: number
  order_type: 'market' | 'next_open' | 'close'
  cooldown_days: number
  /** 最大同时持仓标的数 (仅约束买入开新仓, 0 = 不限); 对齐回测 max_positions 口径 */
  max_positions?: number
  /** evening_plan 专属：是否过滤前日复盘证伪分支与负向预警股（保留正向卡位股） */
  respect_recap_warnings?: boolean
  enabled: boolean
  created_at: string
}

export interface PaperFill {
  seq: number
  ts: string
  date: string
  order_id: string | null
  symbol: string
  asset_type: string
  side: 'buy' | 'sell' | 'corp_action'
  qty?: number
  price?: number
  fee?: number
  kind?: 'fill' | 'corp_action'
  factor?: number
  qty_before?: number
  cost_before?: number
}
