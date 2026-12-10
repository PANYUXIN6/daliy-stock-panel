// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { expect, it, vi } from 'vitest'

vi.mock('./api', () => ({
  friendlyStreamError: (s: string) => s,
}))

import { createAiAnalysisStore, normalizeAiError } from './createAiAnalysisStore'

it('handles bubble filtering, max active limit, normalizeAiError, cancelTask and clearFinishedTasks', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const signals: (AbortSignal | undefined)[] = []
  let releaseFirst!: () => void
  const firstGate = new Promise<void>(resolve => { releaseFirst = resolve })

  const store = createAiAnalysisStore<
    { summary?: string },
    { id: string; symbol: string; name: string; focus: string; content: string; created_at: string },
    { type: 'meta' | 'delta' | 'error' | 'done' | 'ping'; summary?: string; content?: string; message?: string; archived?: boolean; report_id?: string }
  >({
    idPrefix: 't_',
    maxActive: 1,
    listReports: async () => ({ reports: [] }),
    deleteReportApi: async () => ({ ok: true }),
    extractMeta: chunk => ({ summary: chunk.summary }),
    async *analyzeStream(_symbol, _focus, signal) {
      signals.push(signal)
      yield { type: 'meta', summary: '概览' }
      yield { type: 'delta', content: '片段' }
      await firstGate
      yield { type: 'done', report_id: 'r1' }
    },
  })

  let bubbles: ReturnType<typeof store.useBubbleTasks> = []
  function Probe() { bubbles = store.useBubbleTasks(); return null }
  const root = createRoot(document.createElement('div'))
  try {
    await act(async () => root.render(<Probe />))
    let firstId = ''
    await act(async () => { firstId = (await store.startAnalysis('600000.SH', '浦发')).id! })
    // 前台打开时不重复出现在气泡中
    expect(bubbles).toHaveLength(0)
    // 超出并发上限时拒绝新建
    const blocked = await store.startAnalysis('000001.SZ', '平安')
    expect(blocked.error).toContain('不能超过 1 个')
    // 最小化后出现在气泡中
    await act(async () => store.minimizeDialog())
    expect(bubbles.map(b => b.id)).toEqual([firstId])
    // 取消任务应触发 AbortSignal 并移除任务
    await act(async () => store.cancelTask(firstId))
    expect(signals[0]?.aborted).toBe(true)
    expect(bubbles).toHaveLength(0)

    // 释放 gate 后新任务可完成，clearFinishedTasks 清理不在前台的完成任务
    releaseFirst()
    let secondId = ''
    await act(async () => { secondId = (await store.startAnalysis('000001.SZ', '平安')).id! })
    await act(async () => store.closeDialog())
    expect(bubbles.map(b => b.id)).toEqual([secondId])
    await act(async () => store.clearFinishedTasks())
    expect(bubbles).toHaveLength(0)
    expect(normalizeAiError('invalid API Key')).toContain('设置 → AI')
  } finally {
    await act(async () => root.unmount())
  }
})
