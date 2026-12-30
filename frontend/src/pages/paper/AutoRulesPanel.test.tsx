// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { PaperAutoRule, User } from '@/lib/api'
import { AuthContext } from '@/lib/auth'
import { AutoRulesPanel } from './AutoRulesPanel'
import { SetupCard } from './SetupCard'

const mocks = vi.hoisted(() => ({
  paperAutoRules: vi.fn(),
  paperAutoRuleCreate: vi.fn(),
  paperAutoRuleUpdate: vi.fn(),
  paperAutoRuleSetEnabled: vi.fn(),
  paperAutoRuleDelete: vi.fn(),
  paperCreateAccount: vi.fn(),
  screenerStrategies: vi.fn(async () => ({ presets: [{ id: 'sg_1', name: '策略一' }] })),
  monitorRulesList: vi.fn(async () => ({ rules: [{ id: 'mr_1', name: '规则一', enabled: true }] })),
}))

vi.mock('@/lib/api', async importOriginal => {
  const actual = await importOriginal<typeof import('@/lib/api')>()
  return { ...actual, api: { ...actual.api, ...mocks } }
})

async function settle() {
  for (let i = 0; i < 4; i++) {
    await act(async () => { await new Promise(r => setTimeout(r, 0)) })
  }
}

async function setInput(el: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
  await act(async () => {
    setter.call(el, value)
    el.dispatchEvent(new Event('input', { bubbles: true }))
    el.dispatchEvent(new Event('change', { bubbles: true }))
  })
}

const sampleEveningRule: PaperAutoRule = {
  id: 'arule_ep1',
  name: '晚报主线低吸',
  match_kind: 'evening_plan',
  match_id: 'A,B',
  side: 'auto',
  size_mode: 'evening_cap',
  size_value: 15,
  order_type: 'market',
  cooldown_days: 3,
  max_positions: 6,
  respect_recap_warnings: true,
  enabled: true,
  created_at: '2026-12-01T09:00:00+08:00',
}

