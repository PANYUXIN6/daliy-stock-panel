// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { PipelineJob } from '@/lib/api'
import { ActiveJobCard, STAGE_LABELS } from './ActiveJobCard'
import { HistoryRow } from './SectionTitle'

let host: HTMLDivElement
let root: ReturnType<typeof createRoot>
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-10-21T08:01:05Z'))
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
})
afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  vi.useRealTimers()
})
function job(overrides: Partial<PipelineJob> = {}): PipelineJob {
  return { id: 'job-1', status: 'running', stage: 'compute_enriched', progress: 70, stage_pct: 33, started_at: '2026-10-21T08:00:00Z', finished_at: null, duration_s: null, result: null, error: null, log: [], ...overrides }
}
async function render(value: PipelineJob, onDismiss?: () => void) {
  await act(async () => root.render(<ActiveJobCard job={value} onDismiss={onDismiss} />))
}

it('独立显示并行子任务状态、批次消息和耗时，不把预取成功当整个任务完成', async () => {
  await render(job({ tasks: {
    compute_enriched: { label: '计算技术指标', status: 'running', progress: 33, started_at: '2026-10-21T08:00:00Z', last_progress_at: '2026-10-21T08:01:00Z', message: '指标批次 1/3' },
    prefetch_index: { label: 'prefetch_index', status: 'succeeded', progress: 100, duration_s: 2.4 },
    prefetch_industry: { label: '预取行业分类', status: 'pending', progress: 0 },
  }, last_progress_at: '2026-10-21T08:01:00Z' }))
  const rows = [...host.querySelectorAll('[aria-label="各项任务进度"] li')]
  expect(rows).toHaveLength(3)
  expect(rows[0].textContent).toContain('运行中 33%')
  expect(rows[0].textContent).toContain('指标批次 1/3')
  expect(rows[0].textContent).toContain('已用 1m 5s')
  expect(rows[0].textContent).toContain('更新于')
  expect(rows[1].textContent).toContain('完成')
  expect(rows[1].textContent).toContain('预取核心指数')
  expect(host.textContent).not.toContain('prefetch_index')
  expect(rows[1].textContent).toContain('耗时 2s')
  expect(rows[2].textContent).toContain('等待中')
  const help = host.querySelector<HTMLButtonElement>('button[aria-label="总体进度口径"]')!
  expect(host.textContent).not.toContain('总体进度按阶段推进')
  await act(async () => help.click())
  expect(document.getElementById(help.getAttribute('aria-describedby')!)?.textContent).toContain('总体进度按阶段推进，不代表剩余时间')
  expect(host.textContent).toContain('5 秒前')
  await act(async () => vi.advanceTimersByTime(2000))
  expect(host.textContent).toContain('7 秒前')
})

it('失败和取消保持不同语义，错误及子任务错误可见，结束后可主动关闭', async () => {
  const dismiss = vi.fn()
  await render(job({ status: 'failed', error: '当日日线不齐', tasks: { sync_daily: { status: 'failed', error: '缺少 3 只股票' } } }), dismiss)
  expect(host.textContent).toContain('当日日线不齐')
  expect(host.textContent).toContain('缺少 3 只股票')
  expect(host.textContent).not.toContain('已取消')
  await render(job({ status: 'failed', error: '用户手动取消', outcome: 'cancelled' }), dismiss)
  expect(host.textContent).toContain('已取消')
  await act(async () => (host.querySelector('[aria-label="关闭任务详情"]') as HTMLButtonElement).click())
  expect(dismiss).toHaveBeenCalledOnce()
})

it('兼容没有子任务的历史记录并展示阶段耗时', async () => {
  await render(job({ status: 'succeeded', duration_s: 12, stage_timings: { sync_index: 4, compute_regime: 8 }, result: { minute_rows: 0, skipped_stages: ['sync_minute'] } }))
  expect(host.textContent).toContain('同步核心指数与 ETF · 4s')
  expect(host.textContent).toContain('计算市场环境与情绪周期 · 8s')
  expect(host.textContent).toContain('跳过')
})

it('新增管道阶段均有中文名称', () => {
  for (const stage of ['sync_index', 'verify_postmarket', 'sync_classifications', 'compute_regime', 'compute_mainline', 'paper_settle', 'sync_index_minute', 'depth_finalize', 'sync_boards', 'publish_review']) {
    expect(STAGE_LABELS[stage]).toMatch(/[\u4e00-\u9fff]/)
  }
  expect(STAGE_LABELS.sync_index_minute).toBe('核验并补采核心指数分钟 K')
})

