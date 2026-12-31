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

import { ApiError, api, streamNdjson } from './api'
import { assistantChatStream } from '@/custom/assistant/client'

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

it('suppresses toast on 401 across AI streaming endpoints and forwards signal in rotationAnalyzeStream', async () => {
  mocks.sessionFetch.mockImplementation(async () => new Response(JSON.stringify({ detail: '未认证' }), { status: 401 }))
  const ac = new AbortController()

  for (const stream of [
    () => api.financialAnalyzeStream('600000.SH'),
    () => api.stockAnalyzeStream('600000.SH'),
    () => api.recapPipelineRunStream('2026-10-22'),
    () => api.rotationAnalyzeStream(10, '', 'concept', undefined, ac.signal),
  ]) {
    await expect((async () => { for await (const _ of stream()) { /* consume */ } })()).rejects.toThrow('未认证')
  }

  expect(mocks.toast).not.toHaveBeenCalled()
  const rotationCall = mocks.sessionFetch.mock.calls[3]
  expect(rotationCall[1]?.signal).toBe(ac.signal)
})

it('streamNdjson flushes split multi-byte UTF-8 chunks, skips bad lines, and handles tail without newline', async () => {
  const payload = new TextEncoder().encode('{"type":"delta","content":"中"}\ninvalid-json\n\n{"type":"done","content":"文"}')
  const mid = payload.indexOf(0xe4) + 1 // 在 UTF-8 中文字符中间切分
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(payload.slice(0, mid))
      controller.enqueue(payload.slice(mid))
      controller.close()
    },
  })
  mocks.sessionFetch.mockResolvedValueOnce(new Response(stream, { status: 200 }))
  const events: Array<{ type: string; content?: string }> = []
  for await (const ev of streamNdjson<{ type: string; content?: string }>('/api/test-stream', { ok: true })) {
    events.push(ev)
  }
  expect(events).toEqual([
    { type: 'delta', content: '中' },
    { type: 'done', content: '文' },
  ])
})

it('assistantChatStream delegates to streamNdjson quietly with custom fallback error and forwards signal', async () => {
  const ac = new AbortController()
  mocks.sessionFetch.mockResolvedValueOnce(new Response('not-json', { status: 502 }))
  await expect((async () => {
    for await (const _ of assistantChatStream({ messages: [{ role: 'user', content: 'hi' }] }, ac.signal)) {
      /* consume */
    }
  })()).rejects.toThrow('AI 助手请求失败: 502')
  expect(mocks.toast).not.toHaveBeenCalled()
  expect(mocks.sessionFetch.mock.calls[0][1]?.signal).toBe(ac.signal)
})

it('serializes eveningReport empty date, klineBoxes include_rows, and recapInit URLs cleanly', async () => {
  mocks.sessionFetch.mockImplementation(async () => new Response(JSON.stringify({}), { status: 200 }))

  await api.eveningReport('')
  await api.eveningReport('2026-11-02', 'v1')
  await api.klineBoxes('600000.SH', 'daily', { start: '2026-01-01', end: '2026-06-01' }, undefined, { include_rows: false })
  await api.klineBoxes('600000.SH', 'weekly', { start: '2021-01-01', end: '2026-06-01' })
  await api.recapInit()
  await api.recapInit('2026-10-08')

  const urls = mocks.sessionFetch.mock.calls.map(([url]) => url)
  expect(urls).toEqual([
    '/api/evening-report?mode=live',
    '/api/evening-report?date=2026-11-02&mode=live&version=v1',
    '/api/kline/boxes?symbol=600000.SH&period=daily&start_date=2026-01-01&end_date=2026-06-01&include_rows=false',
    '/api/kline/boxes?symbol=600000.SH&period=weekly&start_date=2021-01-01&end_date=2026-06-01',
    '/api/market-recap/init',
    '/api/market-recap/init?date=2026-10-08',
  ])
})
