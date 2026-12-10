// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { AuthContext } from '@/lib/auth'
import type { User } from '@/lib/api'
import { SettingsAccountPanel } from './Account'

vi.mock('@/lib/api', () => ({ api: { authChangePassword: vi.fn() } }))
vi.mock('@/components/AlertToast', () => ({ refreshAlertToastConfig: vi.fn() }))

const baseUser: User = {
  id: 'u1', username: 'friends', role: 'guest', is_initial_admin: false,
  is_active: true, is_shared: false, must_change_password: false,
  created_at: '', last_login_at: null, last_login_ip: null, login_count: 1,
}

let host: HTMLDivElement
let root: Root
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
})
afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
})

it('shows password change form for regular accounts and hides it for shared accounts', async () => {
  await act(async () => root.render(<AuthContext.Provider value={baseUser}><SettingsAccountPanel /></AuthContext.Provider>))
  expect(host.querySelector('form')).not.toBeNull()
  expect(host.textContent).toContain('更改密码')

  await act(async () => root.render(<AuthContext.Provider value={{ ...baseUser, is_shared: true }}><SettingsAccountPanel /></AuthContext.Provider>))
  expect(host.querySelector('form')).toBeNull()
  expect(host.textContent).toContain('共享账号')
})
