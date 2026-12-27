// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DistillDraftModal } from './DistillDraftModal'

const mocks = vi.hoisted(() => ({
  distill: vi.fn(),
  batchCreate: vi.fn(),
}))

vi.mock('@/lib/api', () => ({
  api: {
    recapMemoriesDistill: mocks.distill,
    recapMemoriesBatchCreate: mocks.batchCreate,
  },
}))

async function settle() {
  for (let i = 0; i < 4; i++) {
    await act(async () => { await new Promise(r => setTimeout(r, 0)) })
  }
}

async function setControlValue(el: HTMLInputElement | HTMLTextAreaElement, value: string) {
  const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype
  const setter = Object.getOwnPropertyDescriptor(proto, 'value')!.set!
  await act(async () => {
    setter.call(el, value)
    el.dispatchEvent(new Event('input', { bubbles: true }))
    el.dispatchEvent(new Event('change', { bubbles: true }))
  })
}

describe('DistillDraftModal', () => {
  let host: HTMLDivElement
  let root: ReturnType<typeof createRoot>
  let qc: QueryClient

  beforeEach(() => {
    Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
    vi.clearAllMocks()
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

  it('previews and edits invalidation_condition and batch-saves with verification_status=pending and enabled=false', async () => {
    const onClose = vi.fn()
    mocks.distill.mockResolvedValue({
      drafts: [
        {
          stage: 'index_style',
          title: '极致缩量与下跌效率衰减',
          condition: '连续下跌后成交额进入60日极低分位',
          principle: '观察下跌斜率是否钝化，禁止提前重仓左侧抄底',
          invalidation_condition: '次日放量长阴跌破阶段低点',
          source_note: '盘后复盘',
        },
        {
          stage: 'branch_verdict',
          title: '中位承接证伪',
          condition: '热点分支中位股普遍大面',
          principle: '降级按轮动处理，不追后排',
          source_note: '盘后复盘',
        },
      ],
    })
    mocks.batchCreate.mockResolvedValue({ cards: [{ id: 'M_1' }, { id: 'M_2' }] })

    await act(async () => root.render(
      <MemoryRouter>
        <QueryClientProvider client={qc}>
          <DistillDraftModal open isAdmin aiAvailable onClose={onClose} />
        </QueryClientProvider>
      </MemoryRouter>,
    ))

    const sourceInput = host.querySelector('#distill-source-text') as HTMLTextAreaElement
    await setControlValue(sourceInput, '今日缩量下跌后下跌效率显著衰减，但若次日放量破低则证伪。')

    const distillBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('提炼草稿'))!
    await act(async () => distillBtn.click())
    await settle()

    expect(host.textContent).toContain('待验证 · 未启用')
    const inv1 = host.querySelector('textarea[aria-label="草稿 1 反证条件"]') as HTMLTextAreaElement
    const inv2 = host.querySelector('textarea[aria-label="草稿 2 反证条件"]') as HTMLTextAreaElement
    expect(inv1.value).toBe('次日放量长阴跌破阶段低点')
    expect(inv2.value).toBe('')

    await setControlValue(inv1, '次日放量长阴跌破 20 日低点并扩大跌停面')

    const commitBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('批量写入已选'))!
    await act(async () => commitBtn.click())
    await settle()

    expect(mocks.batchCreate).toHaveBeenCalledTimes(1)
    expect(mocks.batchCreate).toHaveBeenCalledWith([
      {
        stage: 'index_style',
        title: '极致缩量与下跌效率衰减',
        condition: '连续下跌后成交额进入60日极低分位',
        principle: '观察下跌斜率是否钝化，禁止提前重仓左侧抄底',
        invalidation_condition: '次日放量长阴跌破 20 日低点并扩大跌停面',
        verification_status: 'pending',
        source_note: '盘后复盘',
        enabled: false,
      },
      {
        stage: 'branch_verdict',
        title: '中位承接证伪',
        condition: '热点分支中位股普遍大面',
        principle: '降级按轮动处理，不追后排',
        invalidation_condition: '',
        verification_status: 'pending',
        source_note: '盘后复盘',
        enabled: false,
      },
    ])
    expect(onClose).toHaveBeenCalledTimes(1)
  })
})
