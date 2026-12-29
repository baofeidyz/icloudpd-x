import type { AccountInfo } from './accountStore'

export interface AuthAccount extends AccountInfo {
  next?: string
  login_error_code?: string
}

export function loginAccount(rows: AuthAccount[], id: number | null) {
  if (id !== null) return rows.find(row => row.account_id === id)
  const pending = rows.filter(row => row.auth_state === 'PENDING_MFA' || row.auth_state === 'CONNECTING')
  return pending.length === 1 ? pending[0] : undefined
}

export function loginMessage(state: string, hint: string) {
  if (state === 'AUTHENTICATED') return 'auth.success'
  if (state === 'CONNECTING') return 'auth.connecting'
  if (state === 'PENDING_MFA') {
    return ['auth.smsSent', 'auth.mfaFailed', 'auth.mfaSmsAvailable'].includes(hint) ? hint : 'auth.mfaPushed'
  }
  return ''
}
