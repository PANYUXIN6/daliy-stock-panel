// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { RecapPipelineArchive, RecapPipelineStreamEvent } from '@/lib/api'
import { Review } from './Review'
import { getRecapPipelineState, resetRecapPipelineStore } from '@/lib/recapPipelineStore'
import { AuthContext } from '@/lib/auth'
import { creditsFixture, guestUser } from '@/test/aiCredits'

const mocks = vi.hoisted(() => ({
  recapInit: vi.fn(),
  dragonTiger: vi.fn(),
  publication: vi.fn(),
  updatePush: vi.fn(),
  credits: vi.fn(),
  pipelineArchive: vi.fn(),
  pipelineDates: vi.fn(),
  pipelinePush: vi.fn(),
  memoriesList: vi.fn(),
  memoriesDistill: vi.fn(),
  memoriesBatchCreate: vi.fn(),
  updateAutoRun: vi.fn(),
  runPipeline: vi.fn(),
  runStream: vi.fn(),
  rerunStage: vi.fn(),
  rerunStream: vi.fn(),
  realRunPipeline: null as null | typeof import('@/lib/recapPipelineStore').startRecapPipelineRun,
  realRerunStage: null as null | typeof import('@/lib/recapPipelineStore').startRecapPipelineRerun,
}))

vi.mock('@/lib/api', () => ({
  api: {
    recapInit: mocks.recapInit,
    reviewPublication: mocks.publication,
    updateReviewPush: mocks.updatePush,
    dragonTiger: mocks.dragonTiger,
    aiCredits: mocks.credits,
    recapPipelineArchive: mocks.pipelineArchive,
    recapPipelineDates: mocks.pipelineDates,
    recapPipelinePush: mocks.pipelinePush,
    recapPipelineRunStream: mocks.runStream,
    recapPipelineRerunStream: mocks.rerunStream,
    recapMemoriesList: mocks.memoriesList,
    recapMemoriesDistill: mocks.memoriesDistill,
    recapMemoriesBatchCreate: mocks.memoriesBatchCreate,
    updateRecapPipelineAutoRun: mocks.updateAutoRun,
  },
  friendlyStreamError: (s: string) => s,
}))
vi.mock('@/lib/useSharedQueries', () => ({ usePreferences: () => ({ data: { recap_pipeline_auto_run: { enabled: false, owner_id: null } } }) }))
vi.mock('@/components/StockPreviewDialog', () => ({ StockPreviewDialog: () => null }))
vi.mock('@/lib/recapPipelineStore', async importOriginal => {
  const actual = await importOriginal<typeof import('@/lib/recapPipelineStore')>()
  mocks.realRunPipeline = actual.startRecapPipelineRun
  mocks.realRerunStage = actual.startRecapPipelineRerun
  return {
    ...actual,
    startRecapPipelineRun: mocks.runPipeline,
    startRecapPipelineRerun: mocks.rerunStage,
  }
})

function sampleArchive(asOf = '2026-10-08'): RecapPipelineArchive {
  return {
    as_of: asOf,
    status: 'completed',
    updated_at: `${asOf}T16:30:00+08:00`,
    evening_report_available: true,
    degraded_without_evening_report: false,
    stages: {
      index_style: {
        status: 'done',
        elapsed_ms: 900,
        data_slice: { index_distortion: false },
        upstream_tags: [],
        injected_memories_snapshot: [],
        output: {
          stage: 'index_style',
          verdict_tag: '良性震荡轮动',
          summary_80c: '双指数站稳均线，成交额小幅放大',
          key_points: ['风险偏好温和回暖'],
          cited_memory_ids: [],
        },
        stale_upstream: false,
        error: null,
      },
      abnormal_ecology: {
        status: 'done',
        elapsed_ms: 850,
        data_slice: { regime: 'bypass_preferred' },
        upstream_tags: [{ stage: 'index_style', verdict_tag: '良性震荡轮动', summary_80c: '双指数站稳均线' }],
        injected_memories_snapshot: [],
        output: {
          stage: 'abnormal_ecology',
          verdict_tag: '绕异动抱团占优',
          summary_80c: '绕异动组 3 日溢价显著高于严异组',
          key_points: ['聚焦核心控异动走势'],
          cited_memory_ids: [],
        },
        stale_upstream: false,
        error: null,
      },
      branch_verdict: {
        status: 'done',
        elapsed_ms: 1100,
        data_slice: { branch_slice_marker: 'COMMERCIAL_SPACE_SLICE', news_catalyst: null },
        upstream_tags: [{ stage: 'abnormal_ecology', verdict_tag: '绕异动抱团占优', summary_80c: '绕异动占优' }],
        injected_memories_snapshot: [
          {
            id: 'M05',
            stage: 'branch_verdict',
            title: '中位股亏钱效应证伪主线',
            condition: '中位股大面率扩散',
            principle: '立即降级按轮动处理',
            enabled: true,
            source_note: '内置初始记忆卡',
            updated_at: '2026-01-01T00:00:00+08:00',
          },
        ],
        output: {
          stage: 'branch_verdict',
          verdict_tag: '主线证伪降级轮动',
          summary_80c: '中位承接失血，降级按一波流套利处理',
          key_points: ['砍中后排只留高标'],
          cited_memory_ids: ['M05'],
          branch_verdicts: [
            { sector_id: 's1', sector_name: '商业航天', tag: '主线证伪降级轮动', reason: '中位大面扩散' },
          ],
        },
        stale_upstream: false,
        error: null,
      },
      core_expectation: {
        status: 'done',
        elapsed_ms: 950,
        data_slice: { core_count: 3 },
        upstream_tags: [{ stage: 'branch_verdict', verdict_tag: '主线证伪降级轮动', summary_80c: '中位承接失血' }],
        injected_memories_snapshot: [],
        output: {
          stage: 'core_expectation',
          verdict_tag: '核心分歧观察',
          summary_80c: '绕过异动核心次日分歧，观察尾盘承接',
          key_points: ['等待分歧转一致确认'],
          cited_memory_ids: [],
        },
        stale_upstream: false,
        error: null,
      },
    },
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  resetRecapPipelineStore()
  mocks.credits.mockResolvedValue(creditsFixture())
  mocks.pipelineDates.mockResolvedValue({ dates: ['2026-10-08'], default_date: '2026-10-09' })
  mocks.pipelineArchive.mockImplementation(async (date?: string) => ({
    status: 'not_run',
    date: date ?? '2026-10-09',
  }))
  mocks.dragonTiger.mockResolvedValue({ state: 'no_data', stocks: [] })
  mocks.recapInit.mockImplementation(async (date?: string) => {
    const datesRes = await mocks.pipelineDates()
    const defaultDate = datesRes.default_date ?? ''
    const resolvedDate = date ?? defaultDate
    if (!resolvedDate) {
      return {
        dates: datesRes.dates,
        default_date: defaultDate,
        resolved_date: '',
        publication: { as_of: '', published: false, published_at: null, overview: null },
        archive: { status: 'not_run' as const, date: '' },
        dragon_tiger: { state: 'no_data' as const },
      }
    }
    const [publication, archive] = await Promise.all([
      mocks.publication(resolvedDate),
      mocks.pipelineArchive(resolvedDate),
    ])
    return {
      dates: datesRes.dates,
      default_date: defaultDate,
      resolved_date: resolvedDate,
      publication,
      archive,
      dragon_tiger: { state: 'no_data' as const },
    }
  })
  mocks.memoriesList.mockResolvedValue({ seeded: true, cards: [] })
  mocks.pipelinePush.mockResolvedValue({ pushed: true, channels: [{ channel: 'feishu', status: 'sent' }] })
  mocks.updateAutoRun.mockResolvedValue({ enabled: true, owner_id: 'admin-test' })
})
afterEach(() => { vi.useRealTimers() })

async function settle() {
  for (let i = 0; i < 6; i++) await act(async () => {
    if (vi.isFakeTimers()) await vi.advanceTimersByTimeAsync(1)
    else await new Promise(r => setTimeout(r, 0))
  })
}

async function waitForSelector(rootEl: HTMLElement, selector: string, maxTries = 40): Promise<HTMLElement> {
  for (let i = 0; i < maxTries; i++) {
    const found = rootEl.querySelector<HTMLElement>(selector)
    if (found) return found
    await act(async () => {
      if (vi.isFakeTimers()) await vi.advanceTimersByTimeAsync(5)
      else await new Promise(r => setTimeout(r, 10))
    })
  }
  throw new Error(`Timed out waiting for selector: ${selector}`)
}

