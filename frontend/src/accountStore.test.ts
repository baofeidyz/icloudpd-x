import { describe, expect, it, vi } from 'vitest'
import { accountLabel, sharedLibraryId, sharedLibraryLabel } from './accountStore'

// api.ts 在模块加载时不发请求；这里只测纯函数，fetch 不会被调用
vi.stubGlobal('fetch', vi.fn())

const t = (k: string, params?: Record<string, string | number>) =>
  params ? `${k}:${JSON.stringify(params)}` : k

describe('sharedLibraryId / sharedLibraryLabel', () => {
  it('识别 SharedSync-<标识> 并生成友好标签（短标识）', () => {
    expect(sharedLibraryId('SharedSync-20250612-ABCDEF12')).toBe('20250612-ABCDEF12')
    expect(sharedLibraryId('d***@example.com')).toBeNull()
    expect(sharedLibraryId(null)).toBeNull()
    expect(sharedLibraryLabel('SharedSync-20250612-ABCDEF12', t)).toBe(
      'auth.sharedLibraryLabel:{"id":"20250612…"}',
    )
    expect(sharedLibraryLabel('SharedSync-AB', t)).toBe('auth.sharedLibraryLabel:{"id":"AB"}')
    expect(sharedLibraryLabel('d***@example.com', t)).toBe('d***@example.com')
  })
})

describe('accountLabel', () => {
  it('普通账号原样；无名称用「账号 #id」兜底；共享图库用友好标签', () => {
    expect(accountLabel({ account_id: 2, display_name: 'me@icloud.com' }, t)).toBe('me@icloud.com')
    expect(accountLabel({ account_id: 2, display_name: null }, t)).toBe('auth.accountNo:{"id":2}')
    expect(accountLabel({ account_id: 3, display_name: 'SharedSync-20250612-ABCDEF12' }, t)).toBe(
      'auth.sharedLibraryLabel:{"id":"20250612…"}',
    )
  })
})