describe('AutoRulesPanel & SetupCard evening_plan', () => {
  let host: HTMLDivElement
  let root: ReturnType<typeof createRoot>
  let qc: QueryClient

  beforeEach(() => {
    Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
    vi.clearAllMocks()
    mocks.paperAutoRules.mockResolvedValue({ rules: [sampleEveningRule] })
    mocks.paperAutoRuleCreate.mockResolvedValue({ rule: sampleEveningRule })
    mocks.paperAutoRuleUpdate.mockResolvedValue({ rule: sampleEveningRule })
    mocks.paperCreateAccount.mockResolvedValue({ account: { id: 'acc_new', status: 'active' } })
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

  it('creates and edits evening_plan rules with pool multi-select, evening_cap, and respect_recap_warnings, resetting form cleanly for non-admin', async () => {
    await act(async () => root.render(
      <AuthContext.Provider value={{ id: 'u1', role: 'guest' } as User}>
        <QueryClientProvider client={qc}>
          <AutoRulesPanel acc="default" />
        </QueryClientProvider>
      </AuthContext.Provider>,
    ))
    await settle()

    // 列表正确展示 evening_plan 规则与过滤复盘预警徽章
    expect(host.textContent).toContain('晚报主线低吸')
    expect(host.textContent).toContain('A/B 池')
    expect(host.textContent).toContain('晚报动态仓位')
    expect(host.textContent).toContain('过滤复盘预警')

    // 进入编辑态 -> 校验表单回填并走 PUT update
    const editBtn = host.querySelector('button[aria-label="编辑规则 晚报主线低吸"]') as HTMLButtonElement
    await act(async () => editBtn.click())
    const nameInputEdit = host.querySelector('input[placeholder*="晚报"]') as HTMLInputElement
    expect(nameInputEdit.value).toBe('晚报主线低吸')
    // 普通用户也能选晚报计划但隐藏监控规则
    expect([...host.querySelectorAll('button')].some(b => b.textContent === '晚报计划')).toBe(true)
    expect([...host.querySelectorAll('button')].some(b => b.textContent === '跟监控规则')).toBe(false)

    // 勾选添加 W 池并关闭 respect_recap_warnings 后保存
    await act(async () => ([...host.querySelectorAll('button')].find(b => b.textContent === 'W 洗盘')!).click())
    const recapCheckbox = host.querySelector('input[type="checkbox"]') as HTMLInputElement
    expect(recapCheckbox.checked).toBe(true)
    await act(async () => recapCheckbox.click())
    await act(async () => ([...host.querySelectorAll('button')].find(b => b.textContent === '保存修改')!).click())
    await settle()

    expect(mocks.paperAutoRuleUpdate).toHaveBeenCalledWith('arule_ep1', expect.objectContaining({
      name: '晚报主线低吸',
      match_kind: 'evening_plan',
      match_id: 'A,B,W',
      side: 'auto',
      size_mode: 'evening_cap',
      order_type: 'market',
      respect_recap_warnings: false,
    }), 'default')

    // 重新点「新建规则」：不残留编辑态状态，默认新建走 POST create
    await act(async () => ([...host.querySelectorAll('button')].find(b => b.textContent?.includes('新建规则'))!).click())
    await act(async () => ([...host.querySelectorAll('button')].find(b => b.textContent === '晚报计划')!).click())
    const nameInputCreate = host.querySelector('input[placeholder*="晚报"]') as HTMLInputElement
    expect(nameInputCreate.value).toBe('')
    await setInput(nameInputCreate, '晚报全池测试')
    const createRecapBox = host.querySelector('input[type="checkbox"]') as HTMLInputElement
    expect(createRecapBox.checked).toBe(false)
    await act(async () => createRecapBox.click())
    await act(async () => ([...host.querySelectorAll('button')].find(b => b.textContent === '创建规则')!).click())
    await settle()

    expect(mocks.paperAutoRuleCreate).toHaveBeenCalledWith(expect.objectContaining({
      name: '晚报全池测试',
      match_kind: 'evening_plan',
      match_id: 'all',
      side: 'auto',
      size_mode: 'evening_cap',
      order_type: 'market',
      respect_recap_warnings: true,
    }), 'default')
  })

  it('allows binding evening_plan in SetupCard when creating a paper account', async () => {
    const onDone = vi.fn()
    await act(async () => root.render(
      <AuthContext.Provider value={{ id: 'u1', role: 'guest' } as User}>
        <QueryClientProvider client={qc}>
          <SetupCard accId="acc_new" onDone={onDone} />
        </QueryClientProvider>
      </AuthContext.Provider>,
    ))
    await settle()

    await act(async () => ([...host.querySelectorAll('button')].find(b => b.textContent === '晚报计划')!).click())
    await act(async () => ([...host.querySelectorAll('button')].find(b => b.textContent === 'A 进攻')!).click())
    await act(async () => ([...host.querySelectorAll('button')].find(b => b.textContent === 'S 慢爬')!).click())
    const recapBox = host.querySelector('input[type="checkbox"]') as HTMLInputElement
    expect(recapBox.checked).toBe(false)
    await act(async () => recapBox.click())
    await act(async () => ([...host.querySelectorAll('button')].find(b => b.textContent?.includes('创建并绑定策略'))!).click())
    await settle()

    expect(mocks.paperCreateAccount).toHaveBeenCalled()
    expect(mocks.paperAutoRuleCreate).toHaveBeenCalledWith(expect.objectContaining({
      match_kind: 'evening_plan',
      match_id: 'A,S',
      side: 'auto',
      size_mode: 'evening_cap',
      order_type: 'market',
      respect_recap_warnings: true,
    }), 'acc_new')
    expect(onDone).toHaveBeenCalledWith('acc_new')
  })
})
