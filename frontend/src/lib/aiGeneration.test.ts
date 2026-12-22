// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { api } from './api'
import { assistantChatStream } from '@/custom/assistant/client'
import { activateSession } from './sessionRuntime'
import { creditsFixture } from '@/test/aiCredits'
import { runAiGeneration, subscribeAiCredits } from './aiGeneration'

vi.mock('@/components/Toast', () => ({ toast: vi.fn() }))
beforeEach(() => { activateSession('guest-test') })
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

async function consume(stream: AsyncGenerator<unknown>) { for await (const _event of stream) { /* 读取完整任务 */ } }

it('六个生成入口都先检查可用性并携带独立任务标识', async () => {
  const requests: { url: string; headers: Headers }[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (url === '/api/ai/credits') return Response.json(creditsFixture())
    requests.push({ url, headers: new Headers(init?.headers) })
    return new Response('{"type":"delta","content":"结果"}\n{"type":"done"}\n')
  }))
  await consume(assistantChatStream({ messages: [{ role: 'user', content: '市场如何' }] }))
  await consume(api.stockAnalyzeStream('600000.SH'))
  await consume(api.financialAnalyzeStream('600000.SH'))
  await consume(api.recapPipelineRunStream('2026-10-20'))
  await consume(api.rotationAnalyzeStream(12, '', 'concept'))
  await consume(api.rotationAnalyzeStream(12, '', 'industry', 2))
  expect(requests.map(request => request.url)).toEqual([
    '/api/custom/assistant/chat', '/api/stock-analysis/analyze', '/api/financials/analyze',
    '/api/market-recap/pipeline/run', '/api/rps/rotation-analyze', '/api/rps/rotation-analyze',
  ])
  const ids = requests.map(request => request.headers.get('X-AI-Request-ID'))
  expect(new Set(ids).size).toBe(6)
  for (const request of requests) {
    expect(request.headers.get('X-Expected-User')).toBe('guest-test')
    expect(request.headers.get('X-AI-Request-ID')).toMatch(/^[\da-f-]{36}$/)
  }
})

it.each([
  ['assistant', '请先配置个人 DeepSeek API Key'],
  ['industry_rotation', '当前 AI 功能不可用'],
] as const)('服务器拒绝 %s 时不发起生成且通知刷新状态', async (feature, reason) => {
  const credits = creditsFixture()
  credits.features[feature] = { available: false, reason }
  const fetch = vi.fn(async () => Response.json(credits))
  vi.stubGlobal('fetch', fetch)
  const generate = vi.fn(async function* () { yield { type: 'done' } })
  const changed = vi.fn()
  const stop = subscribeAiCredits(changed)
  try {
    await expect(consume(runAiGeneration(feature, generate))).rejects.toThrow(reason)
    expect(generate).not.toHaveBeenCalled()
    expect(fetch).toHaveBeenCalledOnce()
    expect(changed.mock.calls.at(-1)?.[0]).toEqual({ type: 'refresh' })
  } finally { stop() }
})

it('所有入口采用各自的服务端权限，不由其他入口推断可用性', async () => {
  const credits = creditsFixture()
  credits.features.concept_rotation.available = false
  credits.features.concept_rotation.reason = '概念分析已暂停'
  const generated: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (url === '/api/ai/credits') return Response.json(credits)
    generated.push(JSON.parse(init?.body as string).kind)
    return new Response('{"type":"done"}\n')
  }))
  await expect(consume(api.rotationAnalyzeStream(12, '', 'concept'))).rejects.toThrow('概念分析已暂停')
  await consume(api.rotationAnalyzeStream(12, '', 'industry', 2))
  expect(generated).toEqual(['industry'])
})

it('读取状态期间取消助手，不会在预检返回后继续发起请求', async () => {
  const fetch = vi.fn((_url: string, init?: RequestInit) => new Promise<Response>((_resolve, reject) => {
    init?.signal?.addEventListener('abort', () => reject(new DOMException('已取消', 'AbortError')))
  }))
  vi.stubGlobal('fetch', fetch)
  const controller = new AbortController()
  const pending = consume(assistantChatStream({ messages: [{ role: 'user', content: '问题' }] }, controller.signal))
  await vi.waitFor(() => expect(fetch).toHaveBeenCalledOnce())
  controller.abort()
  await expect(pending).rejects.toThrow('已取消')
  expect(fetch).toHaveBeenCalledOnce()
  expect(fetch.mock.calls[0][0]).toBe('/api/ai/credits')
})
