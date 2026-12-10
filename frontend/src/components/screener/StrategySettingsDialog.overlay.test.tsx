// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, expect, it, vi } from 'vitest'
import { api, type StrategyDetail } from '@/lib/api'
import { StrategySettingsDialog } from './StrategySettingsDialog'

vi.mock('./SignalPicker', () => ({ SignalPicker: () => null }))
vi.mock('@/components/signals/SignalTriggerActions', () => ({ SignalTriggerActions: () => null }))
vi.mock('@/components/ScoringEditor', () => ({ ScoringEditor: () => null }))

const condition = { left: 'close', op: '>', right: '10', leftDays: 1 }
const detail = (id: string, overlay = [condition]) => ({
  id, name: id, source: 'builtin', execution_backend: 'polars_expr',
  params: [], params_defaults: {}, basic_filter: {}, scoring: {}, entry_signals: [], exit_signals: [],
  overlay_filter: overlay,
}) as unknown as StrategyDetail
let root: Root
let host: HTMLDivElement
let client: QueryClient

afterEach(() => {
  act(() => root?.unmount())
  host?.remove()
  client?.clear()
  vi.restoreAllMocks()
})

async function flush() {
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 15)) })
}

it('保存叠加条件、删除最后一条，并在切换策略时重新初始化', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.spyOn(api, 'strategyGet').mockImplementation(async id => detail(id, id === 'A' ? [condition] : []))
  vi.spyOn(api, 'customSignalsOptions').mockResolvedValue({ fields: [{ key: 'close', label: '收盘价' }], operators: ['>'], kinds: [] })
  const save = vi.spyOn(api, 'strategySaveConfig').mockResolvedValue({ ok: true })
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  const render = async (id: string) => {
    await act(async () => root.render(<QueryClientProvider client={client}><StrategySettingsDialog strategyId={id} onClose={() => {}} /></QueryClientProvider>))
    await flush()
  }
  const click = async (label: string) => {
    const button = [...host.querySelectorAll('button')].find(b => b.textContent?.trim() === label)
    expect(button).toBeTruthy()
    await act(async () => button!.click())
  }
  await render('A')
  expect(host.textContent).toContain('叠加条件')
  await click('保存设置')
  expect(save).toHaveBeenLastCalledWith('A', expect.objectContaining({ overlay_filter: [condition] }))
  await act(async () => host.querySelector<HTMLButtonElement>('[aria-label="删除条件"]')!.click())
  await click('保存设置')
  expect(save).toHaveBeenLastCalledWith('A', expect.objectContaining({ overlay_filter: [] }))
  await render('B')
  expect(host.textContent).toContain('无条件')
  await click('保存设置')
  expect(save).toHaveBeenLastCalledWith('B', expect.objectContaining({ overlay_filter: [] }))
})

it('叠加策略重置保持百分比口径并捕获错误，快速切换丢弃旧请求', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const compDetail = {
    id: 'comp_1',
    name: '叠加一',
    source: 'composite',
    execution_backend: 'composite',
    params: [],
    params_defaults: {},
    basic_filter: {},
    scoring: [],
    entry_signals: [],
    exit_signals: [],
    overlay_filter: [],
    composite_children: [
      { id: 'c1', name: '子一', source: 'builtin', weight: 0.5 },
      { id: 'c2', name: '子二', source: 'builtin', weight: 0.5 },
    ],
  } as unknown as StrategyDetail

  let resolveOld!: (d: StrategyDetail) => void
  const getSpy = vi.spyOn(api, 'strategyGet')
    .mockImplementationOnce(() => new Promise(r => { resolveOld = r }))
    .mockResolvedValueOnce(compDetail)
    .mockResolvedValueOnce(compDetail)
  vi.spyOn(api, 'screenerStrategies').mockResolvedValue({ presets: [], load_errors: undefined })
  vi.spyOn(api, 'customSignalsOptions').mockResolvedValue({ fields: [], operators: [], kinds: [] })
  const resetSpy = vi.spyOn(api, 'strategyResetConfig')
    .mockResolvedValueOnce({ ok: true } as never)
    .mockRejectedValueOnce(new Error('重置接口异常'))

  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)

  // 快速切换 A -> comp_1，旧 A 晚到应被丢弃
  await act(async () => root.render(<QueryClientProvider client={client}><StrategySettingsDialog strategyId="stale_a" onClose={() => {}} /></QueryClientProvider>))
  await act(async () => root.render(<QueryClientProvider client={client}><StrategySettingsDialog strategyId="comp_1" onClose={() => {}} /></QueryClientProvider>))
  await act(async () => resolveOld(detail('stale_a', [])))
  await flush()
  expect(host.textContent).toContain('叠加一')
  expect(host.textContent).toContain('50%')

  // 重置后权重仍按百分比显示 50%，而非 0.5%
  const resetBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('重置默认'))!
  await act(async () => resetBtn.click())
  await flush()
  expect(resetSpy).toHaveBeenCalledTimes(1)
  expect(getSpy).toHaveBeenCalledTimes(3)
  expect(host.textContent).toContain('50%')
  expect(host.textContent).not.toContain('总权重 1%')

  // 重置失败应写入 saveError 而不产生未捕获异常
  await act(async () => resetBtn.click())
  await flush()
  expect(host.textContent).toContain('重置接口异常')
})
