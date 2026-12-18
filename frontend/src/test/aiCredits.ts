import type { AiCredits, User } from '@/lib/api'

export const guestUser: User = {
  id: 'guest-test', username: 'guest', role: 'guest', is_initial_admin: false,
  is_active: true, is_shared: false, must_change_password: false,
  created_at: '', last_login_at: null, last_login_ip: null, login_count: 1,
}

export function creditsFixture(overrides: Partial<AiCredits> = {}): AiCredits {
  return {
    period: '2026-10',
    role: 'guest',
    unlimited: true,
    using_personal_key: true,
    requires_personal_key: true,
    key_configured: true,
    features: {
      assistant: { available: true, reason: null },
      stock_analysis: { available: true, reason: null },
      financial_analysis: { available: true, reason: null },
      market_recap: { available: true, reason: null },
      concept_rotation: { available: true, reason: null },
      industry_rotation: { available: true, reason: null },
    },
    ...overrides,
  }
}