it('opens the four-stage pipeline and auto-expands the stage from ?date=&stage=', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  mocks.publication.mockResolvedValue({ as_of: '2026-10-08', published: false, overview: null })
  mocks.pipelineArchive.mockImplementation(async (date?: string) => (
    date === '2026-10-08'
      ? { status: 'ok', archive: sampleArchive('2026-10-08') }
      : { status: 'not_run', date: date ?? '' }
  ))
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={guestUser}>
        <MemoryRouter initialEntries={['/review?date=2026-10-08&stage=branch_verdict']}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()
    expect(host.textContent).toContain('四步白盒研判')
    expect(host.textContent).toContain('该日市场摘要尚未发布')
    expect(mocks.publication).toHaveBeenCalledWith('2026-10-08')
    expect(mocks.pipelineArchive).toHaveBeenCalledWith('2026-10-08')
    expect(host.textContent).toContain('主线证伪降级轮动')
    expect(host.textContent).toContain('命中 #M05')
    // branch_verdict 审计折叠区因 URL stage 参数自动展开
    expect(host.textContent).toContain('COMMERCIAL_SPACE_SLICE')
    expect(host.textContent).toContain('中位股亏钱效应证伪主线')
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it('supports first-day empty archives with free date selection and allows admin to run directly', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  mocks.publication.mockResolvedValue({ as_of: '2026-10-15', published: false, overview: null })
  mocks.pipelineDates.mockResolvedValue({ dates: [], default_date: '2026-10-15' })
  mocks.pipelineArchive.mockImplementation(async (date?: string) => ({ status: 'not_run', date: date ?? '' }))
  const adminUser = { ...guestUser, id: 'admin-1', role: 'admin' as const }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={adminUser}>
        <MemoryRouter initialEntries={['/review']}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()
    expect(host.textContent).toContain('暂无历史归档')
    const dateInput = host.querySelector('input[type="date"]') as HTMLInputElement
    expect(dateInput).toBeTruthy()
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
    await act(async () => {
      setter.call(dateInput, '2026-10-15')
      dateInput.dispatchEvent(new Event('input', { bubbles: true }))
      dateInput.dispatchEvent(new Event('change', { bubbles: true }))
    })
    await settle()
    expect(mocks.pipelineArchive).toHaveBeenCalledWith('2026-10-15')
    const runBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('运行四步研判'))!
    expect(runBtn.disabled).toBe(false)
    await act(async () => runBtn.click())
    expect(mocks.runPipeline).toHaveBeenCalledWith(
      '2026-10-15',
      '',
      expect.any(Function),
      expect.objectContaining({ baselineKnown: true, baselineArchive: null }),
    )
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it.each(['guest', 'admin'] as const)('gates pipeline write controls by role (%s) and degrades cleanly when AI key is missing', async role => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  mocks.publication.mockResolvedValue({ as_of: '2026-10-08', published: false, overview: null })
  mocks.pipelineArchive.mockResolvedValue({ status: 'ok', archive: sampleArchive('2026-10-08') })
  mocks.credits.mockResolvedValue(creditsFixture({
    role,
    key_configured: false,
    features: {
      assistant: { available: false, reason: '请先配置 AI API Key' },
      stock_analysis: { available: false, reason: '请先配置 AI API Key' },
      financial_analysis: { available: false, reason: '请先配置 AI API Key' },
      market_recap: { available: false, reason: '请先配置 AI API Key' },
      concept_rotation: { available: false, reason: '请先配置 AI API Key' },
      industry_rotation: { available: false, reason: '请先配置 AI API Key' },
    },
  }))
  const user = { ...guestUser, id: `${role}-u`, role }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={user}>
        <MemoryRouter initialEntries={['/review?date=2026-10-08']}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()
    const buttons = [...host.querySelectorAll('button')]
    const hasText = (text: string) => buttons.some(b => b.textContent?.includes(text))
    // 长期记忆卡与历史归档对所有登录用户可见且可用
    expect(hasText('长期记忆卡')).toBe(true)
    expect(host.textContent).toContain('主线证伪降级轮动')
    // 管理员专属按钮显隐
    expect(hasText('运行四步研判')).toBe(role === 'admin')
    expect(hasText('复盘蒸馏')).toBe(role === 'admin')
    expect(hasText('推送复盘简报')).toBe(role === 'admin')
    const channels = host.querySelectorAll<HTMLInputElement>('details input[type="checkbox"]')
    expect(channels).toHaveLength(role === 'admin' ? 4 : 0)
    if (role === 'admin') {
      await act(async () => channels[0].click())
      expect(mocks.updatePush.mock.calls[0][0]).toEqual(['feishu'])
      expect(mocks.pipelinePush).not.toHaveBeenCalled()
    } else {
      expect(mocks.credits).not.toHaveBeenCalled()
    }
    expect(hasText('仅重跑本步')).toBe(role === 'admin')
    expect(Boolean(host.querySelector('button[aria-label="盘后自动研判开关"]'))).toBe(role === 'admin')
    if (role === 'admin') {
      // 未配置 AI Key 时，禁用运行/蒸馏/单步重跑，保留记忆卡入口可用
      expect(buttons.find(b => b.textContent?.includes('运行四步研判'))!.disabled).toBe(true)
      expect(buttons.find(b => b.textContent?.includes('复盘蒸馏'))!.disabled).toBe(true)
      expect(buttons.find(b => b.textContent?.includes('仅重跑本步'))!.disabled).toBe(true)
      expect(buttons.find(b => b.textContent?.includes('长期记忆卡'))!.disabled).toBe(false)
    }
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it('P2-6: clears stale target stage output on rerun error and hands display back to refreshed server archive', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const m01 = {
    id: 'M01',
    stage: 'index_style' as const,
    title: '护盘失真与止跌 K 次日确认',
    condition: '上证护盘失真',
    principle: '严控仓位',
    enabled: true,
    source_note: '内置初始记忆卡',
    updated_at: '2026-01-01T00:00:00+08:00',
  }
  const m02 = {
    id: 'M02',
    stage: 'index_style' as const,
    title: '红利平推的存量失血镜像',
    condition: '防御权重走强伴随缩量',
    principle: '定性为被动避险对冲',
    enabled: true,
    source_note: '新增记忆卡',
    updated_at: '2026-01-02T00:00:00+08:00',
  }
  const initialArchive = sampleArchive('2026-10-08')
  initialArchive.stages.index_style = {
    ...initialArchive.stages.index_style!,
    injected_memories_snapshot: [m01],
    output: {
      stage: 'index_style',
      verdict_tag: '旧护盘失真结论',
      summary_80c: '旧结论命中 M01',
      key_points: ['旧要点'],
      cited_memory_ids: ['M01'],
    },
  }
  const refreshedArchive: RecapPipelineArchive = {
    ...initialArchive,
    status: 'partial',
    updated_at: '2026-10-08T17:05:00+08:00',
    stages: {
      ...initialArchive.stages,
      index_style: {
        status: 'error',
        elapsed_ms: 520,
        data_slice: { index_distortion: true, slice_ver: 'v2' },
        upstream_tags: [],
        injected_memories_snapshot: [m02],
        output: null,
        stale_upstream: false,
        error: '服务端归档：Schema 校验失败',
      },
    },
  }

  let serverArchive = initialArchive
  mocks.publication.mockResolvedValue({ as_of: '2026-10-08', published: false, overview: null })
  mocks.pipelineArchive.mockImplementation(async () => ({ status: 'ok', archive: serverArchive }))
  mocks.rerunStage.mockImplementation((asOf, stage, opts) => mocks.realRerunStage!(asOf, stage, opts))

  let releaseError!: () => void
  const errorGate = new Promise<void>(resolve => { releaseError = resolve })
  mocks.rerunStream.mockImplementation(async function* (): AsyncGenerator<RecapPipelineStreamEvent> {
    yield { type: 'stage_start', stage: 'index_style', index: 1 }
    yield {
      type: 'stage_slice',
      stage: 'index_style',
      data_slice: { index_distortion: true, slice_ver: 'v2' },
      upstream_tags: [],
      injected_memories_snapshot: [m02],
    }
    await errorGate
    serverArchive = refreshedArchive
    yield { type: 'error', stage: 'index_style', code: 'STAGE_SCHEMA_INVALID', message: '流内临时校验错误' }
    yield { type: 'done', as_of: '2026-10-08', status: 'partial' }
  })

  const adminUser = { ...guestUser, id: 'admin-p2-6', role: 'admin' as const }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={adminUser}>
        <MemoryRouter initialEntries={['/review?date=2026-10-08&stage=index_style']}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()
    expect(host.textContent).toContain('命中 #M01')
    expect(host.textContent).toContain('旧护盘失真结论')

    const stage1 = host.querySelector('#recap-stage-index_style')!
    const rerunBtn = [...stage1.querySelectorAll('button')].find(b => b.textContent?.includes('仅重跑本步'))!
    await act(async () => rerunBtn.click())
    await settle()

    // 收到新切片 M02 后运行中：目标环节旧结论 M01 已清空，其他环节完好保留
    expect(stage1.textContent).toContain('红利平推的存量失血镜像')
    expect(stage1.textContent).not.toContain('命中 #M01')
    expect(stage1.textContent).not.toContain('旧护盘失真结论')
    expect(host.textContent).toContain('主线证伪降级轮动')
    expect(host.textContent).toContain('命中 #M05')

    // 触发 error + done，服务端刷新失败归档后交还服务端展示
    await act(async () => releaseError())
    await settle()
    expect(getRecapPipelineState().runsByDate['2026-10-08']).toBeUndefined()
    expect(stage1.textContent).toContain('服务端归档：Schema 校验失败')
    expect(stage1.textContent).toContain('红利平推的存量失血镜像')
    expect(stage1.textContent).not.toContain('流内临时校验错误')
    expect(stage1.textContent).not.toContain('命中 #M01')
    expect(host.textContent).toContain('主线证伪降级轮动')
    expect(host.textContent).toContain('命中 #M05')
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it('P2-7: defaults to backend latest trading day on weekend without archives while preserving ?date= and manual selection', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-11-28T10:30:00+08:00')) // 周六休市日
  mocks.publication.mockResolvedValue({ as_of: '2026-11-27', published: false, overview: null })
  mocks.pipelineDates.mockResolvedValue({ dates: [], default_date: '2026-11-27' })
  mocks.pipelineArchive.mockImplementation(async (date?: string) => ({
    status: 'not_run',
    date: date ?? '2026-11-27',
  }))

  const adminUser = { ...guestUser, id: 'admin-p2-7', role: 'admin' as const }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={adminUser}>
        <MemoryRouter initialEntries={['/review']}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()

    // 未显式选日时使用后端确认的 default_date，不发无参 archive 请求且不强塞周六自然日
    expect(mocks.pipelineArchive).toHaveBeenCalledWith('2026-11-27')
    expect(mocks.pipelineArchive).not.toHaveBeenCalledWith(undefined)
    expect(mocks.pipelineArchive).not.toHaveBeenCalledWith('2026-11-28')
    const dateInput = host.querySelector('input[type="date"]') as HTMLInputElement
    expect(dateInput.value).toBe('2026-11-27')

    const runBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('运行四步研判'))!
    await act(async () => runBtn.click())
    expect(mocks.runPipeline).toHaveBeenCalledWith(
      '2026-11-27',
      '',
      expect.any(Function),
      expect.objectContaining({ baselineKnown: true, baselineArchive: null }),
    )

    // 用户手动选日优先于后端默认日
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
    await act(async () => {
      setter.call(dateInput, '2026-11-26')
      dateInput.dispatchEvent(new Event('input', { bubbles: true }))
      dateInput.dispatchEvent(new Event('change', { bubbles: true }))
    })
    await settle()
    expect(mocks.pipelineArchive).toHaveBeenCalledWith('2026-11-26')
    await act(async () => runBtn.click())
    expect(mocks.runPipeline).toHaveBeenLastCalledWith(
      '2026-11-26',
      '',
      expect.any(Function),
      expect.objectContaining({ baselineKnown: true, baselineArchive: null }),
    )
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it('P2-7: blocks implicit run and archive fallback when /pipeline/dates returns no valid default_date', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-11-28T10:30:00+08:00'))
  mocks.publication.mockResolvedValue({ as_of: '2026-11-28', published: false, overview: null })
  mocks.pipelineDates.mockResolvedValue({ dates: ['2026-11-26'], default_date: null })
  mocks.pipelineArchive.mockResolvedValue({ status: 'ok', archive: sampleArchive('2026-11-26') })

  const adminUser = { ...guestUser, id: 'admin-p2-7-empty', role: 'admin' as const }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={adminUser}>
        <MemoryRouter initialEntries={['/review']}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()

    expect(mocks.pipelineArchive).not.toHaveBeenCalled()
    expect(host.textContent).toContain('解析最新可用交易日失败')
    const runBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('运行四步研判'))!
    expect(runBtn.disabled).toBe(true)
    await act(async () => runBtn.click())
    expect(mocks.runPipeline).not.toHaveBeenCalled()
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it('P2-8: isolates DistillDraftModal async callbacks by session, clears stale drafts on re-distill, and disables batch commit while distilling', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  mocks.publication.mockResolvedValue({ as_of: '2026-10-08', published: false, overview: null })

  type DistillResult = { drafts: Array<{ stage: 'index_style'; title: string; condition: string; principle: string; source_note: string }> }
  const resolvers: Array<(value: DistillResult) => void> = []
  mocks.memoriesDistill.mockImplementation(
    () => new Promise<DistillResult>(resolve => { resolvers.push(resolve) }),
  )

  const setTextarea = async (el: HTMLTextAreaElement, value: string) => {
    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!
    await act(async () => {
      setter.call(el, value)
      el.dispatchEvent(new Event('input', { bubbles: true }))
      el.dispatchEvent(new Event('change', { bubbles: true }))
    })
  }

  const adminUser = { ...guestUser, id: 'admin-p2-8', role: 'admin' as const }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={adminUser}>
        <MemoryRouter initialEntries={['/review?date=2026-10-08']}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()

    // 1. 打开蒸馏弹窗，输入 A 发起提炼
    const openDistillBtn = () => [...host.querySelectorAll('button')].find(b => b.textContent?.includes('复盘蒸馏'))!
    await act(async () => openDistillBtn().click())
    await waitForSelector(host, '[role="dialog"][aria-label="复盘思路蒸馏"]')

    const dialog = () => host.querySelector('[role="dialog"][aria-label="复盘思路蒸馏"]')!
    const getTextarea = () => dialog().querySelector('#distill-source-text') as HTMLTextAreaElement
    const getDistillBtn = () => [...dialog().querySelectorAll('button')].find(b => b.textContent?.includes('提炼草稿') || b.textContent?.includes('正在蒸馏'))!
    const getCommitBtn = () => [...dialog().querySelectorAll('button')].find(b => b.textContent?.includes('批量写入已选'))!

    const getDraftTitleValues = () =>
      [...dialog().querySelectorAll<HTMLInputElement>('input[placeholder*="标题"]')].map(el => el.value)

    await setTextarea(getTextarea(), '外部复盘文本 A')
    await act(async () => getDistillBtn().click())
    expect(mocks.memoriesDistill).toHaveBeenCalledTimes(1)
    expect(getCommitBtn().disabled).toBe(true)

    // 2. A 未返回前关闭弹窗，重开并输入 B
    const closeBtn = dialog().querySelector('button[aria-label="关闭弹窗"]') as HTMLButtonElement
    await act(async () => closeBtn.click())
    await settle()
    expect(host.querySelector('[role="dialog"][aria-label="复盘思路蒸馏"]')).toBeNull()

    await act(async () => openDistillBtn().click())
    await settle()
    await setTextarea(getTextarea(), '外部复盘文本 B')

    // 3. A 延迟返回：旧草稿不得写入新弹窗，且提炼按钮保持可用
    await act(async () => {
      resolvers[0]({
        drafts: [{
          stage: 'index_style',
          title: '旧会话A草稿标题',
          condition: '旧前提A',
          principle: '旧准则A',
          source_note: 'A',
        }],
      })
    })
    await settle()
    expect(getDraftTitleValues()).toEqual([])
    expect(dialog().textContent).not.toContain('旧前提A')
    expect(getTextarea().value).toBe('外部复盘文本 B')
    expect(getDistillBtn().disabled).toBe(false)

    // 4. 在新弹窗发起 B 提炼并返回草稿 B
    await act(async () => getDistillBtn().click())
    expect(getCommitBtn().disabled).toBe(true)
    await act(async () => {
      resolvers[1]({
        drafts: [{
          stage: 'index_style',
          title: '新会话B草稿标题',
          condition: '新前提B',
          principle: '新准则B',
          source_note: 'B',
        }],
      })
    })
    await settle()
    expect(getDraftTitleValues()).toEqual(['新会话B草稿标题'])
    expect(dialog().textContent).toContain('新前提B')
    expect(getCommitBtn().disabled).toBe(false)

    // 5. 同弹窗内再次提炼 C：立即清空旧草稿 B 且提炼期间批量写入禁用
    await setTextarea(getTextarea(), '外部复盘文本 C')
    await act(async () => getDistillBtn().click())
    expect(getDraftTitleValues()).toEqual([])
    expect(dialog().textContent).not.toContain('新前提B')
    expect(getCommitBtn().disabled).toBe(true)
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it('P2-7 scenario A: prefers default_date over older archived date on weekend so running targets latest trading day', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-11-28T10:30:00+08:00'))
  mocks.publication.mockResolvedValue({ as_of: '2026-11-27', published: false, overview: null })
  mocks.pipelineDates.mockResolvedValue({ dates: ['2026-11-26'], default_date: '2026-11-27' })
  mocks.pipelineArchive.mockImplementation(async (date?: string) => (
    date === '2026-11-26'
      ? { status: 'ok', archive: sampleArchive('2026-11-26') }
      : { status: 'not_run', date: date ?? '2026-11-26' }
  ))

  const adminUser = { ...guestUser, id: 'admin-p2-7-a', role: 'admin' as const }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={adminUser}>
        <MemoryRouter initialEntries={['/review']}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()

    expect(mocks.pipelineArchive).toHaveBeenCalledWith('2026-11-27')
    expect(mocks.pipelineArchive).not.toHaveBeenCalledWith(undefined)
    expect(mocks.pipelineArchive).not.toHaveBeenCalledWith('2026-11-26')
    const dateInput = host.querySelector('input[type="date"]') as HTMLInputElement
    expect(dateInput.value).toBe('2026-11-27')
    expect(host.textContent).toContain('2026-11-27 暂无四步白盒研判归档')

    const runBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('运行四步研判'))!
    expect(runBtn.disabled).toBe(false)
    await act(async () => runBtn.click())
    expect(mocks.runPipeline).toHaveBeenCalledWith(
      '2026-11-27',
      '',
      expect.any(Function),
      expect.objectContaining({ baselineKnown: true, baselineArchive: null }),
    )
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it('P2-7 scenario B: disables run while default_date is loading and preserves cancel button after run starts', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  let resolveDates!: (v: { dates: string[]; default_date?: string | null }) => void
  mocks.pipelineDates.mockImplementation(() => new Promise(resolve => { resolveDates = resolve }))
  mocks.publication.mockResolvedValue({ as_of: '2026-11-27', published: false, overview: null })
  mocks.pipelineArchive.mockImplementation(async (date?: string) => ({
    status: 'not_run',
    date: date ?? '2026-11-27',
  }))
  mocks.runPipeline.mockImplementation((asOf, focus, onDone, opts) => mocks.realRunPipeline!(asOf, focus, onDone, opts))
  mocks.runStream.mockImplementation(async function* (_asOf: string | undefined, _focus: string, signal?: AbortSignal): AsyncGenerator<RecapPipelineStreamEvent> {
    yield { type: 'stage_start', stage: 'index_style', index: 1 }
    await new Promise<void>(resolve => {
      if (signal?.aborted) { resolve(); return }
      signal?.addEventListener('abort', () => resolve(), { once: true })
    })
  })

  const adminUser = { ...guestUser, id: 'admin-p2-7-b', role: 'admin' as const }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={adminUser}>
        <MemoryRouter initialEntries={['/review']}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()

    // 默认日期尚未返回：不发无参 archive 请求，且运行按钮禁用
    expect(mocks.pipelineArchive).not.toHaveBeenCalled()
    const runBtnBefore = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('运行四步研判'))!
    expect(runBtnBefore.disabled).toBe(true)
    expect(runBtnBefore.title).toContain('正在确认最新可用交易日')
    await act(async () => runBtnBefore.click())
    expect(mocks.runPipeline).not.toHaveBeenCalled()

    // 默认日期返回后，按 2026-11-27 启动运行且取消按钮始终可见可取消
    await act(async () => resolveDates({ dates: ['2026-11-26'], default_date: '2026-11-27' }))
    await settle()
    expect(mocks.pipelineArchive).toHaveBeenCalledWith('2026-11-27')
    const runBtnAfter = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('运行四步研判'))!
    expect(runBtnAfter.disabled).toBe(false)
    await act(async () => runBtnAfter.click())
    await settle()

    expect(mocks.runStream).toHaveBeenCalledWith('2026-11-27', '', expect.any(AbortSignal))
    expect(getRecapPipelineState().runsByDate['2026-11-27']?.phase).toBe('running')
    const cancelBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('取消本次运行'))!
    expect(cancelBtn).toBeTruthy()
    expect(host.textContent).not.toContain('后台正在运行其他日期')

    await act(async () => cancelBtn.click())
    await settle()
    expect(getRecapPipelineState().runsByDate['2026-11-27']).toBeUndefined()
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it('P2-7 fallback: matches and cancels an active __latest__ run without misreporting it as another date', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  mocks.publication.mockResolvedValue({ as_of: '2026-11-27', published: false, overview: null })
  mocks.pipelineDates.mockResolvedValue({ dates: ['2026-11-26'], default_date: '2026-11-27' })
  mocks.pipelineArchive.mockResolvedValue({ status: 'not_run', date: '2026-11-27' })
  mocks.runStream.mockImplementation(async function* (_asOf: string | undefined, _focus: string, signal?: AbortSignal): AsyncGenerator<RecapPipelineStreamEvent> {
    yield { type: 'stage_start', stage: 'index_style', index: 1 }
    await new Promise<void>(resolve => {
      if (signal?.aborted) { resolve(); return }
      signal?.addEventListener('abort', () => resolve(), { once: true })
    })
  })
  void mocks.realRunPipeline!(undefined, '')

  const adminUser = { ...guestUser, id: 'admin-p2-7-fallback', role: 'admin' as const }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={adminUser}>
        <MemoryRouter initialEntries={['/review']}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()

    expect(host.textContent).not.toContain('后台正在运行其他日期')
    const cancelBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('取消本次运行'))!
    expect(cancelBtn).toBeTruthy()
    await act(async () => cancelBtn.click())
    await settle()
    expect(getRecapPipelineState().runsByDate['__latest__']).toBeUndefined()
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it('P2 rerun failure: retains global error notice and restores stage card when rerun fails before archive persistence', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  mocks.publication.mockResolvedValue({ as_of: '2026-10-08', published: false, overview: null })
  // 每次拉取归档都返回新对象引用，模拟刷新旧归档返回 200
  mocks.pipelineArchive.mockImplementation(async () => ({
    status: 'ok',
    archive: sampleArchive('2026-10-08'),
  }))
  mocks.rerunStage.mockImplementation((asOf, stage, opts) => mocks.realRerunStage!(asOf, stage, opts))
  mocks.rerunStream.mockImplementation(async function* (): AsyncGenerator<RecapPipelineStreamEvent> {
    yield { type: 'error', message: '服务内部错误，请稍后重试' }
    yield { type: 'done' }
  })

  const adminUser = { ...guestUser, id: 'admin-rerun-unpersisted', role: 'admin' as const }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={adminUser}>
        <MemoryRouter initialEntries={['/review?date=2026-10-08']}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()

    const stage1 = host.querySelector('#recap-stage-index_style')!
    expect(stage1.textContent).toContain('良性震荡轮动')
    const rerunBtn = [...stage1.querySelectorAll('button')].find(b => b.textContent?.includes('仅重跑本步'))!
    await act(async () => rerunBtn.click())
    await settle()

    const runState = getRecapPipelineState().runsByDate['2026-10-08']
    expect(runState?.phase).toBe('error')
    expect(runState?.finalStatus).toBeNull()
    expect(runState?.stages.index_style.status).toBe('done')

    // 查询刷新回旧归档后，全局错误提示仍保留可见，且目标环节不卡在 running 转圈
    expect(host.textContent).toContain('服务内部错误，请稍后重试')
    expect(stage1.textContent).toContain('良性震荡轮动')
    expect(stage1.textContent).not.toContain('研判中')
    const rerunBtnAfter = [...stage1.querySelectorAll('button')].find(b => b.textContent?.includes('仅重跑本步'))!
    expect(rerunBtnAfter.disabled).toBe(false)
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it('P2-7 regression 1: disables run from first frame while stale cached /pipeline/dates is refetching on remount', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-11-26T16:00:00+08:00'))

  let datesCall = 0
  let resolveSecondDates!: (v: { dates: string[]; default_date?: string | null }) => void
  mocks.pipelineDates.mockImplementation(() => {
    datesCall += 1
    if (datesCall === 1) return Promise.resolve({ dates: ['2026-11-26'], default_date: '2026-11-26' })
    return new Promise(resolve => { resolveSecondDates = resolve })
  })
  mocks.publication.mockImplementation(async (d?: string) => ({ as_of: d ?? '2026-11-26', published: false, overview: null }))
  mocks.pipelineArchive.mockImplementation(async (d?: string) => ({ status: 'not_run', date: d ?? '' }))
  mocks.runPipeline.mockImplementation((asOf, focus, onDone, opts) => mocks.realRunPipeline!(asOf, focus, onDone, opts))
  mocks.runStream.mockImplementation(async function* (_asOf: string | undefined, _focus: string, signal?: AbortSignal): AsyncGenerator<RecapPipelineStreamEvent> {
    yield { type: 'stage_start', stage: 'index_style', index: 1 }
    await new Promise<void>(resolve => {
      if (signal?.aborted) { resolve(); return }
      signal?.addEventListener('abort', () => resolve(), { once: true })
    })
  })

  const adminUser = { ...guestUser, id: 'admin-p2-7-stale', role: 'admin' as const }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div')
  let root = createRoot(host)
  const renderReview = () => root.render(
    <AuthContext.Provider value={adminUser}>
      <MemoryRouter initialEntries={['/review']}>
        <QueryClientProvider client={qc}><Review /></QueryClientProvider>
      </MemoryRouter>
    </AuthContext.Provider>,
  )
  try {
    // 1. 首次进入解析为 2026-11-26
    await act(async () => renderReview())
    await settle()
    expect(mocks.pipelineArchive).toHaveBeenCalledWith('2026-11-26')

    // 2. 卸载 -> 推进 32 秒（超过 15s staleTime）-> 重新挂载且 /pipeline/dates 挂起
    await act(async () => root.unmount())
    vi.advanceTimersByTime(32_000)
    mocks.pipelineArchive.mockClear()
    mocks.runPipeline.mockClear()

    root = createRoot(host)
    await act(async () => renderReview())
    // 首帧及重拉挂起期间按钮即禁用，不拉旧日 2026-11-26 归档，点击不提交 2026-11-26
    const runBtnFirstFrame = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('运行四步研判'))!
    expect(runBtnFirstFrame.disabled).toBe(true)
    expect(host.textContent).toContain('正在确认最新可用交易日')
    await act(async () => runBtnFirstFrame.click())
    expect(mocks.runPipeline).not.toHaveBeenCalled()
    expect(mocks.pipelineArchive).not.toHaveBeenCalled()

    await settle()
    expect(datesCall).toBe(2)
    expect(mocks.pipelineArchive).not.toHaveBeenCalled()
    const runBtnPending = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('运行四步研判'))!
    expect(runBtnPending.disabled).toBe(true)

    // 3. /pipeline/dates 返回 2026-11-27 后切到 2026-11-27 并可正常启动与取消
    await act(async () => resolveSecondDates({ dates: ['2026-11-26'], default_date: '2026-11-27' }))
    await settle()
    expect(mocks.pipelineArchive).toHaveBeenCalledWith('2026-11-27')
    expect(mocks.pipelineArchive).not.toHaveBeenCalledWith('2026-11-26')
    expect((host.querySelector('input[type="date"]') as HTMLInputElement).value).toBe('2026-11-27')

    const runBtnReady = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('运行四步研判'))!
    expect(runBtnReady.disabled).toBe(false)
    await act(async () => runBtnReady.click())
    await settle()
    expect(mocks.runStream).toHaveBeenCalledWith('2026-11-27', '', expect.any(AbortSignal))
    const cancelBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('取消本次运行'))!
    expect(cancelBtn).toBeTruthy()
    await act(async () => cancelBtn.click())
    await settle()
    expect(getRecapPipelineState().runsByDate['2026-11-27']).toBeUndefined()
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it('P2-7 regression 2: blocks archive fallback on /pipeline/dates failure and allows retry or manual date selection', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  mocks.publication.mockResolvedValue({ as_of: '2026-11-27', published: false, overview: null })
  mocks.pipelineArchive.mockImplementation(async (d?: string) => ({ status: 'not_run', date: d ?? '' }))

  // 场景 A：失败 -> 重试成功恢复 2026-11-27
  mocks.pipelineDates
    .mockRejectedValueOnce(new Error('network down'))
    .mockResolvedValueOnce({ dates: ['2026-11-26'], default_date: '2026-11-27' })

  const adminUser = { ...guestUser, id: 'admin-p2-7-err', role: 'admin' as const }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={adminUser}>
        <MemoryRouter initialEntries={['/review']}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()

    expect(mocks.pipelineArchive).not.toHaveBeenCalled()
    expect(host.textContent).toContain('解析最新可用交易日失败')
    const runBtnErr = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('运行四步研判'))!
    expect(runBtnErr.disabled).toBe(true)
    await act(async () => runBtnErr.click())
    expect(mocks.runPipeline).not.toHaveBeenCalled()

    const retryBtn = [...host.querySelectorAll('button')].find(b => b.textContent === '重试')!
    expect(retryBtn).toBeTruthy()
    await act(async () => retryBtn.click())
    await settle()

    expect(mocks.pipelineArchive).toHaveBeenCalledWith('2026-11-27')
    expect(mocks.pipelineArchive).not.toHaveBeenCalledWith(undefined)
    expect((host.querySelector('input[type="date"]') as HTMLInputElement).value).toBe('2026-11-27')
  } finally { await act(async () => root.unmount()); qc.clear() }

  // 场景 B：持续失败时用户手动选日 2026-11-26 立即恢复查询与运行
  mocks.pipelineArchive.mockClear()
  mocks.runPipeline.mockClear()
  mocks.pipelineDates
    .mockRejectedValueOnce(new Error('network still down'))
    .mockResolvedValue({ dates: [], default_date: '2026-11-27' })
  const qc2 = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host2 = document.createElement('div'); const root2 = createRoot(host2)
  try {
    await act(async () => root2.render(
      <AuthContext.Provider value={adminUser}>
        <MemoryRouter initialEntries={['/review']}>
          <QueryClientProvider client={qc2}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()
    expect(mocks.pipelineArchive).not.toHaveBeenCalled()

    const dateInput = host2.querySelector('input[type="date"]') as HTMLInputElement
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
    await act(async () => {
      setter.call(dateInput, '2026-11-26')
      dateInput.dispatchEvent(new Event('input', { bubbles: true }))
      dateInput.dispatchEvent(new Event('change', { bubbles: true }))
    })
    await settle()

    expect(mocks.pipelineArchive).toHaveBeenCalledWith('2026-11-26')
    const runBtnManual = [...host2.querySelectorAll('button')].find(b => b.textContent?.includes('运行四步研判'))!
    expect(runBtnManual.disabled).toBe(false)
    await act(async () => runBtnManual.click())
    expect(mocks.runPipeline).toHaveBeenCalledWith(
      '2026-11-26',
      '',
      expect.any(Function),
      expect.objectContaining({ baselineKnown: true, baselineArchive: null }),
    )
  } finally { await act(async () => root2.unmount()); qc2.clear() }
})

