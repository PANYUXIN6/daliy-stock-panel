import type { MarketPhase, RegimeState } from './api/types/market'

export const REGIME_STATE_LABELS: Record<RegimeState, string> = {
  unavailable: '不可计算',
  strong: '强势',
  lean_strong: '偏强',
  range: '震荡',
  lean_weak: '偏弱',
  weak: '弱势',
}

export const REGIME_STATE_COLORS: Record<RegimeState, string> = {
  unavailable: '#64748b',
  strong: '#ef4444',      // 红(强)
  lean_strong: '#f97316', // 橙
  range: '#6b7280',       // 灰
  lean_weak: '#3b82f6',   // 蓝
  weak: '#10b981',        // 绿(弱)
}

export const MARKET_PHASE_LABELS: Record<MarketPhase, string> = {
  ice: '短线低迷',
  ignite: '短线启动',
  rally: '短线活跃',
  climax: '短线高热',
  ebb: '短线退潮',
  repair: '短线修复',
  unclassified: '未归类',
  unknown: '数据不足',
}

export const MARKET_PHASE_COLORS: Record<MarketPhase, string> = {
  unclassified: '#64748b',
  unknown: '#475569',
  ice: '#38bdf8',     // 天蓝(冻结)
  ignite: '#f59e0b',  // 琥珀(升温)
  rally: '#ef4444',   // 红(主升)
  climax: '#d946ef',  // 品红(极端)
  ebb: '#14b8a6',     // 青(退潮)
  repair: '#94a3b8',  // 灰(修复)
}

export const MARKET_PHASE_ORDER: MarketPhase[] = ['ice', 'ignite', 'rally', 'climax', 'ebb', 'repair', 'unclassified', 'unknown']
