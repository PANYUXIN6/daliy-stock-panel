// @vitest-environment jsdom
import { beforeEach, expect, it, vi } from 'vitest'
import type { AssistantEvent, ChatHistoryMessage } from './client'

const fixtures = vi.hoisted(() => ({
  replies: [] as AssistantEvent[][],
  requests: [] as { messages: ChatHistoryMessage[] }[],
  customStream: null as ((body: { messages: ChatHistoryMessage[] }, signal?: AbortSignal) => AsyncGenerator<AssistantEvent>) | null,
}))
vi.mock('./client', () => ({
  assistantChatStream: async function* (body: { messages: ChatHistoryMessage[] }, signal?: AbortSignal) {
    fixtures.requests.push(structuredClone(body))
    if (fixtures.customStream) {
      yield* fixtures.customStream(body, signal)
      return
    }
    for (const event of fixtures.replies.shift() ?? [{ type: 'done' }]) yield event
  },
  decideAssistantAction: async () => undefined,
}))

beforeEach(() => {
  vi.resetModules()
  localStorage.clear()
  fixtures.replies.length = 0
  fixtures.requests.length = 0
  fixtures.customStream = null
})

async function load(owner = 'owner-a') {
  const runtime = await import('@/lib/sessionRuntime')
  runtime.activateSession(owner)
  const store = await import('./store')
  return { ...store, storage: runtime.accountStorage }
}

async function waitFinished(store: Awaited<ReturnType<typeof load>>) {
  await vi.waitFor(() => expect(store.activeSession()?.messages.some(m => m.role === 'assistant' && m.streaming)).toBe(false))
}

it.each(['模型推理', ''])('preserves final reasoning after reload and forwards it in the next question (%s)', async reasoning => {
  fixtures.replies.push([
    { type: 'tool_call', call_id: 'one', name: 'list_strategies', args: {} },
    { type: 'tool_result', call_id: 'one', name: 'list_strategies', ok: true, summary: '完成', elapsed_ms: 1 },
    { type: 'delta', content: '最终回答' },
    { type: 'assistant_context', reasoning_content: reasoning, reasoning_context: 'a'.repeat(64) },
    { type: 'done' },
  ])
  let store = await load()
  store.sendMessage('查询策略')
  await waitFinished(store)
  const saved = JSON.parse(store.storage.getItem('assistant.sessions.v1')!)
  const answer = saved.sessions[0].messages.find((m: { role: string }) => m.role === 'assistant')
  expect(answer.content).toBe('最终回答')
  expect(answer.reasoningContent).toBe(reasoning)
  expect(answer.reasoningContext).toBe('a'.repeat(64))
  expect(localStorage.getItem('assistant.sessions.v1')).toBeNull()

  vi.resetModules()
  store = await load()
  store.sendMessage('继续解释')
  await waitFinished(store)
  expect(fixtures.requests[1].messages).toEqual([
    { role: 'user', content: '查询策略' },
    { role: 'assistant', content: '最终回答', reasoning_content: reasoning, reasoning_context: 'a'.repeat(64) },
    { role: 'user', content: '继续解释' },
  ])
})

it('loads old text-only sessions without inventing reasoning metadata', async () => {
  const runtime = await import('@/lib/sessionRuntime')
  runtime.activateSession('owner-a')
  runtime.accountStorage.setItem('assistant.sessions.v1', JSON.stringify({ activeId: 'old', sessions: [{
    id: 'old', title: '旧会话', createdAt: 1, messages: [
      { id: 'u', role: 'user', content: '旧问题', ts: 1 },
      { id: 'a', role: 'assistant', content: '旧回答', ts: 2, streaming: false },
    ],
  }] }))
  const store = await load()
  store.sendMessage('继续')
  await waitFinished(store)
  expect(fixtures.requests[0].messages).toEqual([
    { role: 'user', content: '旧问题' }, { role: 'assistant', content: '旧回答' },
    { role: 'user', content: '继续' },
  ])
})

it('keeps saved reasoning inside its existing account partition', async () => {
  fixtures.replies.push([
    { type: 'delta', content: 'A的回答' },
    { type: 'assistant_context', reasoning_content: 'A的推理', reasoning_context: 'a'.repeat(64) },
    { type: 'done' },
  ])
  const a = await load('owner-a')
  a.sendMessage('A的问题')
  await waitFinished(a)
  vi.resetModules()
  const b = await load('owner-b')
  expect(b.activeSession()).toBeNull()
  b.sendMessage('B的问题')
  await waitFinished(b)
  expect(fixtures.requests[1].messages).toEqual([{ role: 'user', content: 'B的问题' }])
  expect(localStorage.getItem('tf-user:owner-a:assistant.sessions.v1')).toContain('A的推理')
  expect(localStorage.getItem('tf-user:owner-b:assistant.sessions.v1')).not.toContain('A的推理')
})

it('routes abort notice and streaming=false to the original session when switching to a new session mid-stream', async () => {
  fixtures.customStream = async function* (_body, signal) {
    yield { type: 'delta', content: '半截回答' }
    await new Promise<void>((_resolve, reject) => {
      signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), { once: true })
    })
  }
  const store = await load()
  store.sendMessage('旧会话问题')
  const firstSessionId = store.activeSession()!.id
  await vi.waitFor(() => {
    const msg = store.activeSession()?.messages.find(m => m.role === 'assistant')
    expect(msg && msg.role === 'assistant' ? msg.content : '').toBe('半截回答')
  })

  // 生成中新建会话，中断旧流
  store.newSession()
  const secondSessionId = store.activeSession()!.id
  expect(secondSessionId).not.toBe(firstSessionId)

  await vi.waitFor(() => {
    const saved = JSON.parse(store.storage.getItem('assistant.sessions.v1')!)
    const first = saved.sessions.find((s: any) => s.id === firstSessionId)
    const assistantMsg = first.messages.find((m: any) => m.role === 'assistant')
    expect(assistantMsg.streaming).toBe(false)
    expect(first.messages.some((m: any) => m.role === 'notice' && m.content.includes('已中断'))).toBe(true)
  })
  // 新会话不得被旧流中断提示污染
  expect(store.activeSession()?.messages).toEqual([])
})
