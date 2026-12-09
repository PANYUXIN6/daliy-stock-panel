import { accountStorage } from '@/lib/sessionRuntime'
/**
 * AI 助手前端状态 — 会话/消息/发送编排, useSyncExternalStore 单例 store。
 *
 * 后端无状态, 会话历史仅存 localStorage(最近 20 个会话); 每轮请求把可见的
 * user/assistant 消息回传, 由后端负责截断。工具往返(footprint)只用于本地
 * 展示, 不进入请求历史。
 */
import { useSyncExternalStore } from 'react'
import {
  assistantChatStream,
  decideAssistantAction,
  type AssistantChart,
  type AssistantContext,
  type AssistantEvent,
  type ChatHistoryMessage,
} from './client'

/**
 * running=执行中; awaiting=动作工具等待用户确认; approved/denied=用户已点
 * 确认/拒绝(短暂中间态, 后端 tool_result 随后到达并覆盖为 ok/error)。
 */
export type ToolCallStatus = 'running' | 'awaiting' | 'approved' | 'denied' | 'ok' | 'error'

export interface ToolCallConfirm {
  label: string
  risk: string
}

export interface ToolCallRecord {
  callId: string
  name: string
  args: Record<string, unknown>
  status: ToolCallStatus
  summary?: string
  elapsedMs?: number
  charts?: AssistantChart[]
  confirm?: ToolCallConfirm
}

export type ChatMessage =
  | { id: string; role: 'user'; content: string; ts: number; context?: AssistantContext }
  | { id: string; role: 'assistant'; content: string; ts: number; streaming: boolean; reasoningContent?: string; reasoningContext?: string }
  | { id: string; role: 'footprint'; calls: ToolCallRecord[]; ts: number }
  | { id: string; role: 'error'; kind: string; message: string; hint?: string; ts: number }
  | { id: string; role: 'notice'; content: string; ts: number }

export interface AssistantSession {
  id: string
  title: string
  createdAt: number
  messages: ChatMessage[]
}

interface AssistantState {
  draft?: { text: string; context: AssistantContext }
  sessions: AssistantSession[]
  activeId: string
  open: boolean
  sending: boolean
}

const STORAGE_KEY = 'assistant.sessions.v1'
const MAX_SESSIONS = 20
const MAX_SESSION_MESSAGES = 200
const MAX_INPUT_CHARS = 4000

let state: AssistantState = {
  sessions: [],
  activeId: '',
  open: false,
  sending: false,
}

const listeners = new Set<() => void>()
const toolSuccessListeners = new Set<(name: string) => void>()
let abortController: AbortController | null = null
let pageContext: AssistantContext = {}
const previews = new Map<symbol, AssistantContext>()

export function registerPreview(context: AssistantContext) {
  const key = Symbol()
  previews.set(key, context)
  return () => { previews.delete(key) }
}

export function openAssistantWithDraft(text: string, context: AssistantContext) {
  ensureSession()
  setState({ open: true, draft: { text, context: { ...pageContext, ...context } } }, false)
}

function emit() {
  for (const listener of listeners) listener()
}

function setState(partial: Partial<AssistantState>, persist = true) {
  state = { ...state, ...partial }
  if (persist) persistSessions()
  emit()
}

function persistSessions() {
  try {
    const trimmed = state.sessions
      .slice(0, MAX_SESSIONS)
      .map(session => ({ ...session, messages: session.messages.slice(-MAX_SESSION_MESSAGES) }))
    accountStorage.setItem(STORAGE_KEY, JSON.stringify({ sessions: trimmed, activeId: state.activeId }))
  } catch { /* 存储满/隐私模式时静默降级为内存态 */ }
}

function loadSessions() {
  try {
    const raw = accountStorage.getItem(STORAGE_KEY)
    if (!raw) return
    const parsed = JSON.parse(raw) as { sessions?: AssistantSession[]; activeId?: string }
    if (!Array.isArray(parsed.sessions)) return
    // 旧数据兼容: 只校验结构, 不校验具体消息形状(未知消息渲染为空)。
    const sessions = parsed.sessions.filter(s => s && typeof s.id === 'string' && Array.isArray(s.messages))
    const activeId = parsed.activeId && sessions.some(s => s.id === parsed.activeId)
      ? parsed.activeId
      : sessions[0]?.id ?? ''
    state = { ...state, sessions, activeId }
  } catch { /* 损坏数据视为无历史 */ }
}

