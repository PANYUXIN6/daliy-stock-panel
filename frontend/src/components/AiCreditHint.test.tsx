// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { AuthContext } from '@/lib/auth'
import { activateSession } from '@/lib/sessionRuntime'
import { useAiFeature } from '@/lib/useAiCredits'
import { creditsFixture, guestUser } from '@/test/aiCredits'
import { AiCreditHint } from './AiCreditHint'
import { StockFinancialDetail } from './financials/StockFinancialDetail'

const reports = vi.hoisted(() => ({ find: vi.fn(), open: vi.fn(), start: vi.fn() }))
vi.mock('@/lib/aiReportStore', () => ({ findLatestHistoryReport: reports.find, openHistoryReport: reports.open, startAnalysis: reports.start }))
vi.mock('@/lib/useFinancials', () => {
  const query = () => ({ data: { data: [] }, isLoading: false })
  return { useFinancialMetrics: query, useFinancialIncome: query, useFinancialBalanceSheet: query,
    useFinancialCashFlow: query, useFinancialShares: query,
    useFinancialCollectionOptions: () => ({ data: { tables: [] } }),
    useFinancialFetch: () => ({ isPending: false, mutate: vi.fn() }),
  }
})

beforeEach(() => { Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true }); activateSession(guestUser.id); vi.clearAllMocks() })
afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers() })
async function settle() { for (let index = 0; index < 5; index++) await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) }) }

function Probe() {
  const quota = useAiFeature('assistant')
  return <><button disabled={!quota.available}>发送</button><AiCreditHint feature="assistant" /></>
}

it('配置就绪时多个入口共享一次查询且不展示多余提示；未配置密钥时提示去配置', async () => {
  const ready = creditsFixture()
  const fetch = vi.fn(async () => Response.json(ready))
  vi.stubGlobal('fetch', fetch)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(<AuthContext.Provider value={guestUser}><QueryClientProvider client={client}><Probe /><AiCreditHint feature="assistant" /></QueryClientProvider></AuthContext.Provider>))
    await settle()
    expect(fetch).toHaveBeenCalledOnce()
    expect(host.querySelector('button')?.disabled).toBe(false)
    expect(host.querySelector('[role="status"]')).toBeNull()
  } finally { await act(async () => root.unmount()); client.clear() }
})

it('未配置个人密钥时仍可查看历史财务报告，禁止重新生成并展示去配置入口', async () => {
  const credits = creditsFixture({ key_configured: false })
  credits.features.financial_analysis.available = false
  credits.features.financial_analysis.reason = '请先在设置中配置个人 DeepSeek API Key'
  vi.stubGlobal('fetch', vi.fn(async () => Response.json(credits)))
  reports.find.mockResolvedValue({ id: 'saved-report', created_at: '2026-10-19T18:00:00+08:00', focus: '' })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const host = document.createElement('div'); const root = createRoot(host)
  try {
    await act(async () => root.render(<AuthContext.Provider value={guestUser}><QueryClientProvider client={client}><StockFinancialDetail symbol="600000.SH" name="浦发银行" /></QueryClientProvider></AuthContext.Provider>))
    await settle()
    expect(host.textContent).toContain('请先在设置中配置个人 DeepSeek API Key')
    expect(host.textContent).toContain('去配置')
    await act(async () => [...host.querySelectorAll('button')].find(button => button.textContent?.startsWith('AI 财务分析'))!.click())
    await settle()
    const redo = [...host.querySelectorAll('button')].find(button => button.textContent?.includes('重新分析'))!
    expect(redo.disabled).toBe(true)
    await act(async () => [...host.querySelectorAll('button')].find(button => button.textContent === '查看历史报告')!.click())
    expect(reports.open).toHaveBeenCalledWith('saved-report')
    expect(reports.start).not.toHaveBeenCalled()
  } finally { await act(async () => root.unmount()); client.clear() }
})
