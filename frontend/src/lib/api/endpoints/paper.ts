import { request } from '../client'
import type {
  PaperAccount,
  PaperArenaSource,
  PaperAutoRule,
  PaperCompareRow,
  PaperFill,
  PaperOrder,
  PaperOverview,
  PaperRound,
} from '../types/paper'

/** 多账户: 追加 ?account= 查询参数 (缺省账户由后端 default 兜底)。 */
function accUrl(base: string, account?: string): string {
  if (!account) return base
  return `${base}${base.includes('?') ? '&' : '?'}account=${encodeURIComponent(account)}`
}

export const paperEndpoints = {
  // ===== Paper (虚拟账户/模拟盘: 虚拟资金 + 真实行情价格模拟撮合, 多账户) =====
  paperOverview: (account?: string) =>
    request<PaperOverview>(accUrl('/api/paper/overview', account)),

  paperCreateAccount: (body: { initial_cash: number; account_id?: string; name?: string; commission_pct?: number; stamp_tax_pct?: number; slippage_bps?: number; queue_limit_orders?: boolean }) =>
    request<{ account: PaperAccount }>('/api/paper/account', {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  paperSettings: (body: { queue_limit_orders?: boolean; commission_pct?: number; stamp_tax_pct?: number; slippage_bps?: number }, account?: string) =>
    request<{ account: PaperAccount }>(accUrl('/api/paper/settings', account), {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  paperOrderCreate: (body: { symbol: string; side: 'buy' | 'sell'; qty?: number; amount?: number; order_type: 'market' | 'next_open' | 'close'; ref_price?: number }, account?: string) =>
    request<{ order: PaperOrder }>(accUrl('/api/paper/orders', account), {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  paperOrders: (status?: string, account?: string) => {
    const p = new URLSearchParams()
    if (status) p.set('status', status)
    if (account) p.set('account', account)
    const q = p.toString()
    return request<{ orders: PaperOrder[] }>(`/api/paper/orders${q ? `?${q}` : ''}`)
  },

  paperOrderCancel: (id: string, account?: string) =>
    request<{ order: PaperOrder }>(accUrl(`/api/paper/orders/${encodeURIComponent(id)}`, account), { method: 'DELETE' }),

  paperTrades: (account?: string) =>
    request<{ fills: PaperFill[] }>(accUrl('/api/paper/trades', account)),

  paperNav: (account?: string) =>
    request<{ nav: Array<{ date: string; cash: number; mv: number; nav: number }> }>(accUrl('/api/paper/nav', account)),

  paperStats: (account?: string) =>
    request<{ rounds: number; win_rate: number; profit_loss_ratio: number | null; avg_holding_days: number; realized_pnl: number; max_drawdown: number | null }>(accUrl('/api/paper/stats', account)),

  paperRounds: (account?: string) =>
    request<{ rounds: PaperRound[] }>(accUrl('/api/paper/rounds', account)),

  paperCompare: () =>
    request<{ accounts: PaperCompareRow[] }>('/api/paper/compare'),

  paperFreeze: (frozen: boolean, account?: string) =>
    request<{ account: PaperAccount }>(accUrl('/api/paper/freeze?frozen=' + frozen, account), { method: 'POST' }),

  /** 删除账户及其全部数据 (不可恢复); 有持仓/待成交订单时后端拒绝, force=true 强删 */
  paperDeleteAccount: (force: boolean, account?: string) =>
    request<{ ok: boolean; deleted: string; holdings?: number; pending_orders?: number }>(accUrl(`/api/paper/account?force=${force}`, account), { method: 'DELETE' }),

  paperAutoRules: (account?: string) =>
    request<{ rules: PaperAutoRule[] }>(accUrl('/api/paper/auto_rules', account)),

  paperAutoRuleCreate: (body: Omit<PaperAutoRule, 'id' | 'created_at'>, account?: string) =>
    request<{ rule: PaperAutoRule }>(accUrl('/api/paper/auto_rules', account), {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  paperAutoRuleUpdate: (id: string, body: Omit<PaperAutoRule, 'id' | 'created_at'>, account?: string) =>
    request<{ rule: PaperAutoRule }>(accUrl(`/api/paper/auto_rules/${encodeURIComponent(id)}`, account), {
      method: 'PUT',
      body: JSON.stringify(body),
    }),

  paperAutoRuleSetEnabled: (id: string, enabled: boolean, account?: string) =>
    request<{ rule: PaperAutoRule }>(accUrl(`/api/paper/auto_rules/${encodeURIComponent(id)}/enabled?enabled=${enabled}`, account), { method: 'POST' }),

  paperAutoRuleDelete: (id: string, account?: string) =>
    request<{ ok: boolean }>(accUrl(`/api/paper/auto_rules/${encodeURIComponent(id)}`, account), { method: 'DELETE' }),

  /** 对比批量创建: 同本金/同费率一次开 N 个账户, 各绑一条自动跟单规则 */
  paperArenaCreate: (body: { initial_cash: number; sources: PaperArenaSource[]; name_prefix?: string; commission_pct?: number; stamp_tax_pct?: number; slippage_bps?: number }) =>
    request<{ created: Array<{ account: string; name: string; rule_id: string }> }>('/api/paper/arena/batch_create', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
}