function uid(): string {
  return Math.random().toString(36).slice(2, 10) + Date.now().toString(36)
}

export function activeSession(): AssistantSession | null {
  return state.sessions.find(s => s.id === state.activeId) ?? null
}

function ensureSession(): AssistantSession {
  let session = activeSession()
  if (!session) {
    session = { id: uid(), title: '新对话', createdAt: Date.now(), messages: [] }
    setState({ sessions: [session, ...state.sessions], activeId: session.id })
  }
  return session
}

function patchSession(
  sessionId: string,
  patch: (session: AssistantSession) => AssistantSession,
  { persist = true }: { persist?: boolean } = {},
) {
  if (!state.sessions.some(s => s.id === sessionId)) return
  setState({
    sessions: state.sessions.map(s => (s.id === sessionId ? patch(s) : s)),
  }, persist)
}

function patchActiveSession(
  patch: (session: AssistantSession) => AssistantSession,
  options: { persist?: boolean } = {},
) {
  patchSession(state.activeId, patch, options)
}

function appendMessageTo(sessionId: string, message: ChatMessage) {
  patchSession(sessionId, session => ({ ...session, messages: [...session.messages, message] }))
}

/** 发给后端的历史: 仅 user/assistant 且有内容(足迹/错误/提示不入上下文)。 */
function isTextMessage(m: ChatMessage): m is Extract<ChatMessage, { role: 'user' | 'assistant' }> {
  return (m.role === 'user' || m.role === 'assistant') && m.content.trim().length > 0
}

function buildHistory(messages: ChatMessage[]): ChatHistoryMessage[] {
  return messages
    .filter(isTextMessage)
    .map(m => {
      const message: ChatHistoryMessage = { role: m.role, content: m.content }
      if (m.role === 'assistant' && m.reasoningContent !== undefined) {
        message.reasoning_content = m.reasoningContent
        message.reasoning_context = m.reasoningContext
      }
      return message
    })
}

/** 一轮生成的完整编排: 建占位 → 流事件落库 → 终态收敛（按发起时的 sessionId 定向更新）。 */
async function runGeneration(sessionId: string, context: AssistantContext) {
  const targetSession = state.sessions.find(s => s.id === sessionId)
  const history = buildHistory(targetSession?.messages ?? [])
  const assistantId = uid()
  const footprintId = uid()
  appendMessageTo(sessionId, { id: footprintId, role: 'footprint', calls: [], ts: Date.now() })
  appendMessageTo(sessionId, { id: assistantId, role: 'assistant', content: '', ts: Date.now(), streaming: true })

  const controller = new AbortController()
  abortController = controller
  setState({ sending: true })

  try {
    for await (const event of assistantChatStream(
      { messages: history, context },
      controller.signal,
    )) {
      applyEvent(sessionId, event, footprintId, assistantId)
    }
  } catch (error) {
    const aborted = controller.signal.aborted
    const message: ChatMessage = aborted
      ? { id: uid(), role: 'notice', content: '已中断, 可点击重试继续。', ts: Date.now() }
      : { id: uid(), role: 'error', kind: 'network', message: error instanceof Error ? error.message : String(error), ts: Date.now() }
    appendMessageTo(sessionId, message)
  } finally {
    patchSession(sessionId, session => ({
      ...session,
      messages: session.messages.map(m => (m.id === assistantId ? { ...m, streaming: false } : m)),
    }))
    if (abortController === controller) {
      abortController = null
      setState({ sending: false })
    }
  }
}

