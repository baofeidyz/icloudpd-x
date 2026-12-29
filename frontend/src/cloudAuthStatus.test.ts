import { expect, it } from 'vitest'
import { loginAccount, loginMessage } from './cloudAuthStatus'

const rows = [
  { account_id: 1, display_name: null, auth_state: 'AUTHENTICATED' },
  { account_id: 2, display_name: null, auth_state: 'PENDING_MFA', next: 'mfa_sms_available' },
]

it('keeps the challenge on the pending account even when the primary is authenticated', () => {
  expect(loginAccount(rows, 2)).toBe(rows[1])
  expect(loginAccount(rows, null)).toBe(rows[1])
  expect(loginAccount(rows, 3)).toBeUndefined()
  expect(loginMessage('PENDING_MFA', 'auth.success')).toBe('auth.mfaPushed')
  expect(loginMessage('PENDING_MFA', 'auth.smsSent')).toBe('auth.smsSent')
})

it('replaces MFA hints only with the current account state', () => {
  expect(loginMessage('AUTHENTICATED', 'auth.mfaFailed')).toBe('auth.success')
  expect(loginMessage('ERROR', 'auth.success')).toBe('')
  expect(loginMessage('CONNECTING', 'auth.success')).toBe('auth.connecting')
})
