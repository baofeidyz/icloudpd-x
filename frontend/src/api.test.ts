import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { api, ApiError, bootstrapCsrfToken, setCsrfToken } from './api'

// api.ts 直接调 window.fetch（首参为路径字符串，headers 为普通对象）
const fetchMock = vi.fn()

function jsonResponse(status: number, body: unknown) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  } as Response
}

function clearCsrfCookie() {
  document.cookie = 'icloudx_csrf=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/'
}

beforeEach(() => {
  setCsrfToken(null)
  clearCsrfCookie()
  // 会话过期分支在 pathname 含 /login 时不整页跳转——停在 /login 避免真实导航副作用
  window.history.replaceState(null, '', '/login')
  vi.stubGlobal('fetch', fetchMock)
})
afterEach(() => {
  vi.unstubAllGlobals()
  window.history.replaceState(null, '', '/')
})

describe('api CSRF 重试', () => {
  it('清理接口 CSRF 失败也不会自动重放删除请求', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(403, { error: { code: 'CSRF' } }))
    await expect(api.postOnce('/api/v1/cleanup', {})).rejects.toMatchObject({ code: 'CSRF' })
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('403 CSRF → 重取 token → 原请求以新 token 重放成功', async () => {
    fetchMock
      .mockResolvedValueOnce(
        jsonResponse(403, { error: { code: 'CSRF', message: 'csrf mismatch' } }),
      )
      .mockResolvedValueOnce(jsonResponse(200, { csrf_token: 'fresh-token' }))
      .mockResolvedValueOnce(jsonResponse(200, { ok: true }))

    const result = await api.post<{ ok: boolean }>('/api/v1/demo', { a: 1 })

    expect(result).toEqual({ ok: true })
    expect(fetchMock).toHaveBeenCalledTimes(3)
    const firstPath = fetchMock.mock.calls[0][0] as string
    const retryInit = fetchMock.mock.calls[2][1] as RequestInit
    const [csrfPath, retryPath] = [fetchMock.mock.calls[1][0], fetchMock.mock.calls[2][0]]
    expect(firstPath).toBe('/api/v1/demo')
    expect(csrfPath).toBe('/api/v1/auth/csrf')
    expect(retryPath).toBe('/api/v1/demo')
    // 重放请求带上重取的 token（cookie 已清，走内存回退）
    expect((retryInit.headers as Record<string, string>)['X-CSRF-Token']).toBe('fresh-token')
  })

  it('重取 CSRF 401（会话已死）→ SESSION_EXPIRED，不再重试', async () => {
    fetchMock
      .mockResolvedValueOnce(
        jsonResponse(403, { error: { code: 'CSRF', message: 'csrf mismatch' } }),
      )
      .mockResolvedValueOnce(jsonResponse(401, { error: { code: 'UNAUTHORIZED' } }))

    const err = await api.post('/api/v1/demo').catch((e) => e)
    expect(err).toBeInstanceOf(ApiError)
    expect((err as ApiError).code).toBe('SESSION_EXPIRED')
    expect(fetchMock).toHaveBeenCalledTimes(2) // 原请求 + csrf 重取，无第二次重放
  })

  it('bootstrapCsrfToken 拉取 token；无 cookie 时写请求带上内存 token', async () => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse(200, { csrf_token: 'boot-token' }))
      .mockResolvedValueOnce(jsonResponse(200, { ok: true }))

    await bootstrapCsrfToken()
    await api.get('/api/v1/status')

    const init = fetchMock.mock.calls[1][1] as RequestInit
    expect(fetchMock.mock.calls[1][0]).toBe('/api/v1/status')
    expect((init.headers as Record<string, string>)['X-CSRF-Token']).toBe('boot-token')
  })
})