function applyEvent(sessionId: string, event: AssistantEvent, footprintId: string, assistantId: string) {
  switch (event.type) {
    case 'assistant_context':
      patchSession(sessionId, session => ({
        ...session,
        messages: session.messages.map(m => m.id === assistantId && m.role === 'assistant'
          ? { ...m, reasoningContent: event.reasoning_content ?? undefined,
              reasoningContext: event.reasoning_content == null ? undefined : event.reasoning_context }
          : m),
      }))
      break
    case 'tool_call':
      patchSession(sessionId, session => ({
        ...session,
        messages: session.messages.map(m => m.id === footprintId && m.role === 'footprint'
          ? {
              ...m,
              calls: [...m.calls, {
                callId: event.call_id,
                name: event.name,
                args: event.args ?? {},
                status: 'running' as ToolCallStatus,
              }],
            }
          : m),
      }))
      break
    case 'tool_result':
      patchSession(sessionId, session => ({
        ...session,
        messages: session.messages.map(m => m.id === footprintId && m.role === 'footprint'
          ? {
              ...m,
              calls: m.calls.map(c => c.callId === event.call_id
                ? {
                    ...c,
                    status: event.ok ? 'ok' as ToolCallStatus : 'error' as ToolCallStatus,
                    summary: event.summary,
                    elapsedMs: event.elapsed_ms,
                    charts: event.charts,
                  }
                : c),
            }
          : m),
      }))
      if (event.ok) {
        for (const listener of toolSuccessListeners) listener(event.name)
      }
      break
    case 'action_confirm':
      patchSession(sessionId, session => ({
        ...session,
        messages: session.messages.map(m => m.id === footprintId && m.role === 'footprint'
          ? {
              ...m,
              calls: m.calls.map(c => c.callId === event.call_id
                ? {
                    ...c,
                    status: 'awaiting' as ToolCallStatus,
                    confirm: { label: event.label, risk: event.risk },
                  }
                : c),
            }
          : m),
      }))
      break
    case 'rounds_confirm':
      // 轮次检查点: 以合成足迹记录承载「继续/停止」卡, 决策走同一端点。
      patchSession(sessionId, session => ({
        ...session,
        messages: session.messages.map(m => m.id === footprintId && m.role === 'footprint'
          ? {
              ...m,
              calls: [...m.calls, {
                callId: event.call_id,
                name: '__rounds',
                args: { reached: event.reached },
                status: 'awaiting' as ToolCallStatus,
                confirm: {
                  label: `已连续 ${event.reached} 轮工具调用仍未完成`,
                  risk: '继续将再运行一个周期(至多再 100 轮), 消耗更多时间与 token; 停止则保留已生成内容。',
                },
              }],
            }
          : m),
      }))
      break
    case 'delta':
      // 逐字流式高频到达: 只更新内存态, 由生成结束时的 finally 统一落盘。
      patchSession(sessionId, session => ({
        ...session,
        messages: session.messages.map(m => (m.id === assistantId && m.role === 'assistant'
          ? { ...m, content: m.content + event.content }
          : m)),
      }), { persist: false })
      break
    case 'error':
      appendMessageTo(sessionId, { id: uid(), role: 'error', kind: event.kind, message: event.message, hint: event.hint, ts: Date.now() })
      break
    case 'notice':
      appendMessageTo(sessionId, { id: uid(), role: 'notice', content: event.message, ts: Date.now() })
      break
    case 'done':
      // 流结束: 仍处于 awaiting 的确认(后端超时未执行)收敛为已取消, 卡片不再悬挂。
      patchSession(sessionId, session => ({
        ...session,
        messages: session.messages.map(m => m.role === 'footprint'
          ? { ...m, calls: m.calls.map(c => (c.status === 'awaiting' ? { ...c, status: 'denied' as ToolCallStatus } : c)) }
          : m),
      }))
      break
    default:
      break
  }
}

// ===== 对外动作 =====

export function sendMessage(textRaw: string, context?: AssistantContext) {
  const text = textRaw.trim().slice(0, MAX_INPUT_CHARS)
  if (!text || state.sending) return
  const session = ensureSession()
  if (!session.messages.length) {
    patchSession(session.id, s => ({ ...s, title: text.slice(0, 16) }))
  }
  setState({ draft: undefined }, false)
  const submittedContext = context ?? { ...pageContext, ...Array.from(previews.values()).at(-1) }
  appendMessageTo(session.id, { id: uid(), role: 'user', content: text, ts: Date.now(), context: submittedContext })
  void runGeneration(session.id, submittedContext)
}

