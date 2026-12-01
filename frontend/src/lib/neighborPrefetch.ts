import type { QueryClient } from '@tanstack/react-query'

/** Yield to mounted foreground queries, including charts that mount after daily K arrives. */
export function scheduleNeighborPrefetch(
  client: QueryClient,
  symbol: string,
  tasks: Array<() => Promise<unknown>>,
): () => void {
  let stopped = false
  let running = false
  let next = 0
  let cancelIdle: (() => void) | undefined

  const schedule = () => {
    if (stopped || running || cancelIdle || next >= tasks.length) return
    const run = () => {
      cancelIdle = undefined
      if (stopped || client.isFetching({
        predicate: query => query.isActive() && query.queryKey.includes(symbol),
      })) return
      running = true
      void Promise.resolve().then(tasks[next++]).catch(() => {}).finally(() => {
        running = false
        schedule()
      })
    }
    if (typeof window !== 'undefined' && window.requestIdleCallback) {
      const id = window.requestIdleCallback(run, { timeout: 750 })
      cancelIdle = () => window.cancelIdleCallback(id)
    } else {
      const timer = setTimeout(run, 0)
      cancelIdle = () => clearTimeout(timer)
    }
  }
  const unsubscribe = client.getQueryCache().subscribe(schedule)
  schedule()
  return () => {
    stopped = true
    cancelIdle?.()
    unsubscribe()
  }
}
