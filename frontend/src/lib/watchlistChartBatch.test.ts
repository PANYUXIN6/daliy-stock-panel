import { QueryClient } from '@tanstack/react-query'
import { expect, it, vi } from 'vitest'
import { readWatchlistChartBatch } from './watchlistChartBatch'

it('补拉新加入的标的，原有行与移除行分别保留和剔除', async () => {
  const client = new QueryClient()
  const previousKey = ['minute-batch', 'A,C']
  client.setQueryData(previousKey, { data: { A: ['2026-11-30'], C: ['2026-11-30'] } })
  const readCurrent = vi.fn(async () => ({ data: { A: ['2026-12-01'], B: ['2026-12-01'] } }))
  const readMissing = vi.fn(async (_symbols: string[]) => ({ data: { B: ['2026-11-30'] } }))
  const options = { client, previousKey, key: ['minute-batch', 'A,B'], symbols: ['A', 'B'], maxAge: 60_000,
    tradingDate: (date: string) => date, readCurrent, readMissing }
  expect((await readWatchlistChartBatch(options)).data).toEqual({ A: ['2026-11-30'], B: ['2026-11-30'] })
  expect(readMissing).toHaveBeenCalledWith(['B'])
  expect(readCurrent).not.toHaveBeenCalled()
  readMissing.mockResolvedValue({ data: { B: ['2026-12-01'] } })
  expect((await readWatchlistChartBatch(options)).data).toEqual({ A: ['2026-12-01'], B: ['2026-12-01'] })
  await client.invalidateQueries({ queryKey: previousKey })
  await readWatchlistChartBatch(options)
  expect(readCurrent).toHaveBeenCalledTimes(2)
  client.clear()
})