/** 重试: 丢弃最后一个 user 消息之后的失败产物, 用同一上下文重新生成。 */
export function retryLast() {
  if (state.sending) return
  const session = activeSession()
  if (!session) return
  const messages = session.messages
  const lastUserIdx = findLastIndex(messages, m => m.role === 'user')
  if (lastUserIdx < 0) return
  patchSession(session.id, s => ({ ...s, messages: s.messages.slice(0, lastUserIdx + 1) }))
  const last = messages[lastUserIdx]
  if (last.role === 'user') void runGeneration(session.id, last.context ?? pageContext)
}

export function stopSending() {
  abortController?.abort()
}

export function openAssistant() {
  setState({ open: true }, false)
  ensureSession()
}

export function closeAssistant() {
  setState({ open: false, draft: undefined }, false)
}

export function toggleAssistant() {
  if (state.open) closeAssistant()
  else openAssistant()
}

export function newSession() {
  if (state.sending) {
    stopSending()
    abortController = null
  }
  const session: AssistantSession = { id: uid(), title: '新对话', createdAt: Date.now(), messages: [] }
  setState({ draft: undefined, sending: false, sessions: [session, ...state.sessions].slice(0, MAX_SESSIONS), activeId: session.id })
}

export function selectSession(id: string) {
  if (id === state.activeId) return
  if (state.sending) {
    stopSending()
    abortController = null
  }
  setState({ draft: undefined, sending: false, activeId: id }, false)
}

export function deleteSession(id: string) {
  const stopping = state.sending && id === state.activeId
  if (stopping) {
    stopSending()
    abortController = null
  }
  const sessions = state.sessions.filter(s => s.id !== id)
  const activeId = id === state.activeId ? sessions[0]?.id ?? '' : state.activeId
  setState({
    sessions,
    activeId,
    sending: stopping ? false : state.sending,
    draft: activeId === state.activeId ? state.draft : undefined,
  })
}

/** 确认卡按钮: POST 决策并立刻反馈; 后端随后以 tool_result 终态覆盖该记录。 */
export async function decideAction(callId: string, approve: boolean) {
  patchConfirmStatus(callId, approve ? 'approved' : 'denied')
  try {
    await decideAssistantAction(callId, approve)
  } catch {
    // 会话已断/确认过期: 本地收敛为拒绝态, 由 tool_result(或界面)呈现结果
    patchConfirmStatus(callId, 'denied')
  }
}

function patchConfirmStatus(callId: string, status: ToolCallStatus) {
  patchActiveSession(session => ({
    ...session,
    messages: session.messages.map(m => m.role === 'footprint'
      ? { ...m, calls: m.calls.map(c => (c.callId === callId ? { ...c, status } : c)) }
      : m),
  }))
}

/** 页面上下文由插槽组件上报(仅影响后续轮次), 用户可见于足迹中由后端回显。 */
export function setPageContext(context: AssistantContext) {
  pageContext = context
}

function findLastIndex<T>(items: T[], predicate: (item: T) => boolean): number {
  for (let i = items.length - 1; i >= 0; i -= 1) {
    if (predicate(items[i])) return i
  }
  return -1
}

// ===== React 绑定 =====

/** 实时工具成功事件由宿主处理缓存刷新，不从持久化足迹重放。 */
export function subscribeToolSuccess(listener: (name: string) => void) {
  toolSuccessListeners.add(listener)
  return () => { toolSuccessListeners.delete(listener) }
}

function subscribe(listener: () => void) {
  listeners.add(listener)
  return () => listeners.delete(listener)
}

export function useAssistantStore(): AssistantState {
  return useSyncExternalStore(subscribe, () => state, () => state)
}

export function useAssistantSelector<T>(selector: (s: AssistantState) => T): T {
  const getSnapshot = () => selector(state)
  return useSyncExternalStore(subscribe, getSnapshot, getSnapshot)
}

loadSessions()
