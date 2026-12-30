export const EVENING_POOLS = [
  { id: 'A', label: 'A 进攻' },
  { id: 'B', label: 'B 低吸' },
  { id: 'W', label: 'W 洗盘' },
  { id: 'S', label: 'S 慢爬' },
] as const

export type EveningPoolToken = (typeof EVENING_POOLS)[number]['id']

const POOL_ORDER: readonly EveningPoolToken[] = ['A', 'B', 'W', 'S']

export function parseEveningMatchId(matchId: string): { isAll: boolean; pools: EveningPoolToken[] } {
  const tokens = matchId
    .split(',')
    .map(t => t.trim().toUpperCase())
    .filter(Boolean)
  if (tokens.length === 0 || tokens.includes('ALL')) {
    return { isAll: true, pools: [...POOL_ORDER] }
  }
  const set = new Set(tokens)
  const pools = POOL_ORDER.filter(p => set.has(p))
  return { isAll: false, pools }
}

export function toggleEveningPool(currentMatchId: string, pool: EveningPoolToken): string {
  const { isAll, pools } = parseEveningMatchId(currentMatchId)
  if (isAll) return pool
  const next = pools.includes(pool)
    ? pools.filter(p => p !== pool)
    : POOL_ORDER.filter(p => p === pool || pools.includes(p))
  return next.join(',')
}

export function formatEveningMatchId(matchId: string): string {
  const { isAll, pools } = parseEveningMatchId(matchId)
  if (isAll) return '全部池 (A/B/W/S)'
  return pools.length ? `${pools.join('/')} 池` : '未选池'
}
