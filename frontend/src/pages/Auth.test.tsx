// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { Auth } from './Auth'
import { AUTH_CHANGED_KEY, activateSession, isSessionLocked } from '@/lib/sessionRuntime'
import type { AuthStatus, User } from '@/lib/api'

const mocks = vi.hoisted(() => ({
  authLogout: vi.fn(),
  authLogin: vi.fn(),
  authChangePassword: vi.fn(),
}))

vi.mock('@/lib/api', () => ({
  api: {
    authLogout: mocks.authLogout,
    authLogin: mocks.authLogin,
    authChangePassword: mocks.authChangePassword,
  },
}))

const tempUser: User = {
  id: 'user-temp',
  username: 'alice',
  role: 'guest',
  is_initial_admin: false,
  pro_expires_on: null,
  is_active: true,
  must_change_password: true,
  created_at: '',
  last_login_at: null,
  last_login_ip: null,
  login_count: 1,
}

const forceChangeStatus: AuthStatus = {
  configured: true,
  authenticated: true,
  user: tempUser,
  expires_at: new Date(Date.now() + 86_400_000).toISOString(),
}

let host: HTMLDivElement
let root: Root
const origLocation = window.location

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  localStorage.clear()
  activateSession(tempUser.id)
  vi.clearAllMocks()
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
})

afterEach(async () => {
  Object.defineProperty(window, 'location', { value: origLocation, configurable: true })
  await act(async () => root.unmount())
  host.remove()
})

it('强制改密页退出按钮在后端离线抛错时仍执行广播、lockSession 与 reload', async () => {
  const reloadSpy = vi.fn()
  Object.defineProperty(window, 'location', {
    value: { ...origLocation, reload: reloadSpy },
    configurable: true,
  })
  mocks.authLogout.mockRejectedValueOnce(new TypeError('Failed to fetch'))

  await act(async () => root.render(
    <Auth status={forceChangeStatus} error="" retry={() => {}} onAuthenticated={() => {}} />,
  ))

  const logoutBtn = [...document.querySelectorAll('button')].find(b => b.textContent?.trim() === '退出当前账号')
  expect(logoutBtn).toBeDefined()
  expect(isSessionLocked()).toBe(false)

  await act(async () => {
    logoutBtn!.click()
    await new Promise(resolve => setTimeout(resolve, 10))
  })

  expect(mocks.authLogout).toHaveBeenCalledTimes(1)
  expect(localStorage.getItem(AUTH_CHANGED_KEY)).toBeTruthy()
  expect(isSessionLocked()).toBe(true)
  expect(reloadSpy).toHaveBeenCalledTimes(1)
})
