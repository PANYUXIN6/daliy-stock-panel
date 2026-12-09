import { sessionFetch } from '@/lib/sessionRuntime'
import { toast } from '@/components/Toast'

// 后端 API 基础客户端 — 全项目统一请求封装
// Dev: Vite 按启动脚本解析出的 BACKEND_HOST/BACKEND_PORT 代理 /api
// Prod: 同源 (FastAPI 托管前端 dist)

export const BASE = ''

export type RequestOptions = RequestInit & {
  responseType?: 'json' | 'blob'
  /** 为 true 时不弹错误 toast（由调用方自行汇总提示，如多图串行队列） */
  quiet?: boolean
  /** 请求超时毫秒数; null 关闭。显式设置时与调用方 signal 同时生效。默认 30s — 后端依赖 polars, 偶发挂起时无超时
   *  会占满浏览器同源连接池, 拖垮整页所有请求 (表现为全部排队"已停止")。 */
  timeoutMs?: number | null
}

export class ApiError extends Error {
  readonly status: number

  constructor(message: string, status: number) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

/**
 * 把浏览器 fetch 抛出的裸网络错误文案翻译成可操作的提示。
 * 各浏览器文案不同: Chrome "Failed to fetch" / Safari "network error" / "Load failed"。
 * 典型根因: 后端等 AI 首包期间流式连接被代理/网关按空闲超时切断, 或 AI 服务繁忙。
 */
export function friendlyStreamError(message: string | undefined | null): string {
  if (!message) return ''
  if (/failed to fetch|network error|load failed|networkerror/i.test(message)) {
    return '网络连接中断: 通常是 AI 服务繁忙, 或代理/网关超时切断了长连接, 请重试'
  }
  return message
}

export const DEFAULT_REQUEST_TIMEOUT_MS = 30_000
/** 同步计算型接口 (回测/筛选等) 的放宽超时: 合法耗时可能远超轮询类接口。 */
export const COMPUTE_REQUEST_TIMEOUT_MS = 300_000
/** 扩展数据拉取类长请求: 跟随后端配置的单次超时 (timeoutSeconds, 默认 30s) + 10s 解析/写盘缓冲。
 *  浏览器端 fetch 默认 30s abort 会先于后端超时触发, 大响应接口 (如全量集合竞价
 *  /day, 后端超时 120s) 必须把这层同步放宽。 */
export const extPullTimeoutMs = (timeoutSeconds?: number) => (timeoutSeconds ?? 30) * 1000 + 10_000

/** 从错误响应体 JSON 中提取 detail / message（兼容 FastAPI 422 校验数组）。 */
export function extractErrorDetail(text: string): string {
  try {
    const j = JSON.parse(text)
    const raw = j.detail ?? j.message ?? ''
    if (Array.isArray(raw)) {
      return raw.map((e: any) => e?.msg || String(e)).join('; ')
    }
    if (typeof raw === 'string') return raw
    if (raw && typeof raw === 'object') return JSON.stringify(raw)
  } catch { /* ignore */ }
  return ''
}

export async function request<T>(path: string, init?: RequestOptions): Promise<T> {
  const { quiet, responseType = 'json', timeoutMs = DEFAULT_REQUEST_TIMEOUT_MS, ...fetchInit } = init ?? {}
  const isFormData = fetchInit.body instanceof FormData
  const headers: Record<string, string> = {}
  if (!isFormData) headers['Content-Type'] = 'application/json'
  // 合并调用方传入的 headers (此前会被整体覆盖丢弃)
  Object.assign(headers, fetchInit.headers as Record<string, string> | undefined)
  // 自带 signal 时默认沿用调用方控制；显式指定 timeoutMs 则同时保留超时。
  const ctl = timeoutMs == null || (fetchInit.signal && init?.timeoutMs === undefined) ? undefined : new AbortController()
  const signal = ctl && fetchInit.signal ? AbortSignal.any([ctl.signal, fetchInit.signal]) : ctl?.signal ?? fetchInit.signal
  const timeoutSeconds = Math.round((timeoutMs ?? DEFAULT_REQUEST_TIMEOUT_MS) / 1000)
  let timer: number | undefined
  if (ctl && timeoutMs != null) timer = window.setTimeout(() => ctl.abort(), timeoutMs)
  let res: Response
  try {
    res = await sessionFetch(`${BASE}${path}`, {
      ...fetchInit,
      headers,
      signal,
    })
  } catch (err) {
    if (ctl?.signal.aborted && !fetchInit.signal?.aborted && err instanceof DOMException && err.name === 'AbortError') {
      const msg = `请求超时（${timeoutSeconds}s）· ${path.split('?')[0]}`
      if (!quiet) toast(msg, 'error')
      throw new ApiError(msg, 0)
    }
    throw err
  } finally {
    if (timer !== undefined) window.clearTimeout(timer)
  }
  if (!res.ok) {
    let detail = ''
    try {
      detail = extractErrorDetail(await res.text())
    } catch { /* ignore */ }
    const msg = detail || `${res.status} ${res.statusText}`
    // 401 (未登录/会话过期) 不弹 toast — 由全局认证拦截器统一跳登录页, 避免刷屏
    if (res.status !== 401 && !quiet) toast(msg, 'error')
    throw new ApiError(msg, res.status)
  }
  return (responseType === 'blob' ? res.blob() : res.json()) as Promise<T>
}

export interface KlineBatchResponse<T> {
  data: Record<string, T[]>
  full_minute_local?: boolean
  incremental?: boolean
}

/** 日线与分钟共享有界串行请求；任一块失败时保留查询层上一份完整结果。 */
export async function requestKlineBatch<T>(path: string, symbols: string[], body: object, signal?: AbortSignal): Promise<KlineBatchResponse<T>> {
  const unique = [...new Set(symbols)]
  const result: KlineBatchResponse<T> = { data: {} }
  for (let i = 0; i < unique.length; i += 400) {
    if (signal?.aborted) throw new DOMException('请求已取消', 'AbortError')
    const part = await request<KlineBatchResponse<T>>(path, {
      method: 'POST', body: JSON.stringify({ ...body, symbols: unique.slice(i, i + 400) }), signal,
      timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS,
    })
    Object.assign(result.data, part.data)
    for (const key of ['full_minute_local', 'incremental'] as const) {
      if (part[key] !== undefined) result[key] = (result[key] ?? true) && part[key]
    }
  }
  return result
}
