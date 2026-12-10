// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, expect, it, vi } from 'vitest'
import { api, type StrategyDetail } from '@/lib/api'
import { CompositeStrategyDialog } from './CompositeStrategyDialog'

vi.mock('@/components/screener/StrategySettingsDialog', () => ({ StrategySettingsDialog: () => null }))

let root: Root | undefined
let host: HTMLDivElement | undefined

afterEach(async () => {
  if (root) await act(async () => root!.unmount())
  host?.remove()
  vi.restoreAllMocks()
})

async function flush() {
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 15)) })
}

it('编辑态延迟响应不会覆盖新建态，且加载失败显式报错不吞错', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.spyOn(api, 'screenerStrategies').mockResolvedValue({
    presets: [{ id: 'child_a', name: '子策略A', source: 'builtin' }] as never,
    load_errors: undefined,
  })
  let resolveEdit!: (detail: StrategyDetail) => void
  vi.spyOn(api, 'strategyGet').mockImplementationOnce(() => new Promise(r => { resolveEdit = r }))

  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)

  // 1. 打开编辑态，请求在途
  await act(async () => {
    root!.render(<CompositeStrategyDialog open editStrategyId="comp_old" onClose={() => {}} />)
  })
  // 2. 切回新建态，再让旧编辑态响应到达
  await act(async () => {
    root!.render(<CompositeStrategyDialog open editStrategyId={null} onClose={() => {}} />)
  })
  await act(async () => {
    resolveEdit({
      id: 'comp_old',
      name: '旧编辑策略',
      description: '旧描述',
      source: 'composite',
      params_defaults: { merge_mode: 'union', min_confirm: 2 },
      composite_children: [{ id: 'child_a', name: '子策略A', source: 'builtin', weight: 1 }],
    } as unknown as StrategyDetail)
  })
  await flush()

  const nameInput = host.querySelector<HTMLInputElement>('input[placeholder="我的叠加策略"]')!
  expect(nameInput.value).toBe('')

  // 3. 编辑加载失败应展示错误而非静默吞错
  vi.spyOn(api, 'strategyGet').mockRejectedValueOnce(new Error('策略读取超时'))
  await act(async () => {
    root!.render(<CompositeStrategyDialog open editStrategyId="comp_fail" onClose={() => {}} />)
  })
  await flush()
  expect(host.textContent).toContain('策略读取超时')
})

it('保存成功后立即关闭弹窗而非留存延时定时器', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.spyOn(api, 'screenerStrategies').mockResolvedValue({
    presets: [{ id: 'child_a', name: '子策略A', source: 'builtin' }] as never,
    load_errors: undefined,
  })
  vi.spyOn(api, 'strategySaveComposite').mockResolvedValue({ strategy_id: 'comp_new' } as never)
  const onClose = vi.fn()

  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)

  await act(async () => {
    root!.render(<CompositeStrategyDialog open editStrategyId={null} onClose={onClose} />)
  })
  await flush()

  const addBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('子策略A'))!
  await act(async () => addBtn.click())
  const createBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.trim() === '创建')!
  await act(async () => createBtn.click())

  expect(onClose).toHaveBeenCalledTimes(1)
})
