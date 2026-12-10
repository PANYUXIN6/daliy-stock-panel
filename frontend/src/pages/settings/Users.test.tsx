// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { SettingsUsersPanel } from './Users'
import type { AiUserUsage } from '@/lib/api'

const mocks = vi.hoisted(() => ({ list: vi.fn(), events: vi.fn(), create: vi.fn(), update: vi.fn(), reset: vi.fn(), revoke: vi.fn(), delete: vi.fn(), toast: vi.fn() }))
vi.mock('@/lib/api', () => ({ api: { users: mocks.list, loginEvents: mocks.events, createUser: mocks.create, updateUser: mocks.update, resetUserPassword: mocks.reset, revokeUserSession: mocks.revoke, deleteUser: mocks.delete } }))
vi.mock('@/components/Toast', () => ({ toast: mocks.toast }))
const alice = { id: 'a', username: 'alice', role: 'guest', is_active: true, is_shared: false, must_change_password: false, login_count: 9, last_login_at: null, last_login_ip: null }
function usage(values: Partial<AiUserUsage> = {}): AiUserUsage {
  return { period: '2026-10', monthly_points: 60, used_points: 0, reserved_points: 0,
    remaining_points: 60, unlimited: false, prompt_tokens: 0, completion_tokens: 0,
    total_tokens: 0, estimated_cost_cny: '0', unreported_calls: 0, unpriced_calls: 0,
    total_calls: 0, ...values }
}
let host: HTMLDivElement; let root: Root; let qc: QueryClient
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.clearAllMocks()
  mocks.list.mockResolvedValue({ users: [alice], total: 1 }); mocks.events.mockResolvedValue({ events: [], total: 0 })
  mocks.create.mockResolvedValue({ user: alice }); mocks.update.mockResolvedValue({ user: alice }); mocks.reset.mockResolvedValue({ ok: true }); mocks.revoke.mockResolvedValue({ ok: true }); mocks.delete.mockResolvedValue({ ok: true })
  qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  host = document.createElement('div'); document.body.append(host); root = createRoot(host)
})
afterEach(async () => { await act(async () => root.unmount()); qc.clear(); host.remove(); vi.useRealTimers() })
async function settle() { for (let i = 0; i < 3; i++) await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) }) }
async function render() { await act(async () => root.render(<QueryClientProvider client={qc}><SettingsUsersPanel /></QueryClientProvider>)); await settle() }
async function click(text: string) { const button = [...host.querySelectorAll('button')].find(b => b.textContent === text)!; await act(async () => button.click()); await settle() }
async function fill(label: string, value: string) { const e = host.querySelector<HTMLInputElement>(`input[aria-label="${label}"]`)!; await act(async () => { Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(e, value); e.dispatchEvent(new Event('input', { bubbles: true })) }) }
async function submit() { await act(async () => host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))); await settle() }
async function toggleShared() { await act(async () => host.querySelector<HTMLInputElement>('input[aria-label="共享账号"]')!.click()); await settle() }
it('creates a guest with a temporary password and clears modal data after success', async () => {
  await render(); await click('创建用户')
  expect(host.querySelector('select[aria-label="角色"]')).toBeNull()
  await fill('用户名', 'new-guest'); await fill('临时密码', 'temp-password')
  await submit()
  expect(mocks.create).toHaveBeenCalledWith({ username: 'new-guest', password: 'temp-password', is_shared: false })
  expect(host.querySelector('[role="dialog"]')).toBeNull()
  await click('创建用户')
  expect(host.querySelector<HTMLInputElement>('input[aria-label="临时密码"]')!.value).toBe('')
})
it('creates a shared guest account and resets form state on reopen', async () => {
  await render(); await click('创建用户'); await toggleShared()
  await fill('用户名', 'friends'); await fill('登录密码', 'shared-secret')
  await submit()
  expect(mocks.create).toHaveBeenCalledWith({ username: 'friends', password: 'shared-secret', is_shared: true })
  await click('创建用户')
  expect(host.querySelector<HTMLInputElement>('input[aria-label="共享账号"]')!.checked).toBe(false)
})
it('toggles shared flag on an existing user and warns when disabling sharing', async () => {
  mocks.list.mockResolvedValue({ users: [{ ...alice, is_shared: true }], total: 1 })
  await render()
  expect(host.textContent).toContain('共享')
  await click('编辑')
  expect(host.querySelector<HTMLInputElement>('input[aria-label="共享账号"]')!.checked).toBe(true)
  await toggleShared()
  expect(host.textContent).toContain('关闭共享后将立即撤销该账号的全部在线会话')
  await submit()
  expect(mocks.update).toHaveBeenCalledWith('a', { is_shared: false })
  await click('强制下线')
  expect(host.querySelector('[role="dialog"]')?.textContent).toContain('全部在线会话将立即失效')
})
it('deletes only after a clear irreversible-data warning and refreshes the user and login lists', async () => {
  await render(); await click('登录记录'); await click('彻底删除')
  const dialog = host.querySelector('[role="dialog"]')!
  expect(dialog.textContent).toContain('alice')
  expect(dialog.textContent).toContain('全部个人数据将一并删除，无法恢复')
  expect(mocks.delete).not.toHaveBeenCalled()
  mocks.list.mockResolvedValue({ users: [], total: 0 })
  await click('确认彻底删除')
  expect(host.querySelector('[role="dialog"]')).toBeNull()
  expect(host.textContent).toContain('没有匹配的用户')
  expect(mocks.events).toHaveBeenLastCalledWith('', 0)
})
it('shows interrupted deletion as retryable without offering account restoration', async () => {
  mocks.list.mockResolvedValue({ users: [{ ...alice, is_active: false, deletion_pending: true }], total: 1 })
  await render()
  expect(host.textContent).toContain('删除未完成')
  const actions = [...host.querySelectorAll('tbody tr')][0].querySelectorAll('button')
  expect([...actions].map(button => button.textContent)).toEqual(['重试彻底删除', '登录记录'])
  await click('重试彻底删除'); await click('确认彻底删除')
  expect(mocks.delete).toHaveBeenCalledWith('a')
})
it.each([
  ['禁用', '确认禁用', 'update'],
  ['强制下线', '确认下线', 'revoke'],
  ['彻底删除', '确认彻底删除', 'delete'],
] as const)('requires confirmation for %s and allows cancellation and retry', async (action, confirm, method) => {
  await render(); await click(action)
  expect(host.querySelector('[role="dialog"]')?.textContent).toContain('alice')
  expect(mocks[method]).not.toHaveBeenCalled()
  await click('取消')
  expect(host.querySelector('[role="dialog"]')).toBeNull()
  expect(mocks[method]).not.toHaveBeenCalled()
  expect(mocks.toast).not.toHaveBeenCalled()
  await click(action)
  mocks[method].mockRejectedValueOnce(new Error('操作失败，请重试'))
  await click(confirm)
  expect(host.querySelector('[role="dialog"]')?.textContent).toContain('操作失败，请重试')
  expect(mocks.toast).not.toHaveBeenCalled()
  await click(confirm)
  expect(host.querySelector('[role="dialog"]')).toBeNull()
  if (method === 'update') expect(mocks.update).toHaveBeenCalledWith('a', { is_active: false })
  else if (method === 'delete') {
    expect(mocks.delete).toHaveBeenCalledWith('a')
    expect(mocks.toast).toHaveBeenCalledExactlyOnceWith('已彻底删除用户「alice」及其个人数据', 'success')
  } else {
    expect(mocks.revoke).toHaveBeenCalledWith('a')
    expect(mocks.toast).toHaveBeenCalledExactlyOnceWith('已将用户「alice」强制下线', 'success')
  }
})
it('keeps the confirmation open and prevents duplicate requests while pending', async () => {
  let resolve!: (value: unknown) => void
  mocks.revoke.mockImplementationOnce(() => new Promise(done => { resolve = done }))
  await render(); await click('强制下线'); await click('确认下线')
  const buttons = [...host.querySelectorAll<HTMLButtonElement>('[role="dialog"] button')]
  expect(buttons.every(button => button.disabled)).toBe(true)
  await act(async () => document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })))
  expect(host.querySelector('[role="dialog"]')).not.toBeNull()
  expect(mocks.revoke).toHaveBeenCalledTimes(1)
  expect(mocks.toast).not.toHaveBeenCalled()
  await act(async () => resolve({ ok: true })); await settle()
  expect(host.querySelector('[role="dialog"]')).toBeNull()
  expect(mocks.toast).toHaveBeenCalledExactlyOnceWith('已将用户「alice」强制下线', 'success')
})
it('supports password reset while showing service errors', async () => {
  await render()
  await click('重置密码'); await fill('临时密码', 'new-temp-password')
  mocks.reset.mockRejectedValueOnce(new Error('不能重置此账号'))
  await submit(); expect(host.textContent).toContain('不能重置此账号')
  expect(mocks.reset).toHaveBeenCalledWith('a', 'new-temp-password')
})
it('only allows viewing login history for the admin account', async () => {
  const admin = { ...alice, id: 'admin-id', username: 'custom-admin', role: 'admin' }
  mocks.list.mockResolvedValue({ users: [admin, alice], total: 2 })
  await render()
  const rows = [...host.querySelectorAll('tbody tr')]
  const adminRow = rows.find(row => row.textContent?.includes('custom-admin'))!
  const guestRow = rows.find(row => row.textContent?.includes('alice'))!
  expect([...adminRow.querySelectorAll('button')].map(button => button.textContent)).toEqual(['登录记录'])
  expect(adminRow.textContent).toContain('管理员账号受保护')
  expect([...guestRow.querySelectorAll('button')].map(button => button.textContent)).toEqual(['编辑', '禁用', '重置密码', '强制下线', '彻底删除', '登录记录'])
  await act(async () => adminRow.querySelector<HTMLButtonElement>('button')!.click())
  await settle()
  expect(mocks.events).toHaveBeenLastCalledWith('admin-id', 0)
})

