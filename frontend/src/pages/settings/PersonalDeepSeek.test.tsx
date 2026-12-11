// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { AuthContext } from '@/lib/auth'
import { activateSession } from '@/lib/sessionRuntime'
import { AiCreditHint } from '@/components/AiCreditHint'
import { creditsFixture, guestUser } from '@/test/aiCredits'
import { SettingsAIPanel } from './AI'

const adminUser = { ...guestUser, id: 'admin-1', username: 'admin', role: 'admin' as const }

const mocks = vi.hoisted(() => ({
  settings: {
    data: {
      has_tickflow_key: false,
      has_ai_key: false,
      ai_configured: false,
      ai_provider: 'openai_compat',
      ai_base_url: 'https://api.deepseek.com',
      ai_model: 'deepseek-chat',
      ai_key_scope: 'personal' as 'personal' | 'builtin',
      deepseek_models: ['deepseek-chat', 'deepseek-reasoner', 'deepseek-v4-flash', 'deepseek-v4-pro'],
      tickflow_api_key_masked: '',
      ai_api_key_masked: '',
    },
    isLoading: false,
    isError: false,
  },
  saveAdmin: vi.fn(),
  savePersonal: vi.fn(),
  clearPersonal: vi.fn(),
  test: vi.fn(),
}))

vi.mock('@/lib/useSharedQueries', () => ({ useSettings: () => mocks.settings }))
vi.mock('@/lib/api', () => ({
  api: {
    saveAiSettings: mocks.saveAdmin,
    savePersonalAiSettings: mocks.savePersonal,
    clearPersonalAiKey: mocks.clearPersonal,
    strategyAiTest: mocks.test,
    aiCredits: vi.fn(),
  },
}))

beforeEach(() => {
  vi.clearAllMocks()
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  activateSession(guestUser.id)
  mocks.settings.data = {
    has_tickflow_key: false,
    has_ai_key: false,
    ai_configured: false,
    ai_provider: 'openai_compat',
    ai_base_url: 'https://api.deepseek.com',
    ai_model: 'deepseek-chat',
    ai_key_scope: 'personal',
    deepseek_models: ['deepseek-chat', 'deepseek-reasoner', 'deepseek-v4-flash', 'deepseek-v4-pro'],
    tickflow_api_key_masked: '',
    ai_api_key_masked: '',
  }
  mocks.savePersonal.mockResolvedValue({
    ok: true, ai_provider: 'openai_compat', ai_base_url: 'https://api.deepseek.com',
    ai_model: 'deepseek-reasoner', has_ai_key: true, ai_configured: true, ai_key_scope: 'personal',
  })
  mocks.clearPersonal.mockResolvedValue({
    ok: true, ai_provider: 'openai_compat', ai_base_url: 'https://api.deepseek.com',
    ai_model: 'deepseek-reasoner', has_ai_key: false, ai_configured: false, ai_key_scope: 'personal',
  })
  mocks.saveAdmin.mockResolvedValue({ ok: true, ai_configured: true })
  mocks.test.mockResolvedValue({ ok: true, model: 'deepseek-reasoner' })
})

afterEach(() => { vi.unstubAllGlobals() })

function setInputValue(el: HTMLInputElement | HTMLSelectElement, value: string) {
  const proto = el instanceof HTMLSelectElement ? HTMLSelectElement.prototype : HTMLInputElement.prototype
  const setter = Object.getOwnPropertyDescriptor(proto, 'value')!.set!
  setter.call(el, value)
  el.dispatchEvent(new Event('input', { bubbles: true }))
  el.dispatchEvent(new Event('change', { bubbles: true }))
}

