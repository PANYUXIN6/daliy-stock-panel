// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  sessionFetch: vi.fn(),
  toast: vi.fn(),
}))

vi.mock('@/lib/sessionRuntime', () => ({
  sessionFetch: mocks.sessionFetch,
}))
vi.mock('@/components/Toast', () => ({
  toast: mocks.toast,
}))
vi.mock('@/lib/aiGeneration', async importOriginal => {
  const actual = await importOriginal<typeof import('@/lib/aiGeneration')>()
  return {
    ...actual,
    runAiGeneration: async function* <T>(_feature: string, runner: (headers: Record<string, string>) => AsyncGenerator<T>) {
      yield* runner({})
    },
  }
})

import { ApiError, api } from './api'

beforeEach(() => {
  mocks.sessionFetch.mockReset()
  mocks.toast.mockReset()
})

afterEach(() => {
  vi.useRealTimers()
})

it('does not misclassify session-lock AbortError as request timeout', async () => {
  mocks.sessionFetch.mockRejectedValueOnce(new DOMException('身份未确认或会话已锁定', 'AbortError'))
  const err = await api.watchlistList().catch(e => e)
  expect(err).toBeInstanceOf(DOMException)
  expect(err).not.toBeInstanceOf(ApiError)
  expect(mocks.toast).not.toHaveBeenCalled()
})

it('reports timeout ApiError only when internal timeout controller actually aborted', async () => {
  vi.useFakeTimers()
  mocks.sessionFetch.mockImplementationOnce((_url: string, init?: RequestInit) => new Promise((_resolve, reject) => {
    init?.signal?.addEventListener('abort', () => reject(new DOMException('timed out', 'AbortError')))
  }))
  const pending = api.watchlistList().catch(e => e)
  await vi.advanceTimersByTimeAsync(30_000)
  const err = await pending
  expect(err).toBeInstanceOf(ApiError)
  expect((err as ApiError).message).toContain('请求超时')
  expect(mocks.toast).toHaveBeenCalledWith(expect.stringContaining('请求超时'), 'error')
})

it('suppresses toast on 401 across all 4 AI streaming endpoints and forwards signal in rotationAnalyzeStream', async () => {
  mocks.sessionFetch.mockImplementation(async () => new Response(JSON.stringify({ detail: '未认证' }), { status: 401 }))
  const ac = new AbortController()

  for (const stream of [
    () => api.financialAnalyzeStream('600000.SH'),
    () => api.stockAnalyzeStream('600000.SH'),
    () => api.reviewStream('2026-10-22'),
    () => api.rotationAnalyzeStream(10, '', 'concept', undefined, ac.signal),
  ]) {
    await expect((async () => { for await (const _ of stream()) { /* consume */ } })()).rejects.toThrow('未认证')
  }

  expect(mocks.toast).not.toHaveBeenCalled()
  const rotationCall = mocks.sessionFetch.mock.calls[3]
  expect(rotationCall[1]?.signal).toBe(ac.signal)
})
