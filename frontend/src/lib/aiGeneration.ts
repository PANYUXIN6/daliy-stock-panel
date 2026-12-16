import { isSessionLocked, sessionFetch } from './sessionRuntime'

export type AiFeature = 'assistant' | 'stock_analysis' | 'financial_analysis' | 'market_recap' | 'concept_rotation' | 'industry_rotation'

export interface AiCredits {
  period: string
  role: 'guest' | 'admin'
  unlimited: boolean
  using_personal_key?: boolean
  requires_personal_key?: boolean
  key_configured?: boolean
  features: Record<AiFeature, { available: boolean; reason: string | null }>
}

type CreditsEvent = { type: 'snapshot'; credits: AiCredits } | { type: 'refresh' }
const listeners = new Set<(event: CreditsEvent) => void>()

function requestId() {
  if (typeof crypto.randomUUID === 'function') return crypto.randomUUID()
  // 局域网 HTTP 页面中 randomUUID 可能不可用，getRandomValues 仍可用。
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6] & 0x0f) | 0x40
  bytes[8] = (bytes[8] & 0x3f) | 0x80
  const hex = [...bytes].map(byte => byte.toString(16).padStart(2, '0')).join('')
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
}

function publish(event: CreditsEvent) {
  if (!isSessionLocked()) for (const listener of listeners) listener(event)
}

export function subscribeAiCredits(listener: (event: CreditsEvent) => void) {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

export async function fetchAiCredits(signal?: AbortSignal): Promise<AiCredits> {
  const response = await sessionFetch('/api/ai/credits', { signal })
  if (!response.ok) {
    let message = 'AI 配置状态暂时无法读取，请稍后重试'
    try { const body = await response.json(); if (typeof body.detail === 'string') message = body.detail } catch { /* 使用默认文案 */ }
    throw new Error(message)
  }
  return response.json() as Promise<AiCredits>
}

/** 每个显式任务只生成一个请求标识，内部工具轮次与重试沿用后端任务。 */
export async function* runAiGeneration<T>(
  feature: AiFeature,
  generate: (headers: Record<string, string>) => AsyncGenerator<T>,
  signal?: AbortSignal,
): AsyncGenerator<T> {
  try {
    const credits = await fetchAiCredits(signal)
    if (signal?.aborted) throw new DOMException('已取消生成', 'AbortError')
    publish({ type: 'snapshot', credits })
    const access = credits.features[feature]
    if (!access?.available) throw new Error(access?.reason || '当前 AI 功能不可用')
    const headers = { 'X-AI-Request-ID': requestId() }
    for await (const event of generate(headers)) {
      yield event
    }
  } finally {
    publish({ type: 'refresh' })
  }
}
