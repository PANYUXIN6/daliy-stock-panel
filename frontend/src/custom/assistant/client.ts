import { sessionFetch } from '@/lib/sessionRuntime'
import { runAiGeneration } from '@/lib/aiGeneration'
import { streamNdjson } from '@/lib/api/stream'
/**
 * AI 助手自包含 HTTP 客户端 — 状态/快捷指令查询 + 复用共享 NDJSON 流式解析。
 *
 * 协议与后端 `app/custom/assistant/__init__.py` 的注释一一对应;
 * 未知事件类型(如 ping)静默忽略。
 */

export interface AssistantStatus {
  configured: boolean
  provider: string
  model: string
  supports_tools: boolean
}

export interface QuickSuggest {
  id: string
  label: string
  prompt: string
  /** 分组标题 — 空会话页按组分区展示 */
  group?: string
}

/** 工具附带的可绘图数据 — 来自工具真实返回, 非模型生成(结果可核对)。 */
export type AssistantChart =
  | {
      kind: 'daily_kline'
      bull_bear_line?: (number | null)[]
      active_box?: { lower: number; upper: number; start_date?: string; end_date?: string } | null
      symbol: string
      name?: string
      /** [date, open, high, low, close, volume] 按日期升序, 后端封顶 120 根 */
      points: [string, number, number, number, number, number][]
    }
  | {
      kind: 'intraday'
      symbol: string
      name?: string
      /** 昨收基准价(反推值), 用于画基准虚线与涨跌着色 */
      prev_close?: number
      /** [HH:MM, price, volume] 按时间升序, 后端封顶 240 点 */
      points: [string, number, number][]
    }

export type AssistantEvent =
  | { type: 'notice'; message: string }
  | { type: 'tool_call'; call_id: string; name: string; args: Record<string, unknown> }
  | { type: 'tool_result'; call_id: string; name: string; ok: boolean; summary: string; elapsed_ms: number; charts?: AssistantChart[] }
  | { type: 'action_confirm'; call_id: string; name: string; label: string; risk: string; expires_in: number }
  | { type: 'rounds_confirm'; call_id: string; reached: number; expires_in: number }
  | { type: 'delta'; content: string }
  | { type: 'assistant_context'; reasoning_content: string | null; reasoning_context: string }
  | { type: 'error'; kind: string; message: string; hint?: string }
  | { type: 'done' }
  | { type: 'ping' }

export interface ChatHistoryMessage {
  role: 'user' | 'assistant'
  content: string
  reasoning_content?: string
  reasoning_context?: string
}

export interface AssistantContext {
  name?: string
  report_date?: string
  page?: string
  symbol?: string
}

async function requestJson<T>(path: string): Promise<T> {
  const res = await sessionFetch(path)
  if (!res.ok) throw new Error(`AI 助手接口请求失败: ${res.status}`)
  return res.json() as Promise<T>
}

export function fetchAssistantStatus(): Promise<AssistantStatus> {
  return requestJson<AssistantStatus>('/api/custom/assistant/status')
}

export function fetchAssistantSuggests(): Promise<QuickSuggest[]> {
  return requestJson<{ suggests: QuickSuggest[] }>('/api/custom/assistant/suggests')
    .then(body => body.suggests)
}

/** 动作工具确认卡回调: approve=false 拒绝执行(后端超时同样视为拒绝)。 */
export async function decideAssistantAction(callId: string, approve: boolean): Promise<void> {
  const res = await sessionFetch(`/api/custom/assistant/actions/${callId}/decision`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ approve }),
  })
  try {
    if (!res.ok) throw new Error(`确认请求失败: ${res.status}`)
  } finally {
    void res.body?.cancel()
  }
}

/** 对话主入口: POST NDJSON, 逐行 yield 事件; signal 支持中断。 */
export async function* assistantChatStream(
  body: { messages: ChatHistoryMessage[]; context?: AssistantContext },
  signal?: AbortSignal,
): AsyncGenerator<AssistantEvent> {
  yield* runAiGeneration(
    'assistant',
    creditHeaders => streamNdjson<AssistantEvent>('/api/custom/assistant/chat', body, {
      headers: creditHeaders,
      signal,
      quiet: true,
      fallbackError: res => `AI 助手请求失败: ${res.status}`,
    }),
    signal,
  )
}
