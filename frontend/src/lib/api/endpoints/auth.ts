import { request } from '../client'
import type {
  AuthStatus,
  LoginEvent,
  ManagedUser,
  User,
} from '../types/settings'

export const authEndpoints = {
  // ===== Auth (访问认证) =====
  authStatus: () => request<AuthStatus>('/api/auth/status', { quiet: true }),
  authLogin: (username: string, password: string) => request<AuthStatus>('/api/auth/login', {
    method: 'POST', body: JSON.stringify({ username, password }), quiet: true,
  }),
  authLogout: () => request<{ ok: boolean }>('/api/auth/logout', { method: 'POST' }),
  authChangePassword: (oldPassword: string, newPassword: string) => request<AuthStatus>('/api/auth/change-password', {
    method: 'POST', body: JSON.stringify({ old_password: oldPassword, new_password: newPassword }), quiet: true,
  }),
  users: (search = '', offset = 0) => request<{ users: ManagedUser[]; total: number }>(`/api/users?search=${encodeURIComponent(search)}&offset=${offset}&limit=50`),
  createUser: (value: { username: string; password: string; is_shared?: boolean }) => request<{ user: User }>('/api/users', { method: 'POST', body: JSON.stringify(value) }),
  deleteUser: (id: string) => request<{ ok: boolean }>(`/api/users/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  updateUser: (id: string, value: { is_active?: boolean; is_shared?: boolean }) => request<{ user: User }>(`/api/users/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify(value) }),
  resetUserPassword: (id: string, password: string) => request<{ ok: boolean }>(`/api/users/${encodeURIComponent(id)}/reset-password`, { method: 'POST', body: JSON.stringify({ password }) }),
  revokeUserSession: (id: string) => request<{ ok: boolean }>(`/api/users/${encodeURIComponent(id)}/revoke-session`, { method: 'POST' }),
  loginEvents: (userId = '', offset = 0) => request<{ events: LoginEvent[]; total: number }>(`/api/users/login-events?user_id=${encodeURIComponent(userId)}&offset=${offset}&limit=50`),
}
