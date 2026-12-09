// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, expect, it, vi } from 'vitest'
import { api } from '@/lib/api'
import { RpsRotationDialog } from './RpsRotationDialog'

vi.mock('@/lib/useAiCredits', () => ({
  useAiFeature: () => ({ available: true, priceLabel: '5 点', reason: '' }),
}))
vi.mock('@/components/AiCreditHint', () => ({ AiCreditHint: () => null }))
vi.mock('@/components/financials/MarkdownRenderer', () => ({ MarkdownRenderer: ({ content }: { content: string }) => <div>{content}</div> }))

let root: Root | undefined
let host: HTMLDivElement | undefined
let client: QueryClient | undefined

afterEach(async () => {
  if (root) await act(async () => root!.unmount())
  host?.remove()
  client?.clear()
  vi.restoreAllMocks()
})

it('关闭弹窗或切换天数时通过 AbortController 中止在途 AI SSE 流', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.spyOn(api, 'rpsRotation').mockResolvedValue({ dates: ['2026-10-20'], columns: { '2026-10-20': [['算力', 0.03]] }, concept_count: 1 })
  let capturedSignal: AbortSignal | undefined
  let returned = false

  vi.spyOn(api, 'rotationAnalyzeStream').mockImplementation((...args: unknown[]) => {
    capturedSignal = args[4] as AbortSignal | undefined
    const gen = (async function* () {
      try {
        yield { type: 'delta' as const, content: '首段分析' }
        await new Promise<void>((_resolve, reject) => {
          capturedSignal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true })
        })
      } finally {
        returned = true
      }
    })()
    return gen
  })

  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)

  await act(async () => {
    root!.render(
      <QueryClientProvider client={client!}>
        <RpsRotationDialog onClose={() => {}} />
      </QueryClientProvider>,
    )
    await new Promise(resolve => setTimeout(resolve, 10))
  })

  const runBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('生成分析'))!
  await act(async () => {
    runBtn.click()
    await new Promise(resolve => setTimeout(resolve, 10))
  })

  expect(capturedSignal).toBeDefined()
  expect(capturedSignal!.aborted).toBe(false)
  expect(host.textContent).toContain('首段分析')

  // 卸载弹窗触发 abort
  await act(async () => { root!.unmount() })
  root = undefined
  expect(capturedSignal!.aborted).toBe(true)
  expect(returned).toBe(true)
})
