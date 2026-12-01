import type { QueryClient, QueryKey } from '@tanstack/react-query'

interface ChartBatch<R> {
  data: Record<string, R[]>
  fullReadSymbols?: string[]
  seededAt?: number
}

/** 成员变化时只补缺失标的；主动刷新、缓存失效和参数变化都重新走原查询。 */
export async function readWatchlistChartBatch<R>(options: {
  client: QueryClient
  key: QueryKey
  previousKey: QueryKey | null
  symbols: string[]
  maxAge: number
  readCurrent: () => Promise<ChartBatch<R>>
  readMissing: (symbols: string[]) => Promise<ChartBatch<R>>
  tradingDate?: (row: R) => string
}): Promise<ChartBatch<R>> {
  const { client, key, previousKey, symbols, maxAge, readCurrent, readMissing, tradingDate } = options
  if (!previousKey || client.getQueryData(key) !== undefined) return readCurrent()
  const previous = client.getQueryState<ChartBatch<R>>(previousKey)
  const batch = previous?.data
  const seededAt = batch?.seededAt ?? previous?.dataUpdatedAt ?? 0
  if (!batch || previous?.isInvalidated || batch.fullReadSymbols?.length || Date.now() - seededAt >= maxAge) {
    return readCurrent()
  }

  const missing = symbols.filter(symbol => !(symbol in batch.data))
  const common = symbols.filter(symbol => symbol in batch.data)
  if (!common.length) return readCurrent()
  const data = Object.fromEntries(common.map(symbol => [symbol, batch.data[symbol]]))
  if (missing.length) {
    const patch = await readMissing(missing)
    if (tradingDate) {
      const before = Object.values(data).find(bars => bars.length)?.at(-1)
      const after = Object.values(patch.data).find(bars => bars.length)?.at(-1)
      if (before && after && tradingDate(before) !== tradingDate(after)) return readCurrent()
    }
    for (const symbol of missing) data[symbol] = patch.data[symbol] ?? []
  }
  return { data, seededAt }
}
