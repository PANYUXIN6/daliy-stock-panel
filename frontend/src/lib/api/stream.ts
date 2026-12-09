import { sessionFetch } from '@/lib/sessionRuntime'
import { toast } from '@/components/Toast'
import { BASE, extractErrorDetail } from './client'

export interface StreamNdjsonOptions {
  signal?: AbortSignal
  headers?: Record<string, string>
  /** 为 true 时非 401 错误也不弹 toast（例如由调用方在界面内展示错误消息） */
  quiet?: boolean
  /** 响应体未提供 detail/message 时的兜底错误文案 */
  fallbackError?: (res: Response) => string
}

/**
 * 统一 NDJSON 流式 POST 请求解析器。
 * - 支持 AbortSignal 透传与取消安全解锁
 * - 401 响应静默（不弹 toast），其余 HTTP 错误按 quiet 控制提示
 * - 读取循环结束时调用 decoder.decode() 刷出多字节 UTF-8 尾部并解析残余行
 */
export async function* streamNdjson<T>(
  path: string,
  body: unknown,
  options?: StreamNdjsonOptions,
): AsyncGenerator<T> {
  const { signal, headers, quiet = false, fallbackError } = options ?? {}
  const res = await sessionFetch(`${BASE}${path}`, {
    method: 'POST',
    signal,
    headers: { 'Content-Type': 'application/json', ...headers },
    body: JSON.stringify(body),
  })
  if (!res.ok) {
    let detail = ''
    try {
      detail = extractErrorDetail(await res.text())
    } catch { /* ignore */ }
    const msg = detail || (fallbackError ? fallbackError(res) : `${res.status} ${res.statusText}`)
    if (res.status !== 401 && !quiet) toast(msg, 'error')
    throw new Error(msg)
  }
  if (!res.body) throw new Error('响应无 body')

  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  let buf = ''
  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      buf += decoder.decode(value, { stream: true })
      const lines = buf.split('\n')
      buf = lines.pop() ?? ''
      for (const line of lines) {
        const parsed = parseNdjsonLine<T>(line)
        if (parsed !== null) yield parsed
      }
    }
    buf += decoder.decode()
    const tail = parseNdjsonLine<T>(buf)
    if (tail !== null) yield tail
  } finally {
    // 包括显式取消及调用方提前退出；已中止的 fetch 可能令 cancel 拒绝，仍须解锁。
    try { await reader.cancel() } catch { /* 连接已关闭 */ }
    reader.releaseLock()
  }
}

function parseNdjsonLine<T>(line: string): T | null {
  const text = line.trim()
  if (!text) return null
  try {
    return JSON.parse(text) as T
  } catch {
    return null
  }
}