it.each([
  [true, true, 500, 500, '情绪雷达六项历史已齐备'],
  [true, false, 256, 493, '各项有效 256–493 / 500 日'],
  [true, false, 500, 500, '历史样本已齐，当前部分指标仍不可计算'],
  [false, false, 256, 493, '该日尚未确认正式收盘数据'],
] as const)('完成后明确展示雷达就绪或未就绪原因 %s/%s', async (complete, ready, min, max, message) => {
  await render(job({ status: 'succeeded', result: { analysis: {
    as_of: '2026-11-04', is_complete_day: complete, radar_ready: ready,
    radar_history_min: min, radar_history_max: max,
  } } }))
  expect(host.textContent).toContain('行情与关联分析已更新 · 2026-11-04')
  expect(host.textContent).toContain(message)
})

it('历史记录以取消文案和中性图标展示用户取消', async () => {
  const value = job({ status: 'failed', outcome: 'cancelled', error: '用户手动取消' })
  await act(async () => root.render(<HistoryRow job={value} onClick={() => {}} />))
  expect(host.textContent).toContain('已取消：用户手动取消')
  expect(host.querySelector('svg')?.getAttribute('class')).toContain('text-muted')
  expect(host.textContent).not.toContain('数据同步失败')
})

it('按组数展示核心指数分钟核验补采摘要、超时提示与缺口明细，不展示混淆行数', async () => {
  await render(job({
    status: 'succeeded',
    result: {
      index_minute: {
        status: 'partial',
        as_of: '2026-10-21',
        days: ['2026-10-14', '2026-10-15', '2026-10-16', '2026-10-19', '2026-10-20', '2026-10-21'],
        expected_pairs: 24,
        initially_complete: 21,
        repaired_pairs: 2,
        still_missing: 1,
        timed_out: true,
        gaps: [{ symbol: '000001.SH', date: '2026-10-14', reason: '分钟不完整' }],
      },
    },
  }))
  expect(host.textContent).toContain('核心指数分钟数据：应核验 24 组，原有完整 21 组，补齐 2 组，仍缺 1 组')
  expect(host.textContent).toContain('时间预算耗尽')
  expect(host.textContent).not.toContain('部分补采出现异常')
  expect(host.textContent).toContain('000001.SH · 2026-10-14 · 分钟不完整')
  expect(host.textContent).not.toMatch(/\d+\s*行/)
})

it('核心指数分钟阶段跳过或异常降级时给出明确提示', async () => {
  await render(job({
    status: 'succeeded',
    result: {
      index_minute: {
        status: 'skipped',
        expected_pairs: 0,
        initially_complete: 0,
        repaired_pairs: 0,
        still_missing: 0,
        timed_out: false,
        gaps: [],
        reason: '当前数据源不支持分钟数据',
      },
    },
  }))
  expect(host.textContent).toContain('核心指数分钟数据：已跳过（当前数据源不支持分钟数据）')
  expect(host.textContent).not.toContain('应核验 0 组')
  expect(host.textContent).not.toContain('部分补采出现异常')

  await render(job({
    status: 'succeeded',
    result: {
      index_minute: {
        status: 'error',
        expected_pairs: 0,
        initially_complete: 0,
        repaired_pairs: 0,
        still_missing: 0,
        timed_out: false,
        gaps: [],
        reason: '本地交易日历暂不可用',
      },
    },
  }))
  expect(host.textContent).toContain('核心指数分钟数据：核验异常已降级放行（本地交易日历暂不可用）')
  expect(host.textContent).not.toContain('应核验 0 组')
  expect(host.textContent).not.toContain('部分补采出现异常')
})

it('部分补采成功但后续写盘异常时同时保留组数摘要、缺口明细与异常原因', async () => {
  await render(job({
    status: 'succeeded',
    result: {
      index_minute: {
        status: 'partial',
        as_of: '2026-10-21',
        days: ['2026-10-20', '2026-10-21'],
        expected_pairs: 8,
        initially_complete: 0,
        repaired_pairs: 4,
        still_missing: 4,
        timed_out: false,
        gaps: [
          { symbol: '000001.SH', date: '2026-10-20', reason: '分钟不完整' },
          { symbol: '399001.SZ', date: '2026-10-20', reason: '分钟不完整' },
          { symbol: '399006.SZ', date: '2026-10-20', reason: '分钟不完整' },
          { symbol: '000688.SH', date: '2026-10-20', reason: '分钟不完整' },
        ],
        reason: '2026-10-20 写盘失败：disk full',
      },
    },
  }))
  expect(host.textContent).toContain('核心指数分钟数据：应核验 8 组，原有完整 0 组，补齐 4 组，仍缺 4 组')
  expect(host.textContent).toContain('部分补采出现异常，已保留已补齐数据并放行后续流程：2026-10-20 写盘失败：disk full')
  expect(host.textContent).toContain('查看剩余缺口明细（4 组）')
  expect(host.textContent).toContain('000001.SH · 2026-10-20 · 分钟不完整')
  expect(host.textContent).not.toContain('时间预算耗尽')
  expect(host.textContent).not.toContain('核验异常已降级放行')
  expect(host.textContent).not.toMatch(/\d+\s*行/)
})
