// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { MemoryCard } from '@/lib/api'
import { MemoryPlaybookDrawer } from './MemoryPlaybookDrawer'

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  create: vi.fn(),
  update: vi.fn(),
  del: vi.fn(),
}))

vi.mock('@/lib/api', () => ({
  api: {
    recapMemoriesList: mocks.list,
    recapMemoryCreate: mocks.create,
    recapMemoryUpdate: mocks.update,
    recapMemoryDelete: mocks.del,
  },
}))

async function settle() {
  for (let i = 0; i < 4; i++) {
    await act(async () => { await new Promise(r => setTimeout(r, 0)) })
  }
}

async function setControlValue(el: HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement, value: string) {
  const proto = el instanceof HTMLTextAreaElement
    ? HTMLTextAreaElement.prototype
    : el instanceof HTMLSelectElement
      ? HTMLSelectElement.prototype
      : HTMLInputElement.prototype
  const setter = Object.getOwnPropertyDescriptor(proto, 'value')!.set!
  await act(async () => {
    setter.call(el, value)
    el.dispatchEvent(new Event('input', { bubbles: true }))
    el.dispatchEvent(new Event('change', { bubbles: true }))
  })
}

const sampleCards: MemoryCard[] = [
  {
    id: 'M01',
    stage: 'index_style',
    title: '存量旧卡护盘失真',
    condition: '上证护盘但创业板弱于 5 日线',
    principle: '深 V 反抽默认斜率修正，次日缩量即证伪',
    enabled: true,
    source_note: '内置初始记忆卡',
    updated_at: '2026-01-01T00:00:00+08:00',
  },
  {
    id: 'M_PEND',
    stage: 'index_style',
    title: '多维度转折窗口识别',
    condition: '日线或60分钟接近低九窗口',
    principle: '分记时间信号与20日低点位置距离',
    invalidation_condition: '次日放量破低且跌停数扩大',
    verification_status: 'pending',
    revision: 2,
    data_requirements: { any_of: ['sh_daily_nine', 'sh_intraday_5d'], optional: ['sh_position_20d'] },
    enabled: false,
    source_note: '候选模板',
    updated_at: '2026-01-02T00:00:00+08:00',
  },
  {
    id: 'M_VER',
    stage: 'index_style',
    title: '止跌启动分级确认',
    condition: '上证近两日止跌且低点抬升',
    principle: '按止跌观察、共振观察、启动确认、升级确认四档控制结论强度',
    invalidation_condition: '次日反包吞没阳线实体',
    verification_status: 'verified',
    revision: 2,
    data_requirements: { all_of: ['sh_daily_2d'], any_of: [], optional: ['sh_position_20d'] },
    enabled: true,
    source_note: '2026 样本回测',
    updated_at: '2026-01-03T00:00:00+08:00',
  },
  {
    id: 'M_DEP',
    stage: 'branch_verdict',
    title: '已废弃旧规则',
    condition: '旧版题材轮动假设',
    principle: '已被新规则替代',
    verification_status: 'deprecated',
    revision: 1,
    enabled: false,
    source_note: '',
    updated_at: '2026-01-04T00:00:00+08:00',
  },
]