it('非 admin 账号可选择 DeepSeek 模型并配置/清除个人 API Key', async () => {
  const host = document.createElement('div')
  const root = createRoot(host)
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={guestUser}>
        <QueryClientProvider client={qc}>
          <SettingsAIPanel />
        </QueryClientProvider>
      </AuthContext.Provider>,
    ))

    const select = host.querySelector('select[aria-label="DeepSeek 模型"]') as HTMLSelectElement
    const keyInput = host.querySelector('input[aria-label="DeepSeek API Key"]') as HTMLInputElement
    const saveBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('保存配置')) as HTMLButtonElement

    expect([...select.options].map(o => o.value)).toEqual([
      'deepseek-chat', 'deepseek-reasoner', 'deepseek-v4-flash', 'deepseek-v4-pro',
    ])
    expect(saveBtn.disabled).toBe(true)

    await act(async () => {
      setInputValue(select, 'deepseek-reasoner')
      setInputValue(keyInput, 'sk-guest-test-key')
    })
    expect(saveBtn.disabled).toBe(false)

    await act(async () => saveBtn.click())
    expect(mocks.savePersonal).toHaveBeenCalledWith({
      model: 'deepseek-reasoner',
      api_key: 'sk-guest-test-key',
    })
    expect(keyInput.value).toBe('')

    // 已配置状态下支持测试和清除 Key
    mocks.settings.data.has_ai_key = true
    mocks.settings.data.ai_configured = true
    mocks.settings.data.ai_model = 'deepseek-reasoner'
    await act(async () => root.render(
      <AuthContext.Provider value={guestUser}>
        <QueryClientProvider client={qc}>
          <SettingsAIPanel />
        </QueryClientProvider>
      </AuthContext.Provider>,
    ))

    const testBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('测试')) as HTMLButtonElement
    await act(async () => testBtn.click())
    expect(mocks.test).toHaveBeenCalledOnce()
    expect(host.textContent).toContain('连通成功')

    const clearBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('清除 Key')) as HTMLButtonElement
    await act(async () => clearBtn.click())
    expect(mocks.clearPersonal).toHaveBeenCalledOnce()
  } finally {
    await act(async () => root.unmount())
    qc.clear()
  }
})

it('admin 账号保留后端内置密钥提示，并在 DeepSeek 预设中支持下拉选模型', async () => {
  mocks.settings.data.has_ai_key = true
  mocks.settings.data.ai_configured = true
  mocks.settings.data.ai_key_scope = 'builtin'

  const host = document.createElement('div')
  const root = createRoot(host)
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  try {
    await act(async () => root.render(
      <AuthContext.Provider value={adminUser}>
        <QueryClientProvider client={qc}>
          <SettingsAIPanel />
        </QueryClientProvider>
      </AuthContext.Provider>,
    ))

    expect(host.textContent).toContain('后端已配置')
    expect(host.querySelector('input[type="password"]')).toBeNull()

    const dropdownBtn = host.querySelector('button[aria-label="选择模型"]') as HTMLButtonElement
    expect(dropdownBtn).not.toBeNull()
    await act(async () => dropdownBtn.click())

    const option = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('deepseek-v4-pro')) as HTMLButtonElement
    expect(option).not.toBeNull()
    await act(async () => option.click())

    const saveBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('保存配置')) as HTMLButtonElement
    await act(async () => saveBtn.click())
    expect(mocks.saveAdmin).toHaveBeenCalledWith(expect.objectContaining({ model: 'deepseek-v4-pro' }))
    expect(mocks.saveAdmin.mock.calls[0][0]).not.toHaveProperty('api_key')
  } finally {
    await act(async () => root.unmount())
    qc.clear()
  }
})

it('AiCreditHint 在个人 Key 未配置时提示并带去配置链接，配置后隐藏点数文案', async () => {
  const { api } = await import('@/lib/api')
  const aiCreditsMock = api.aiCredits as ReturnType<typeof vi.fn>
  const missing = {
    ...creditsFixture(),
    unlimited: true,
    using_personal_key: true,
    requires_personal_key: true,
    key_configured: false,
    features: {
      ...creditsFixture().features,
      market_recap: { points: 0, available: false, reason: 'DeepSeek API Key 未配置，请先在「设置 → AI 设置」配置' },
    },
  }
  aiCreditsMock.mockResolvedValueOnce(missing)

  const host = document.createElement('div')
  const root = createRoot(host)
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  try {
    await act(async () => root.render(
      <MemoryRouter>
        <AuthContext.Provider value={guestUser}>
          <QueryClientProvider client={qc}>
            <AiCreditHint feature="market_recap" />
          </QueryClientProvider>
        </AuthContext.Provider>
      </MemoryRouter>,
    ))
    await act(async () => { await new Promise(r => setTimeout(r, 0)) })

    expect(host.textContent).toContain('DeepSeek API Key 未配置')
    const link = host.querySelector('a[href="/settings?tab=ai"]')
    expect(link?.textContent).toContain('去配置')

    // 配置完成后不展示多余点数提示
    const ready = {
      ...missing,
      key_configured: true,
      features: {
        ...missing.features,
        market_recap: { points: 0, available: true, reason: null },
      },
    }
    await act(async () => {
      qc.setQueryData(['ai-credits', guestUser.id], ready)
      await new Promise(r => setTimeout(r, 0))
    })
    expect(host.textContent).toBe('')
  } finally {
    await act(async () => root.unmount())
    qc.clear()
  }
})