it.each([
  { label: '409 conflict', mode: '409' as const, errorMsg: '该日期正在运行四步研判，请稍后重试' },
  { label: 'error + stateless done', mode: 'stateless_done' as const, errorMsg: '长期记忆库不可读，请稍后重试' },
])('P2 regression A ($label): keeps error banner while refreshing cards to newer archive B without stale A occlusion', async ({ mode, errorMsg }) => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const archiveA = sampleArchive('2026-10-08')
  const archiveB: RecapPipelineArchive = {
    ...archiveA,
    updated_at: '2026-10-08T18:45:00+08:00',
    stages: {
      ...archiveA.stages,
      index_style: {
        ...archiveA.stages.index_style!,
        data_slice: { index_distortion: true, archive_ver: 'B_1845' },
        output: {
          stage: 'index_style',
          verdict_tag: '趋势共振上行',
          summary_80c: '权重与题材放量共振走强',
          key_points: ['聚焦顺势主线龙头'],
          cited_memory_ids: [],
        },
      },
    },
  }

  let serverArchive = archiveA
  mocks.publication.mockResolvedValue({ as_of: '2026-10-08', published: false, overview: null })
  mocks.pipelineArchive.mockImplementation(async () => ({
    status: 'ok',
    archive: structuredClone(serverArchive),
  }))
  mocks.rerunStage.mockImplementation((asOf, stage, opts) => mocks.realRerunStage!(asOf, stage, opts))
  mocks.rerunStream.mockImplementation(async function* (): AsyncGenerator<RecapPipelineStreamEvent> {
    if (mode === '409') {
      throw new Error(errorMsg)
    }
    yield { type: 'error', message: errorMsg }
    yield { type: 'done' }
  })

  const adminUser = { ...guestUser, id: `admin-reg-a-${mode}`, role: 'admin' as const }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={adminUser}>
        <MemoryRouter initialEntries={['/review?date=2026-10-08&stage=index_style']}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()

    const stage1 = () => host.querySelector('#recap-stage-index_style')!
    expect(stage1().textContent).toContain('良性震荡轮动')
    expect(host.textContent).toContain('16:30')

    // 1. 触发未落盘失败，服务端仍为旧归档 A
    const rerunBtn = [...stage1().querySelectorAll('button')].find(b => b.textContent?.includes('仅重跑本步'))!
    await act(async () => rerunBtn.click())
    await settle()

    expect(host.textContent).toContain(errorMsg)
    expect(stage1().textContent).toContain('良性震荡轮动')
    expect(stage1().textContent).not.toContain('研判中')

    // 2. 另一标签页生成新归档 B（18:45），当前页点刷新拿到 B
    serverArchive = archiveB
    const refreshBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.trim() === '刷新')!
    await act(async () => refreshBtn.click())
    await settle()

    // 错误横幅保留，且阶段卡片立即切换为 B，不被旧卡片 A 遮挡
    expect(host.textContent).toContain(errorMsg)
    expect(host.textContent).toContain('18:45')
    expect(stage1().textContent).toContain('趋势共振上行')
    expect(stage1().textContent).toContain('B_1845')
    expect(stage1().textContent).not.toContain('良性震荡轮动')
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it('P2 regression B: preserves fresh M02 slice on stale A after mid-stream failure, then switches card to newer archive B on refresh', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const m01 = {
    id: 'M01',
    stage: 'index_style' as const,
    title: '护盘失真与止跌 K 次日确认',
    condition: '上证护盘失真',
    principle: '严控仓位',
    enabled: true,
    source_note: '内置初始记忆卡',
    updated_at: '2026-01-01T00:00:00+08:00',
  }
  const m02 = {
    id: 'M02',
    stage: 'index_style' as const,
    title: '红利平推的存量失血镜像',
    condition: '缩量防御权重走强',
    principle: '定性为存量避险',
    enabled: true,
    source_note: '新增规则',
    updated_at: '2026-01-02T00:00:00+08:00',
  }
  const archiveA = sampleArchive('2026-10-08')
  archiveA.stages.index_style = {
    ...archiveA.stages.index_style!,
    injected_memories_snapshot: [m01],
    output: {
      stage: 'index_style',
      verdict_tag: '旧结论M01不得混显',
      summary_80c: '旧结论命中 M01',
      key_points: ['旧要点'],
      cited_memory_ids: ['M01'],
    },
  }
  const archiveB: RecapPipelineArchive = {
    ...archiveA,
    updated_at: '2026-10-08T18:45:00+08:00',
    stages: {
      ...archiveA.stages,
      index_style: {
        ...archiveA.stages.index_style!,
        data_slice: { index_distortion: true, archive_ver: 'B_1845' },
        injected_memories_snapshot: [m02],
        output: {
          stage: 'index_style',
          verdict_tag: '趋势共振上行',
          summary_80c: '新归档 B 已落盘生效',
          key_points: ['新归档 B 要点'],
          cited_memory_ids: ['M02'],
        },
      },
    },
  }

  let serverArchive = archiveA
  mocks.publication.mockResolvedValue({ as_of: '2026-10-08', published: false, overview: null })
  mocks.pipelineArchive.mockImplementation(async () => ({
    status: 'ok',
    archive: structuredClone(serverArchive),
  }))
  mocks.rerunStage.mockImplementation((asOf, stage, opts) => mocks.realRerunStage!(asOf, stage, opts))
  // 收到新切片 M02 后流直接断开（无 done 帧 -> 未落盘失败）
  mocks.rerunStream.mockImplementation(async function* (): AsyncGenerator<RecapPipelineStreamEvent> {
    yield { type: 'stage_start', stage: 'index_style', index: 1 }
    yield {
      type: 'stage_slice',
      stage: 'index_style',
      data_slice: { index_distortion: true, slice_ver: 'FRESH_M02' },
      upstream_tags: [],
      injected_memories_snapshot: [m02],
    }
  })

  const adminUser = { ...guestUser, id: 'admin-reg-b', role: 'admin' as const }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={adminUser}>
        <MemoryRouter initialEntries={['/review?date=2026-10-08&stage=index_style']}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()

    const stage1 = () => host.querySelector('#recap-stage-index_style')!
    const rerunBtn = [...stage1().querySelectorAll('button')].find(b => b.textContent?.includes('仅重跑本步'))!
    await act(async () => rerunBtn.click())
    await settle()

    // 1. 服务端仍为旧归档 A 时点刷新：保留错误横幅，目标卡片保留新切片 M02 与 output: null（不混显旧结论 M01）
    const refreshBtn = () => [...host.querySelectorAll('button')].find(b => b.textContent?.trim() === '刷新')!
    await act(async () => refreshBtn().click())
    await settle()
    expect(host.textContent).toContain('四步研判流已中断')
    expect(stage1().textContent).toContain('红利平推的存量失血镜像')
    expect(stage1().textContent).toContain('FRESH_M02')
    expect(stage1().textContent).not.toContain('旧结论M01不得混显')
    expect(stage1().textContent).not.toContain('命中 #M01')

    // 2. 服务端已落盘同日新归档 B（18:45），点刷新后目标卡片立即切到新归档 B
    serverArchive = archiveB
    await act(async () => refreshBtn().click())
    await settle()
    expect(host.textContent).toContain('四步研判流已中断')
    expect(host.textContent).toContain('18:45')
    expect(stage1().textContent).toContain('趋势共振上行')
    expect(stage1().textContent).toContain('B_1845')
    expect(stage1().textContent).not.toContain('FRESH_M02')

    // 3. 新归档 B 就绪后再次点刷新，在途期间卡片不得闪烁回旧失败切片 FRESH_M02
    let resolveInFlightRefresh!: (v: { status: 'ok'; archive: RecapPipelineArchive }) => void
    mocks.pipelineArchive.mockImplementationOnce(
      () => new Promise(resolve => { resolveInFlightRefresh = resolve }),
    )
    await act(async () => refreshBtn().click())
    await settle()
    expect(stage1().textContent).toContain('趋势共振上行')
    expect(stage1().textContent).toContain('B_1845')
    expect(stage1().textContent).not.toContain('FRESH_M02')
    expect(stage1().textContent).not.toContain('执行失败')

    await act(async () => resolveInFlightRefresh({ status: 'ok', archive: structuredClone(archiveB) }))
    await settle()
    expect(stage1().textContent).toContain('趋势共振上行')
    expect(stage1().textContent).toContain('B_1845')
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it('P2 regression C: keeps freshly completed stage output while post-done archive refresh is in flight', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const archiveA = sampleArchive('2026-10-08')
  const archiveB: RecapPipelineArchive = {
    ...archiveA,
    updated_at: '2026-10-08T18:50:00+08:00',
    stages: {
      ...archiveA.stages,
      index_style: {
        ...archiveA.stages.index_style!,
        output: {
          stage: 'index_style',
          verdict_tag: '新完成趋势结论B',
          summary_80c: '重跑完成后的新结论',
          key_points: ['新要点 B'],
          cited_memory_ids: [],
        },
      },
    },
  }

  let archiveFetchCount = 0
  let resolvePostDoneArchive!: (v: { status: 'ok'; archive: RecapPipelineArchive }) => void
  mocks.publication.mockResolvedValue({ as_of: '2026-10-08', published: false, overview: null })
  mocks.pipelineArchive.mockImplementation(() => {
    archiveFetchCount += 1
    if (archiveFetchCount === 1) return Promise.resolve({ status: 'ok', archive: structuredClone(archiveA) })
    return new Promise(resolve => { resolvePostDoneArchive = resolve })
  })
  mocks.rerunStage.mockImplementation((asOf, stage, opts) => mocks.realRerunStage!(asOf, stage, opts))
  mocks.rerunStream.mockImplementation(async function* (): AsyncGenerator<RecapPipelineStreamEvent> {
    yield { type: 'stage_start', stage: 'index_style', index: 1 }
    yield {
      type: 'stage_done',
      stage: 'index_style',
      elapsed_ms: 420,
      output: archiveB.stages.index_style!.output!,
    }
    yield { type: 'done', as_of: '2026-10-08', status: 'completed' }
  })

  const adminUser = { ...guestUser, id: 'admin-reg-c', role: 'admin' as const }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={adminUser}>
        <MemoryRouter initialEntries={['/review?date=2026-10-08']}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()

    const stage1 = () => host.querySelector('#recap-stage-index_style')!
    const rerunBtn = [...stage1().querySelectorAll('button')].find(b => b.textContent?.includes('仅重跑本步'))!
    await act(async () => rerunBtn.click())
    await settle()

    // 流已完成但归档刷新仍在途：卡片保持新完成结论 B，不回退闪烁旧归档 A
    expect(getRecapPipelineState().runsByDate['2026-10-08']?.phase).toBe('done')
    expect(stage1().textContent).toContain('新完成趋势结论B')
    expect(stage1().textContent).not.toContain('良性震荡轮动')

    await act(async () => resolvePostDoneArchive({ status: 'ok', archive: structuredClone(archiveB) }))
    await settle()
    expect(getRecapPipelineState().runsByDate['2026-10-08']).toBeUndefined()
    expect(stage1().textContent).toContain('新完成趋势结论B')
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it('R4-1: disables run while initial archive is loading and prevents late archive A from occluding fresh slice after unknown-baseline stream break', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const m01 = {
    id: 'M01', stage: 'index_style' as const, title: '旧规则M01', condition: '旧前提',
    principle: '旧准则', enabled: true, source_note: '内置', updated_at: '2026-01-01T00:00:00+08:00',
  }
  const m02 = {
    id: 'M02', stage: 'index_style' as const, title: '新规则M02不可被遮挡', condition: '新前提',
    principle: '新准则', enabled: true, source_note: '新增', updated_at: '2026-01-02T00:00:00+08:00',
  }
  const archiveA = sampleArchive('2026-10-08')
  archiveA.stages.index_style = {
    ...archiveA.stages.index_style!,
    data_slice: { old_marker: 'OLD_ARCHIVE_A' },
    injected_memories_snapshot: [m01],
    output: {
      stage: 'index_style', verdict_tag: '旧归档A结论不得遮挡', summary_80c: '旧结论A',
      key_points: ['旧要点A'], cited_memory_ids: ['M01'],
    },
  }

  let resolveInitialArchive!: (v: { status: 'ok'; archive: RecapPipelineArchive }) => void
  mocks.publication.mockResolvedValue({ as_of: '2026-10-08', published: false, overview: null })
  mocks.pipelineArchive.mockImplementation(() => new Promise(resolve => { resolveInitialArchive = resolve }))
  mocks.runStream.mockImplementation(async function* (): AsyncGenerator<RecapPipelineStreamEvent> {
    yield { type: 'stage_start', stage: 'index_style', index: 1 }
    yield {
      type: 'stage_slice', stage: 'index_style',
      data_slice: { fresh_marker: 'FRESH_R4_SLICE' }, upstream_tags: [], injected_memories_snapshot: [m02],
    }
  })

  const adminUser = { ...guestUser, id: 'admin-r4-1', role: 'admin' as const }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={adminUser}>
        <MemoryRouter initialEntries={['/review?date=2026-10-08&stage=index_style']}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()

    // ① 首次归档加载中，顶部「运行四步研判」按钮禁用且点击不触发运行
    const runBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('运行四步研判'))!
    expect(runBtn.disabled).toBe(true)
    await act(async () => runBtn.click())
    expect(mocks.runPipeline).not.toHaveBeenCalled()

    // ② 以未知基准 (baselineKnown: false) 启动全程运行，第一步收到新切片与新记忆后断流
    await act(async () => {
      await mocks.realRunPipeline!('2026-10-08', '', undefined, { baselineKnown: false })
    })
    await settle()
    expect(getRecapPipelineState().runsByDate['2026-10-08']?.baselineKnown).toBe(false)

    // 迟到的旧归档 A 随后返回：第一步必须保留本次新切片、新记忆与 output: null
    await act(async () => resolveInitialArchive({ status: 'ok', archive: structuredClone(archiveA) }))
    await settle()
    const stage1 = host.querySelector('#recap-stage-index_style')!
    expect(host.textContent).toContain('四步研判流已中断')
    expect(stage1.textContent).toContain('FRESH_R4_SLICE')
    expect(stage1.textContent).toContain('新规则M02不可被遮挡')
    expect(stage1.textContent).not.toContain('旧归档A结论不得遮挡')
    expect(stage1.textContent).not.toContain('OLD_ARCHIVE_A')
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it('R4-2: keeps stage 2 fresh slice, upstream tags, and error when refreshing partial archive containing only stage 1', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const partialArchive: RecapPipelineArchive = {
    as_of: '2026-10-09', status: 'partial', updated_at: '2026-10-09T17:10:00+08:00',
    evening_report_available: true, degraded_without_evening_report: false,
    stages: {
      index_style: {
        status: 'done', elapsed_ms: 810, data_slice: { stage1_persisted: 'S1_PERSISTED' },
        upstream_tags: [], injected_memories_snapshot: [],
        output: {
          stage: 'index_style', verdict_tag: '第一步已落盘结论', summary_80c: '服务端已落盘第一步',
          key_points: ['第一步落盘要点'], cited_memory_ids: [],
        },
        stale_upstream: false, error: null,
      },
    },
  }

  let archivePayload: { status: 'not_run'; date: string } | { status: 'ok'; archive: RecapPipelineArchive } = {
    status: 'not_run', date: '2026-10-09',
  }
  mocks.publication.mockResolvedValue({ as_of: '2026-10-09', published: false, overview: null })
  mocks.pipelineArchive.mockImplementation(async () => structuredClone(archivePayload))
  mocks.runPipeline.mockImplementation((asOf, focus, onDone, opts) => mocks.realRunPipeline!(asOf, focus, onDone, opts))
  mocks.runStream.mockImplementation(async function* (): AsyncGenerator<RecapPipelineStreamEvent> {
    yield { type: 'stage_start', stage: 'index_style', index: 1 }
    yield { type: 'stage_slice', stage: 'index_style', data_slice: { s1: 'stream' }, upstream_tags: [], injected_memories_snapshot: [] }
    yield { type: 'stage_done', stage: 'index_style', elapsed_ms: 800, output: partialArchive.stages.index_style!.output! }
    archivePayload = { status: 'ok', archive: partialArchive }
    yield { type: 'stage_start', stage: 'abnormal_ecology', index: 2 }
    yield {
      type: 'stage_slice', stage: 'abnormal_ecology',
      data_slice: { stage2_marker: 'STAGE2_FRESH_SLICE' },
      upstream_tags: [{ stage: 'index_style', verdict_tag: '第一步上游标签', summary_80c: '上游结论传递' }],
      injected_memories_snapshot: [],
    }
  })

  const adminUser = { ...guestUser, id: 'admin-r4-2', role: 'admin' as const }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={adminUser}>
        <MemoryRouter initialEntries={['/review?date=2026-10-09&stage=abnormal_ecology']}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()

    const runBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('运行四步研判'))!
    await act(async () => runBtn.click())
    await settle()

    // 刷新取得仅含第一步的 partial 归档
    const refreshBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.trim() === '刷新')!
    await act(async () => refreshBtn.click())
    await settle()

    const stage1 = host.querySelector('#recap-stage-index_style')!
    const stage2 = host.querySelector('#recap-stage-abnormal_ecology')!
    expect(stage1.textContent).toContain('第一步已落盘结论')
    expect(stage2.textContent).toContain('STAGE2_FRESH_SLICE')
    expect(stage2.textContent).toContain('第一步上游标签')
    expect(stage2.textContent).toContain('四步研判流已中断')
    expect(stage2.textContent).not.toContain('尚未执行')
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it.each([
  { label: 'R4-3 default date', entry: '/review' },
  { label: 'R4-4 explicit date', entry: '/review?date=2026-10-08' },
])('$label: preserves persisted STAGE_SCHEMA_INVALID error when archive refresh exhausts retries, then hands off on manual refresh', async ({ entry }) => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const m02 = {
    id: 'M02', stage: 'index_style' as const, title: '红利平推新记忆M02', condition: '缩量防御',
    principle: '定性为避险对冲', enabled: true, source_note: '新增', updated_at: '2026-01-02T00:00:00+08:00',
  }
  const archiveA = sampleArchive('2026-10-08')
  const persistedPartialArchive: RecapPipelineArchive = {
    ...archiveA,
    status: 'partial',
    updated_at: '2026-10-08T18:20:00+08:00',
    stages: {
      ...archiveA.stages,
      index_style: {
        status: 'error', elapsed_ms: 480, data_slice: { slice_ver: 'PARTIAL_ERR_SLICE' },
        upstream_tags: [], injected_memories_snapshot: [m02], output: null,
        stale_upstream: false, error: '服务端已落盘：STAGE_SCHEMA_INVALID 校验失败',
      },
    },
  }

  let failArchiveRefresh = false
  let failedArchiveAttempts = 0
  let recoveredArchive = false
  mocks.publication.mockResolvedValue({ as_of: '2026-10-08', published: false, overview: null })
  mocks.pipelineDates.mockResolvedValue({ dates: ['2026-10-08'], default_date: '2026-10-08' })
  mocks.pipelineArchive.mockImplementation(async () => {
    if (failArchiveRefresh) {
      failedArchiveAttempts += 1
      throw new Error('503 archive temporarily unavailable')
    }
    return { status: 'ok', archive: structuredClone(recoveredArchive ? persistedPartialArchive : archiveA) }
  })
  mocks.rerunStage.mockImplementation((asOf, stage, opts) => mocks.realRerunStage!(asOf, stage, opts))
  mocks.rerunStream.mockImplementation(async function* (): AsyncGenerator<RecapPipelineStreamEvent> {
    yield { type: 'stage_start', stage: 'index_style', index: 1 }
    yield {
      type: 'stage_slice', stage: 'index_style',
      data_slice: { slice_ver: 'PARTIAL_ERR_SLICE' }, upstream_tags: [], injected_memories_snapshot: [m02],
    }
    failArchiveRefresh = true
    yield { type: 'error', stage: 'index_style', code: 'STAGE_SCHEMA_INVALID', message: '流内业务错误：模型输出 Schema 校验失败' }
    yield { type: 'done', as_of: '2026-10-08', status: 'partial' }
  })

  const adminUser = { ...guestUser, id: `admin-${entry}`, role: 'admin' as const }
  // 模拟生产默认 retry: 3 重试耗尽（retryDelay: 0 避免单测等待）
  const qc = new QueryClient({ defaultOptions: { queries: { retry: 3, retryDelay: 0 } } })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={adminUser}>
        <MemoryRouter initialEntries={[entry]}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()

    const stage1 = () => host.querySelector('#recap-stage-index_style')!
    expect(stage1().textContent).toContain('良性震荡轮动')

    // 触发第一步单步重跑 -> 收到 STAGE_SCHEMA_INVALID + partial -> 归档刷新连续失败至重试耗尽
    const rerunBtn = [...stage1().querySelectorAll('button')].find(b => b.textContent?.includes('仅重跑本步'))!
    await act(async () => rerunBtn.click())
    for (let i = 0; i < 4; i++) await settle()

    // 初始请求 + 3 次重试 = 4 次失败全部耗尽
    expect(failedArchiveAttempts).toBe(4)
    // 运行态与业务错误持续保留，不被清除，也不回退到旧归档 A
    const runState = getRecapPipelineState().runsByDate['2026-10-08']
    expect(runState?.phase).toBe('error')
    expect(runState?.finalStatus).toBe('partial')
    expect(host.textContent).toContain('流内业务错误：模型输出 Schema 校验失败')
    expect(stage1().textContent).toContain('流内业务错误：模型输出 Schema 校验失败')
    expect(stage1().textContent).not.toContain('良性震荡轮动')
    // 展开第一步证据确认新切片与记忆卡保留
    const expandBtn = [...stage1().querySelectorAll('button')].find(b => b.textContent?.includes('展开白盒证据与输入'))!
    await act(async () => expandBtn.click())
    expect(stage1().textContent).toContain('PARTIAL_ERR_SLICE')
    expect(stage1().textContent).toContain('红利平推新记忆M02')

    // 归档接口恢复，点击顶部「刷新」后平滑交还服务端归档并清除临时运行态
    failArchiveRefresh = false
    recoveredArchive = true
    const refreshBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.trim() === '刷新')!
    await act(async () => refreshBtn.click())
    await settle()

    expect(getRecapPipelineState().runsByDate['2026-10-08']).toBeUndefined()
    expect(stage1().textContent).toContain('服务端已落盘：STAGE_SCHEMA_INVALID 校验失败')
    expect(stage1().textContent).toContain('红利平推新记忆M02')
    expect(stage1().textContent).not.toContain('流内业务错误：模型输出 Schema 校验失败')
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it('R5-1: keeps stage 2 fresh M04 slice when only stale_upstream flips from upstream rerun, then hands off on real stage 2 execution', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const m04 = {
    id: 'M04', stage: 'abnormal_ecology' as const, title: '绕异动抱团新记忆M04', condition: '异动生态切换',
    principle: '优先绕异动抱团', enabled: true, source_note: '新增', updated_at: '2026-01-04T00:00:00+08:00',
  }
  const archiveBase = sampleArchive('2026-10-08')
  const archiveUpstreamOnly: RecapPipelineArchive = {
    ...archiveBase,
    updated_at: '2026-10-08T18:10:00+08:00',
    stages: {
      ...archiveBase.stages,
      index_style: {
        ...archiveBase.stages.index_style!,
        output: { ...archiveBase.stages.index_style!.output!, verdict_tag: '上游新结论' },
      },
      abnormal_ecology: { ...archiveBase.stages.abnormal_ecology!, stale_upstream: true },
    },
  }
  const archiveStage2Executed: RecapPipelineArchive = {
    ...archiveUpstreamOnly,
    updated_at: '2026-10-08T18:20:00+08:00',
    stages: {
      ...archiveUpstreamOnly.stages,
      abnormal_ecology: {
        ...archiveUpstreamOnly.stages.abnormal_ecology!,
        stale_upstream: false,
        injected_memories_snapshot: [m04],
        output: {
          stage: 'abnormal_ecology', verdict_tag: '第二步真实新执行结论', summary_80c: '新执行结果已落盘',
          key_points: ['新执行要点'], cited_memory_ids: ['M04'],
        },
      },
    },
  }

  let serverArchive = archiveBase
  mocks.publication.mockResolvedValue({ as_of: '2026-10-08', published: false, overview: null })
  mocks.pipelineArchive.mockImplementation(async () => ({ status: 'ok', archive: structuredClone(serverArchive) }))
  mocks.rerunStage.mockImplementation((asOf, stage, opts) => mocks.realRerunStage!(asOf, stage, opts))
  mocks.rerunStream.mockImplementation(async function* (): AsyncGenerator<RecapPipelineStreamEvent> {
    yield { type: 'stage_start', stage: 'abnormal_ecology', index: 2 }
    yield {
      type: 'stage_slice', stage: 'abnormal_ecology',
      data_slice: { fresh_marker: 'STAGE2_FRESH_M04' }, upstream_tags: [], injected_memories_snapshot: [m04],
    }
  })

  const adminUser = { ...guestUser, id: 'admin-r5-1', role: 'admin' as const }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={adminUser}>
        <MemoryRouter initialEntries={['/review?date=2026-10-08&stage=abnormal_ecology']}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()

    const stage2 = () => host.querySelector('#recap-stage-abnormal_ecology')!
    const rerunBtn = [...stage2().querySelectorAll('button')].find(b => b.textContent?.includes('仅重跑本步'))!
    await act(async () => rerunBtn.click())
    await settle()

    // 另一端仅重跑第一步导致第二步 stale_upstream=true：刷新后仍保留 M04 与空结论，不回显旧结论
    serverArchive = archiveUpstreamOnly
    const refreshBtn = () => [...host.querySelectorAll('button')].find(b => b.textContent?.trim() === '刷新')!
    await act(async () => refreshBtn().click())
    await settle()
    expect(stage2().textContent).toContain('STAGE2_FRESH_M04')
    expect(stage2().textContent).toContain('绕异动抱团新记忆M04')
    expect(stage2().textContent).not.toContain('绕异动抱团占优')

    // 另一端真正执行第二步后刷新：平滑切到新执行结论
    serverArchive = archiveStage2Executed
    await act(async () => refreshBtn().click())
    await settle()
    expect(stage2().textContent).toContain('第二步真实新执行结论')
    expect(stage2().textContent).not.toContain('STAGE2_FRESH_M04')
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it('R5-2: disables start during stale archive refetch and archive fetch errors, then allows start with trusted baseline once recovered', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-10-08T16:00:00+08:00'))

  let archiveCalls = 0
  let resolveStaleRefetch!: (v: { status: 'ok'; archive: RecapPipelineArchive }) => void
  const archiveA = sampleArchive('2026-10-08')
  mocks.publication.mockResolvedValue({ as_of: '2026-10-08', published: false, overview: null })
  mocks.pipelineArchive.mockImplementation(() => {
    archiveCalls += 1
    if (archiveCalls === 1) return Promise.resolve({ status: 'not_run' as const, date: '2026-10-08' })
    if (archiveCalls === 2) return new Promise(resolve => { resolveStaleRefetch = resolve })
    if (archiveCalls === 3) return Promise.reject(new Error('503 archive refresh failed'))
    return Promise.resolve({ status: 'ok' as const, archive: structuredClone(archiveA) })
  })

  const adminUser = { ...guestUser, id: 'admin-r5-2', role: 'admin' as const }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div')
  let root = createRoot(host)
  const renderPage = () => root.render(
    <AuthContext.Provider value={adminUser}>
      <MemoryRouter initialEntries={['/review?date=2026-10-08']}>
        <QueryClientProvider client={qc}><Review /></QueryClientProvider>
      </MemoryRouter>
    </AuthContext.Provider>,
  )
  try {
    // 1. 首次加载确认 not_run -> 允许启动
    await act(async () => renderPage())
    await settle()
    const runBtn = () => [...host.querySelectorAll('button')].find(b => b.textContent?.includes('运行四步研判'))!
    expect(runBtn().disabled).toBe(false)

    // 2. 卸载 32 秒后重入（缓存已 stale 且重拉挂起）-> 首帧即禁用，不得用过期 not_run 基准启动
    await act(async () => root.unmount())
    vi.advanceTimersByTime(32_000)
    root = createRoot(host)
    await act(async () => renderPage())
    expect(runBtn().disabled).toBe(true)
    await act(async () => runBtn().click())
    expect(mocks.runPipeline).not.toHaveBeenCalled()

    await act(async () => resolveStaleRefetch({ status: 'ok', archive: structuredClone(archiveA) }))
    await settle()
    expect(runBtn().disabled).toBe(false)

    // 3. 已有归档后刷新失败 -> 顶部运行禁用且显示错误重试，防止 baselineKnown=false 启动
    const refreshBtn = () => [...host.querySelectorAll('button')].find(b => b.textContent?.trim() === '刷新')!
    await act(async () => refreshBtn().click())
    await settle()
    expect(runBtn().disabled).toBe(true)
    expect(host.textContent).toContain('加载四步白盒研判归档失败')
    await act(async () => runBtn().click())
    expect(mocks.runPipeline).not.toHaveBeenCalled()

    // 4. 再次刷新恢复成功 -> 重新解锁且以可信基准启动
    await act(async () => refreshBtn().click())
    await settle()
    const stage1Rerun = () => [...host.querySelector('#recap-stage-index_style')!.querySelectorAll('button')]
      .find(b => b.textContent?.includes('仅重跑本步'))!
    expect(runBtn().disabled).toBe(false)
    expect(stage1Rerun().disabled).toBe(false)
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it('R5-3: disables stage rerun during default date refetch and failure instead of submitting stale viewDate, while explicit ?date= stays runnable', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const archive26 = sampleArchive('2026-11-26')
  let datesCall = 0
  let resolvePendingDates!: (v: { dates: string[]; default_date?: string | null }) => void
  let rejectFailedDates!: (err: Error) => void
  mocks.publication.mockResolvedValue({ as_of: '2026-11-26', published: false, overview: null })
  mocks.pipelineDates.mockImplementation(() => {
    datesCall += 1
    if (datesCall === 1) return Promise.resolve({ dates: ['2026-11-26'], default_date: '2026-11-26' })
    if (datesCall === 2) return new Promise(resolve => { resolvePendingDates = resolve })
    return new Promise((_resolve, reject) => { rejectFailedDates = reject })
  })
  mocks.pipelineArchive.mockImplementation(async (d?: string) => (
    d === '2026-11-26'
      ? { status: 'ok', archive: structuredClone(archive26) }
      : { status: 'not_run', date: d ?? '' }
  ))
  mocks.rerunStage.mockImplementation((asOf, stage, opts) => mocks.realRerunStage!(asOf, stage, opts))
  mocks.rerunStream.mockImplementation(async function* (): AsyncGenerator<RecapPipelineStreamEvent> {
    throw new Error('该日期正在运行四步研判，请稍后重试')
  })

  const adminUser = { ...guestUser, id: 'admin-r5-3', role: 'admin' as const }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={adminUser}>
        <MemoryRouter initialEntries={['/review']}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()

    const stage1Rerun = () => [...host.querySelector('#recap-stage-index_style')!.querySelectorAll('button')]
      .find(b => b.textContent?.includes('仅重跑本步'))!
    const runBtn = () => [...host.querySelectorAll('button')].find(b => b.textContent?.includes('运行四步研判'))!

    // 1. 单步重跑遇到 409，保留 2026-11-26 的既有任务展示 (viewDate=2026-11-26)
    await act(async () => stage1Rerun().click())
    await settle()
    expect(mocks.rerunStage).toHaveBeenCalledTimes(1)
    mocks.rerunStage.mockClear()

    // 2. 点击刷新使 /pipeline/dates 挂起：顶部运行与卡片单步重跑同时禁用，不得用 viewDate 提交 26 日
    const refreshBtn = () => [...host.querySelectorAll('button')].find(b => b.textContent?.trim() === '刷新')!
    await act(async () => refreshBtn().click())
    await settle()
    expect(runBtn().disabled).toBe(true)
    expect(stage1Rerun().disabled).toBe(true)
    await act(async () => stage1Rerun().click())
    expect(mocks.rerunStage).not.toHaveBeenCalled()

    // 3. 恢复后再触发一次失败：失败期间单步重跑同样保持禁用
    await act(async () => resolvePendingDates({ dates: ['2026-11-26'], default_date: '2026-11-26' }))
    await settle()
    await act(async () => refreshBtn().click())
    await act(async () => rejectFailedDates(new Error('dates down')))
    await settle()
    expect(runBtn().disabled).toBe(true)
    expect(stage1Rerun().disabled).toBe(true)
    await act(async () => stage1Rerun().click())
    expect(mocks.rerunStage).not.toHaveBeenCalled()
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it('R5-4: does not briefly flash stale archive conclusion between done event and stream EOF after an in-run manual refresh', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const archiveA = sampleArchive('2026-10-08')
  const persistedPartial: RecapPipelineArchive = {
    ...archiveA,
    status: 'partial',
    updated_at: '2026-10-08T18:35:00+08:00',
    stages: {
      ...archiveA.stages,
      index_style: {
        status: 'error', elapsed_ms: 410, data_slice: { slice_ver: 'POST_EOF_SLICE' },
        upstream_tags: [], injected_memories_snapshot: [], output: null,
        stale_upstream: false, error: '服务端已落盘校验错误',
      },
    },
  }

  let serverArchive = archiveA
  let releaseDone!: () => void
  let releaseEof!: () => void
  const doneGate = new Promise<void>(resolve => { releaseDone = resolve })
  const eofGate = new Promise<void>(resolve => { releaseEof = resolve })

  mocks.publication.mockResolvedValue({ as_of: '2026-10-08', published: false, overview: null })
  mocks.pipelineArchive.mockImplementation(async () => ({ status: 'ok', archive: structuredClone(serverArchive) }))
  mocks.rerunStage.mockImplementation((asOf, stage, opts) => mocks.realRerunStage!(asOf, stage, opts))
  mocks.rerunStream.mockImplementation(async function* (): AsyncGenerator<RecapPipelineStreamEvent> {
    yield { type: 'stage_start', stage: 'index_style', index: 1 }
    yield {
      type: 'stage_slice', stage: 'index_style',
      data_slice: { slice_ver: 'POST_EOF_SLICE' }, upstream_tags: [], injected_memories_snapshot: [],
    }
    await doneGate
    yield { type: 'error', stage: 'index_style', code: 'STAGE_SCHEMA_INVALID', message: '流内Schema校验失败' }
    yield { type: 'done', as_of: '2026-10-08', status: 'partial' }
    await eofGate
  })

  const adminUser = { ...guestUser, id: 'admin-r5-4', role: 'admin' as const }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={adminUser}>
        <MemoryRouter initialEntries={['/review?date=2026-10-08']}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()

    const stage1 = () => host.querySelector('#recap-stage-index_style')!
    const rerunBtn = [...stage1().querySelectorAll('button')].find(b => b.textContent?.includes('仅重跑本步'))!
    await act(async () => rerunBtn.click())
    await settle()

    // 1. 重跑期间手动刷新拿到内容未变的旧归档 A（使 dataUpdateCount 递增）
    const refreshBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.trim() === '刷新')!
    await act(async () => refreshBtn.click())
    await settle()

    // 2. 释放 error + done，但暂不关闭流 EOF：页面必须保留本次错误，不得短暂回显旧结论「良性震荡轮动」
    serverArchive = persistedPartial
    await act(async () => releaseDone())
    await settle()
    expect(getRecapPipelineState().runsByDate['2026-10-08']?.streamClosed).toBe(false)
    expect(stage1().textContent).toContain('流内Schema校验失败')
    expect(stage1().textContent).not.toContain('良性震荡轮动')

    // 3. 关闭流 EOF -> 触发终态后的归档刷新 -> 交还服务端落盘归档并清除运行态
    await act(async () => releaseEof())
    await settle()
    expect(getRecapPipelineState().runsByDate['2026-10-08']).toBeUndefined()
    expect(stage1().textContent).toContain('服务端已落盘校验错误')
    expect(stage1().textContent).not.toContain('良性震荡轮动')
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it.each([
  { label: 'explicit date', entry: '/review?date=2026-10-08' },
  { label: 'default date', entry: '/review' },
])('R6-1 ($label): hands off to latest server archive C after 310s cache GC even when prior query had dataUpdateCount > 1', async ({ entry }) => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-10-08T16:45:00+08:00'))

  const archiveA = sampleArchive('2026-10-08')
  const archiveB: RecapPipelineArchive = {
    ...archiveA,
    updated_at: '2026-10-08T17:00:00+08:00',
    stages: {
      ...archiveA.stages,
      index_style: {
        ...archiveA.stages.index_style!,
        output: {
          stage: 'index_style', verdict_tag: '后台重跑结论B', summary_80c: '重跑 B 结论',
          key_points: ['要点 B'], cited_memory_ids: [],
        },
      },
    },
  }
  const archiveC: RecapPipelineArchive = {
    ...archiveA,
    updated_at: '2026-10-08T17:03:00+08:00',
    stages: {
      ...archiveA.stages,
      index_style: {
        ...archiveA.stages.index_style!,
        output: {
          stage: 'index_style', verdict_tag: '另一端最新结论C', summary_80c: '最新归档 C 结论',
          key_points: ['要点 C'], cited_memory_ids: [],
        },
      },
    },
  }

  let serverArchive = archiveA
  let releaseStream!: () => void
  const streamGate = new Promise<void>(resolve => { releaseStream = resolve })
  mocks.publication.mockResolvedValue({ as_of: '2026-10-08', published: false, overview: null })
  mocks.pipelineDates.mockResolvedValue({ dates: ['2026-10-08'], default_date: '2026-10-08' })
  mocks.pipelineArchive.mockImplementation(async () => ({ status: 'ok', archive: structuredClone(serverArchive) }))
  mocks.rerunStage.mockImplementation((asOf, stage, opts) => mocks.realRerunStage!(asOf, stage, opts))
  mocks.rerunStream.mockImplementation(async function* (): AsyncGenerator<RecapPipelineStreamEvent> {
    yield { type: 'stage_start', stage: 'index_style', index: 1 }
    yield { type: 'stage_slice', stage: 'index_style', data_slice: { run: 'B' }, upstream_tags: [], injected_memories_snapshot: [] }
    await streamGate
    yield { type: 'stage_done', stage: 'index_style', elapsed_ms: 420, output: archiveB.stages.index_style!.output! }
    yield { type: 'done', as_of: '2026-10-08', status: 'completed' }
  })

  const adminUser = { ...guestUser, id: `admin-r6-${entry}`, role: 'admin' as const }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div')
  let root = createRoot(host)
  const renderPage = () => root.render(
    <AuthContext.Provider value={adminUser}>
      <MemoryRouter initialEntries={[entry]}>
        <QueryClientProvider client={qc}><Review /></QueryClientProvider>
      </MemoryRouter>
    </AuthContext.Provider>,
  )
  try {
    await act(async () => renderPage())
    await settle()

    // 运行前额外刷新一次，使旧 Query 实例的 dataUpdateCount 达到 2
    const refreshBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.trim() === '刷新')!
    await act(async () => refreshBtn.click())
    await settle()

    // 启动重跑 B 后离开页面，B 在后台完成，随后服务端更新为归档 C
    const stage1Rerun = [...host.querySelector('#recap-stage-index_style')!.querySelectorAll('button')]
      .find(b => b.textContent?.includes('仅重跑本步'))!
    await act(async () => stage1Rerun.click())
    await settle()
    await act(async () => root.unmount())

    serverArchive = archiveB
    await act(async () => releaseStream())
    await settle()
    expect(getRecapPipelineState().runsByDate['2026-10-08']?.terminalArchiveUpdateCount).toBe(2)

    // 推进 310 秒触发 React Query 默认 5 分钟 GC 回收原查询实例，服务端此时已为 C
    serverArchive = archiveC
    await act(async () => { await vi.advanceTimersByTimeAsync(310_000) })

    // 重新进入页面：新查询实例首次成功取得 C（dataUpdateCount=1）应立即交接展示 C，而非卡在旧 B
    root = createRoot(host)
    await act(async () => renderPage())
    await settle()

    const stage1 = host.querySelector('#recap-stage-index_style')!
    expect(getRecapPipelineState().runsByDate['2026-10-08']).toBeUndefined()
    expect(host.textContent).toContain('17:03')
    expect(stage1.textContent).toContain('另一端最新结论C')
    expect(stage1.textContent).not.toContain('后台重跑结论B')
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it('opens DistillDraftModal from MemoryPlaybookDrawer while keeping Review header trigger working', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  mocks.publication.mockResolvedValue({ as_of: '2026-10-08', published: false, overview: null })
  mocks.pipelineArchive.mockResolvedValue({ status: 'ok', archive: sampleArchive('2026-10-08') })
  const adminUser = { ...guestUser, id: 'admin-drawer-distill', role: 'admin' as const }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div')
  const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={adminUser}>
        <MemoryRouter initialEntries={['/review?date=2026-10-08']}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()

    // 抽屉内「AI 蒸馏」入口打开 DistillDraftModal
    const drawerBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('长期记忆卡'))!
    await act(async () => drawerBtn.click())
    const drawerDialog = await waitForSelector(host, '[role="dialog"][aria-label="长期记忆卡库"]')
    expect(drawerDialog).toBeTruthy()
    const drawerDistillBtn = [...drawerDialog.querySelectorAll('button')].find(b => b.textContent?.includes('AI 蒸馏'))!
    await act(async () => drawerDistillBtn.click())
    const distillDialog = await waitForSelector(host, '[role="dialog"][aria-label="复盘思路蒸馏"]')
    expect(distillDialog).toBeTruthy()
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it('passes archive scorecard down to PipelineStageCard to render D+1/D+3 badges', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  mocks.publication.mockResolvedValue({ as_of: '2026-10-08', published: false, overview: null })
  mocks.pipelineArchive.mockResolvedValue({
    status: 'ok',
    archive: sampleArchive('2026-10-08'),
    scorecard: {
      d1_due_date: '2026-10-09',
      d3_due_date: '2026-10-13',
      stages: {
        index_style: { verdict: 'range_structural', verdict_tag: '良性震荡轮动', d1: 'hit', d3: 'pending' },
      },
    },
  })
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div')
  const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={guestUser}>
        <MemoryRouter initialEntries={['/review?date=2026-10-08']}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()
    expect(host.querySelector('[data-scorecard-badge="index_style-D+1"]')?.textContent).toContain('已验证命中')
    expect(host.querySelector('[data-scorecard-badge="index_style-D+3"]')?.textContent).toContain('待到期')
  } finally { await act(async () => root.unmount()); qc.clear() }
})

it('F8: flattens Review init into a single /api/market-recap/init request and hydrates dragon_tiger cache', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  mocks.recapInit.mockReset().mockResolvedValue({
    dates: ['2026-10-08'],
    default_date: '2026-10-08',
    resolved_date: '2026-10-08',
    publication: {
      as_of: '2026-10-08',
      published: true,
      published_at: '2026-10-08T16:10:00+08:00',
      overview: {
        as_of: '2026-10-08',
        quote_status: {},
        indices: [{ symbol: '000001.SH', name: '上证指数', change_pct: 1.25 }],
        breadth: { total: 5000, up: 3200, down: 1600, flat: 200, up_pct: 64, down_pct: 32 },
        amount: { total: 1.2e12, avg: 2.4e8 },
        boards: [],
        limit: { limit_up: 80, broken: 10, failed: 5, limit_down: 3, max_boards: 5, seal_rate: 88, tiers: [] },
        distribution: [],
        trend: { above_ma5: 0, above_ma20: 0, above_ma60: 0, above_ma5_pct: null, above_ma20_pct: null, above_ma60_pct: null, new_high: 0, new_low: 0 },
        activity: { avg_turnover: 0, high_turnover: 0, high_vol_ratio: 0, vol_ratio: 0 },
        radar: [],
        emotion: { score: 68, label: '偏强' },
        top_gainers: [],
        top_losers: [],
        turnover_leaders: [],
        active_leaders: [],
        concept_rank: { leading: [], lagging: [] },
        industry_rank: { leading: [], lagging: [] },
      },
    },
    archive: { status: 'ok', archive: sampleArchive('2026-10-08') },
    dragon_tiger: {
      state: 'ok',
      trade_date: '2026-10-08',
      all: { stock_count: 1, stock_items: [{ thscode: '000001.SZ', name: '平安银行', net_value: 1e8 }] },
      org: { stock_count: 0, stock_items: [] },
      hot_money: { count: 0, hot_money_items: [] },
    },
  })
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div')
  const root = createRoot(host)
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={guestUser}>
        <MemoryRouter initialEntries={['/review']}>
          <QueryClientProvider client={qc}><Review /></QueryClientProvider>
        </MemoryRouter>
      </AuthContext.Provider>,
    ))
    await settle()

    expect(mocks.recapInit).toHaveBeenCalledTimes(1)
    expect(mocks.recapInit).toHaveBeenCalledWith(undefined)
    expect(mocks.pipelineDates).not.toHaveBeenCalled()
    expect(mocks.pipelineArchive).not.toHaveBeenCalled()
    expect(mocks.publication).not.toHaveBeenCalled()
    expect(mocks.dragonTiger).not.toHaveBeenCalled()
    expect(host.textContent).toContain('偏强')
    expect(host.textContent).toContain('平安银行')
    expect(host.textContent).toContain('主线证伪降级轮动')
  } finally { await act(async () => root.unmount()); qc.clear() }
})