it('shows monthly points, reported input/output tokens and estimated cost without treating reservations as usage', async () => {
  mocks.list.mockResolvedValue({ users: [{ ...alice, ai_usage: usage({
    used_points: 8, reserved_points: 3, remaining_points: 49,
    prompt_tokens: 12_500, completion_tokens: 3_500, total_tokens: 16_000,
    estimated_cost_cny: '0.053', unreported_calls: 1, unpriced_calls: 1, total_calls: 3,
  }) }], total: 1 })
  await render()
  const cell = [...host.querySelectorAll('td')].find(node => node.textContent?.includes('2026-10'))!
  expect(cell.textContent).toContain('已用 8 / 60 点')
  expect(cell.textContent).toContain('预留 3 点')
  expect(cell.textContent).toContain('已上报 tokens：16,000')
  expect(cell.textContent).toContain('输入 12,500 · 输出 3,500')
  expect(cell.textContent).toContain('估算金额：¥0.053')
  expect(cell.textContent).toContain('1 次调用未上报用量，未计入 tokens 和金额')
  expect(cell.textContent).toContain('1 次调用缺少可核算报价，未计入金额')
})

it('distinguishes zero usage from missing reports and unpriced calls while displaying admin usage without charging points', async () => {
  mocks.list.mockResolvedValue({ users: [
    { ...alice, ai_usage: usage() },
    { ...alice, id: 'missing', username: 'missing', ai_usage: usage({ total_calls: 2, unreported_calls: 2 }) },
    { ...alice, id: 'unpriced', username: 'unpriced', ai_usage: usage({ total_calls: 1, unpriced_calls: 1, prompt_tokens: 800, completion_tokens: 200, total_tokens: 1000 }) },
    { ...alice, id: 'mixed', username: 'mixed', ai_usage: usage({ total_calls: 2, unreported_calls: 1, unpriced_calls: 1, prompt_tokens: 800, completion_tokens: 200, total_tokens: 1000 }) },
    { ...alice, id: 'admin', username: 'admin', role: 'admin', ai_usage: usage({ unlimited: true, monthly_points: null, remaining_points: null, total_calls: 1, prompt_tokens: 500, completion_tokens: 100, total_tokens: 600, estimated_cost_cny: '0.0012' }) },
  ], total: 5 })
  await render()
  const rows = [...host.querySelectorAll('tbody tr')]
  const row = (name: string) => rows.find(node => node.querySelector('strong')?.textContent === name)!
  expect(row('alice').textContent).toContain('已上报 tokens：0')
  expect(row('alice').textContent).toContain('估算金额：¥0.00')
  expect(row('alice').textContent).toContain('本月暂无 AI 调用')
  expect(row('missing').textContent).toContain('已上报 tokens：—')
  expect(row('missing').textContent).toContain('输入 — · 输出 —')
  expect(row('missing').textContent).toContain('估算金额：暂不可估算')
  expect(row('unpriced').textContent).toContain('已上报 tokens：1,000')
  expect(row('unpriced').textContent).toContain('估算金额：暂不可估算')
  expect(row('mixed').textContent).toContain('已上报 tokens：1,000')
  expect(row('mixed').textContent).toContain('估算金额：暂不可估算')
  expect(row('mixed').textContent).not.toContain('估算金额：¥0.00')
  expect(row('mixed').textContent).toContain('1 次调用未上报用量')
  expect(row('mixed').textContent).toContain('1 次调用缺少可核算报价')
  expect(row('admin').textContent).toContain('已用 0 点 · 不限额')
  expect(row('admin').textContent).toContain('已上报 tokens：600')
  expect(row('admin').textContent).toContain('估算金额：¥0.0012')
  expect([...row('admin').querySelectorAll('button')].map(button => button.textContent)).toEqual(['登录记录'])
})

it('shows loading and service errors instead of inventing user usage', async () => {
  let reject!: (error: Error) => void
  mocks.list.mockImplementationOnce(() => new Promise((_resolve, fail) => { reject = fail }))
  await render()
  expect(host.textContent).toContain('加载中…')
  expect(host.textContent).not.toContain('本月暂无 AI 调用')
  await act(async () => reject(new Error('用户用量读取失败'))); await settle()
  expect(host.querySelector('[role="alert"]')?.textContent).toBe('用户用量读取失败')
  expect(host.textContent).not.toContain('已上报 tokens：0')
  await click('刷新用量')
  expect(host.querySelector('[role="alert"]')).toBeNull()
  expect(host.textContent).toContain('alice')
})