describe('MemoryPlaybookDrawer', () => {
  let host: HTMLDivElement
  let root: ReturnType<typeof createRoot>
  let qc: QueryClient

  beforeEach(() => {
    Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
    vi.clearAllMocks()
    mocks.list.mockResolvedValue({ seeded: true, cards: sampleCards })
    host = document.createElement('div')
    document.body.append(host)
    root = createRoot(host)
    qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  })

  afterEach(async () => {
    await act(async () => root.unmount())
    qc.clear()
    host.remove()
  })

  it('shows two independent long-term badges, 3 sections without empty invalidation, version tags, disables deprecated toggle, and hides JSON & fact keys', async () => {
    const onOpenDistill = vi.fn()
    await act(async () => root.render(
      <MemoryRouter>
        <QueryClientProvider client={qc}>
          <MemoryPlaybookDrawer open isAdmin aiAvailable onOpenDistill={onOpenDistill} onClose={vi.fn()} />
        </QueryClientProvider>
      </MemoryRouter>,
    ))
    await settle()

    // 四种验证状态 + 两种启停状态
    expect(host.textContent).toContain('未验证')
    expect(host.textContent).toContain('待验证')
    expect(host.textContent).toContain('已验证')
    expect(host.textContent).toContain('已弃用')
    expect(host.textContent).toContain('已启用')
    expect(host.textContent).toContain('未启用')

    // 结构化正文：适用场景、复盘思路、非空反证条件；旧卡无反证条件不占行
    expect(host.textContent).toContain('适用场景：上证护盘但创业板弱于 5 日线')
    expect(host.textContent).toContain('复盘思路：深 V 反抽默认斜率修正，次日缩量即证伪')
    expect(host.textContent).toContain('反证条件：次日放量破低且跌停数扩大')
    const legacyCardEl = [...host.querySelectorAll('div')].find(
      el => el.textContent?.includes('存量旧卡护盘失真') && el.textContent?.includes('内置初始记忆卡') && !el.textContent?.includes('多维度转折窗口识别'),
    )!
    expect(legacyCardEl.textContent).not.toContain('反证条件：')
    expect(legacyCardEl.textContent).not.toContain('v1')
    expect(host.textContent).toContain('v2')

    // 严禁暴露 JSON 导入/导出、空壳验证记录面板或内部数据依赖键名
    expect(host.textContent).not.toMatch(/JSON|导入|导出|验证记录/)
    expect(host.textContent).not.toContain('sh_intraday_5d')
    expect(host.textContent).not.toContain('sh_daily_nine')
    expect(host.textContent).not.toContain('sh_daily_2d')

    // 已弃用卡片开关禁用且给出明确原因提示
    const depSwitch = host.querySelector('button[role="switch"][aria-label*="已废弃旧规则"]') as HTMLButtonElement
    expect(depSwitch.disabled).toBe(true)
    expect(depSwitch.title).toContain('已弃用')
    expect(host.textContent).toContain('已弃用卡片不可启用')

    // 顶部 AI 蒸馏入口触发回调
    const distillBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('AI 蒸馏'))!
    await act(async () => distillBtn.click())
    expect(onOpenDistill).toHaveBeenCalledTimes(1)
  })

  it('creates memories with pending+disabled defaults and strictly isolates create vs edit & close reset', async () => {
    mocks.create.mockResolvedValue({ ...sampleCards[1], id: 'M_NEW' })
    const renderDrawer = (open: boolean) => act(async () => root.render(
      <MemoryRouter>
        <QueryClientProvider client={qc}>
          <MemoryPlaybookDrawer open={open} isAdmin onClose={vi.fn()} />
        </QueryClientProvider>
      </MemoryRouter>,
    ))
    await renderDrawer(true)
    await settle()

    // 先打开编辑态，再直接点「新增记忆」，验证表单完全清空且提交走 create
    const editBtn = host.querySelector('button[aria-label="编辑 止跌启动分级确认"]') as HTMLButtonElement
    await act(async () => editBtn.click())
    const titleInputEdit = host.querySelector('input[placeholder*="标题"]') as HTMLInputElement
    expect(titleInputEdit.value).toBe('止跌启动分级确认')

    const newBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.trim() === '新增记忆')!
    await act(async () => newBtn.click())
    const titleInputCreate = host.querySelector('input[placeholder*="标题"]') as HTMLInputElement
    expect(titleInputCreate.value).toBe('')

    await setControlValue(titleInputCreate, '新规则标题')
    const [conditionInput, principleInput, invalidationInput] = [...host.querySelectorAll('textarea')] as HTMLTextAreaElement[]
    await setControlValue(conditionInput, '缩量回调至均线')
    await setControlValue(principleInput, '等待次日放量确认再跟进')
    await setControlValue(invalidationInput, '放量跌破均线')
    await setControlValue(host.querySelector('input[placeholder*="复盘偏差"]') as HTMLInputElement, '2026-12 复盘')

    const submitBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('确认新增'))!
    await act(async () => submitBtn.click())
    await settle()

    expect(mocks.create).toHaveBeenCalledWith({
      stage: 'index_style',
      title: '新规则标题',
      condition: '缩量回调至均线',
      principle: '等待次日放量确认再跟进',
      invalidation_condition: '放量跌破均线',
      verification_status: 'pending',
      enabled: false,
      source_note: '2026-12 复盘',
    })
    expect(mocks.update).not.toHaveBeenCalled()

    // 关闭再重开后表单彻底复位
    await act(async () => newBtn.click())
    await setControlValue(host.querySelector('input[placeholder*="标题"]') as HTMLInputElement, '未提交草稿')
    await renderDrawer(false)
    await renderDrawer(true)
    await settle()
    expect(host.querySelector('input[placeholder*="标题"]')).toBeNull()
  })

  it('shows verified-card revert notice only on substantive logic edits, preserves data_requirements, handles deprecated auto-disable and backend errors', async () => {
    mocks.update.mockResolvedValueOnce({ ...sampleCards[2], revision: 3, verification_status: 'pending', enabled: false })
    await act(async () => root.render(
      <MemoryRouter>
        <QueryClientProvider client={qc}>
          <MemoryPlaybookDrawer open isAdmin onClose={vi.fn()} />
        </QueryClientProvider>
      </MemoryRouter>,
    ))
    await settle()

    const editBtn = host.querySelector('button[aria-label="编辑 止跌启动分级确认"]') as HTMLButtonElement
    await act(async () => editBtn.click())

    // 仅改标题：不提示回落待验证
    const titleInput = host.querySelector('input[placeholder*="标题"]') as HTMLInputElement
    await setControlValue(titleInput, '止跌启动分级确认（标题微调）')
    expect(host.textContent).not.toContain('回落为「待验证」')

    // 修改核心复盘思路：弹出清晰提示（递增版本至 v3、回落待验证并自动停用）
    const [, principleInput] = [...host.querySelectorAll('textarea')] as HTMLTextAreaElement[]
    await setControlValue(principleInput, '修订后的四档确认思路')
    expect(host.textContent).toContain('递增版本至 v3')
    expect(host.textContent).toContain('回落为「待验证」')
    expect(host.textContent).toContain('自动停用（未启用）')

    // 提交时保留原有 data_requirements
    const saveBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('保存修改'))!
    await act(async () => saveBtn.click())
    await settle()
    expect(mocks.update).toHaveBeenCalledWith('M_VER', expect.objectContaining({
      title: '止跌启动分级确认（标题微调）',
      principle: '修订后的四档确认思路',
      verification_status: 'verified',
      data_requirements: { all_of: ['sh_daily_2d'], any_of: [], optional: ['sh_position_20d'] },
    }))

    // 验证：切换 stage 触发后端校验失败时清晰展示错误并保留表单
    mocks.update.mockRejectedValueOnce(new Error('当前数据依赖不适用于所选环节'))
    await act(async () => (host.querySelector('button[aria-label="编辑 止跌启动分级确认"]') as HTMLButtonElement).click())
    const selects = [...host.querySelectorAll('select')] as HTMLSelectElement[]
    await setControlValue(selects[0], 'branch_verdict')
    await act(async () => ([...host.querySelectorAll('button')].find(b => b.textContent?.includes('保存修改'))!).click())
    await settle()
    expect(host.querySelector('[role="alert"]')?.textContent).toContain('当前数据依赖不适用于所选环节')
    expect(host.querySelector('input[placeholder*="标题"]')).not.toBeNull()

    // 验证：在编辑表单选择「已弃用」会提示自动停用并提交 enabled: false
    mocks.update.mockResolvedValueOnce({ ...sampleCards[2], verification_status: 'deprecated', enabled: false })
    await setControlValue(selects[0], 'index_style')
    await setControlValue(selects[1], 'deprecated')
    expect(host.textContent).toContain('设为「已弃用」后将自动停用（未启用）')
    await act(async () => ([...host.querySelectorAll('button')].find(b => b.textContent?.includes('保存修改'))!).click())
    await settle()
    expect(mocks.update).toHaveBeenLastCalledWith('M_VER', expect.objectContaining({
      verification_status: 'deprecated',
      enabled: false,
      data_requirements: { all_of: ['sh_daily_2d'], any_of: [], optional: ['sh_position_20d'] },
    }))
  })

  it('closes only the fallback DistillDraftModal when clicking its backdrop without closing the drawer', async () => {
    const onClose = vi.fn()
    await act(async () => root.render(
      <MemoryRouter>
        <QueryClientProvider client={qc}>
          <MemoryPlaybookDrawer open isAdmin aiAvailable onClose={onClose} />
        </QueryClientProvider>
      </MemoryRouter>,
    ))
    await settle()

    const distillBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('AI 蒸馏'))!
    await act(async () => distillBtn.click())
    const modalBackdrop = host.querySelector('[role="dialog"][aria-label="复盘思路蒸馏"]') as HTMLDivElement
    expect(modalBackdrop).toBeTruthy()

    await act(async () => modalBackdrop.click())
    expect(host.querySelector('[role="dialog"][aria-label="复盘思路蒸馏"]')).toBeNull()
    expect(host.querySelector('[role="dialog"][aria-label="长期记忆卡库"]')).toBeTruthy()
    expect(onClose).not.toHaveBeenCalled()
  })

  it('renders Strategy A memory_stats badges (promote, low-win warning without auto-disable, neutral)', async () => {
    mocks.list.mockResolvedValueOnce({
      seeded: true,
      cards: [
        {
          ...sampleCards[1],
          id: 'M_PROMOTE',
          title: '高胜率待验证卡',
          verification_status: 'pending',
          enabled: true,
          memory_stats: { card_id: 'M_PROMOTE', revision: 2, evaluated_days: 14, decided_days: 12, hits: 8, misses: 4, neutrals: 2, hit_rate: 8 / 12 },
        },
        {
          ...sampleCards[2],
          id: 'M_LOW',
          title: '低胜率警示卡',
          verification_status: 'verified',
          enabled: true,
          memory_stats: { card_id: 'M_LOW', revision: 2, evaluated_days: 12, decided_days: 10, hits: 4, misses: 6, neutrals: 2, hit_rate: 0.4 },
        },
        {
          ...sampleCards[0],
          id: 'M_NEU',
          title: '小样本统计卡',
          verification_status: 'pending',
          enabled: true,
          memory_stats: { card_id: 'M_NEU', revision: 1, evaluated_days: 5, decided_days: 3, hits: 2, misses: 1, neutrals: 2, hit_rate: 2 / 3 },
        },
      ],
    })
    await act(async () => root.render(
      <MemoryRouter>
        <QueryClientProvider client={qc}>
          <MemoryPlaybookDrawer open isAdmin onClose={vi.fn()} />
        </QueryClientProvider>
      </MemoryRouter>,
    ))
    await settle()

    expect(host.querySelector('[data-memory-stats="promote"]')?.textContent).toContain('实证胜率 67%（12 次）· 建议标记已验证')
    expect(host.querySelector('[data-memory-stats="warning"]')?.textContent).toContain('实证胜率偏低 40%（10 次）· 建议修订或停用')
    expect(host.querySelector('[data-memory-stats="neutral"]')?.textContent).toContain('近 5 日已评 · 决胜 3 次')
    // 策略 A：低胜率卡片不自动停用，开关仍保持启用
    const lowSwitch = host.querySelector('button[role="switch"][aria-label*="低胜率警示卡"]') as HTMLButtonElement
    expect(lowSwitch.getAttribute('aria-checked')).toBe('true')
    expect(mocks.update).not.toHaveBeenCalled()
  })
})
