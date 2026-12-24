// API 客户端：统一错误处理 + CSRF double-submit
// 服务端登录时下发非 HttpOnly 的 icloudx_csrf cookie；每次写请求实时从 cookie 读取
// 作为 X-CSRF-Token——刷新/多标签页/会话轮换等任何内存丢失场景天然自愈。
// 内存变量仅作 cookie 缺失时的回退（登录响应仍会同步设置）。

let csrfToken: string | null = null

export function setCsrfToken(token: string | null): void {
  csrfToken = token
}

function csrfFromCookie(): string | null {
  const m = document.cookie.match(/(?:^|;\s*)icloudx_csrf=([^;]+)/)
  return m ? decodeURIComponent(m[1]) : null
}

function currentCsrf(): string | null {
  return csrfFromCookie() ?? csrfToken
}

// 用原生 fetch 重取 CSRF（避免 api.get 的 401 重定向副作用）。
// 返回 false 表示会话已死（401），调用方应引导重新登录。
// 路由守卫（main.ts）、App 引导与 403 重试共用同一入口：并发调用共享同一个在途请求，
// 同一次页面加载内 /api/v1/auth/csrf 只发一次。
let csrfPriming: Promise<boolean> | null = null
let csrfPrimed = false // 本次页面生命周期内已成功拿到过 token

export function refreshCsrf(): Promise<boolean> {
  if (csrfPriming) return csrfPriming
  csrfPriming = (async () => {
    try {
      const resp = await fetch('/api/v1/auth/csrf', { credentials: 'same-origin' })
      if (resp.ok) {
        const data = await resp.json()
        csrfToken = typeof data.csrf_token === 'string' ? data.csrf_token : null
        if (csrfToken !== null) csrfPrimed = true
        return csrfToken !== null
      }
    } catch {
      /* 网络错误忽略 */
    }
    return false
  })().finally(() => {
    csrfPriming = null
  })
  return csrfPriming
}

export async function bootstrapCsrfToken(): Promise<void> {
  // 路由守卫刚为本次页面加载探过会话（同一接口）且已持有 token：不再重复请求
  if (csrfPrimed && currentCsrf() !== null) return
  await refreshCsrf()
}

export class ApiError extends Error {
  code: string
  status: number

  constructor(status: number, code: string, message: string) {
    super(message)
    this.status = status
    this.code = code
  }
}

async function request<T>(
  method: string,
  path: string,
  body?: unknown,
  allowRetry = true,
): Promise<T> {
  const headers: Record<string, string> = {}
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  const csrf = currentCsrf()
  if (csrf) headers['X-CSRF-Token'] = csrf

  const resp = await fetch(path, {
    method,
    headers,
    credentials: 'same-origin',
    body: body !== undefined ? JSON.stringify(body) : undefined,
  })

  if (resp.status === 204) return undefined as T

  const data = await resp.json().catch(() => null)
  if (!resp.ok) {
    const err = data?.error
    if (allowRetry && resp.status === 403 && err?.code === 'CSRF') {
      // cookie 缺失/过期：重取；重取都 401 说明会话已死，直接回登录页
      const alive = await refreshCsrf()
      if (!alive) {
        if (!location.pathname.startsWith('/login')) location.href = '/login'
        throw new ApiError(resp.status, 'SESSION_EXPIRED', 'session expired; please log in again')
      }
      return request<T>(method, path, body, false)
    }
    // 仅管理员会话失效才跳登录页：adapter 产生的 401（AUTH_REQUIRED/AUTH_EXPIRED，
    // 如 2FA 验证码被拒）属于业务错误，整页跳转会丢失 iCloud 登录流程状态
    if (
      resp.status === 401 &&
      err?.code === 'UNAUTHORIZED' &&
      !location.pathname.startsWith('/login')
    ) {
      location.href = '/login'
    }
    throw new ApiError(resp.status, err?.code ?? 'UNKNOWN', err?.message ?? resp.statusText)
  }
  return data as T
}

export const api = {
  get: <T>(path: string) => request<T>('GET', path),
  post: <T>(path: string, body?: unknown) => request<T>('POST', path, body),
  // 云端移除必须由用户明确发起，连 CSRF 失败也不自动重放。
  postOnce: <T>(path: string, body: unknown) => request<T>('POST', path, body, false),
  put: <T>(path: string, body?: unknown) => request<T>('PUT', path, body),
  patch: <T>(path: string, body?: unknown) => request<T>('PATCH', path, body),
  delete: <T>(path: string) => request<T>('DELETE', path),
}

// ---------- Telegram 渠道管理（契约：token 永不回传，状态只含尾 4 位掩码）----------

export interface TelegramStatus {
  configured: boolean
  token_masked: string | null
  config_source: 'env' | 'store' | 'file' | 'none'
  running: boolean
  allowed_chats: number[]
  // kind = 后端稳定原因码（proxy / connect_timeout / connection / tls / timeout / http /
  // bad_response / api / unknown），前端据此本地化；type 只是异常类名，仅作技术细节提示
  last_poll_error: {
    type: string
    kind: string
    at: string
    failures: number
    retry_in: number
    error_code?: number
  } | null
  last_inbound_at: string | null
  // null = 未知（渠道未运行）；true/false = Telegram 流量是否经 HTTPS_PROXY 等代理环境变量
  proxy_configured: boolean | null
}

export interface TelegramTestResult {
  status: 'sent' | 'failed'
  targets: number[]
  failed: number[]
}

export interface PendingChat {
  chat_id: number
  name: string
  first_seen_at: string
}

export const telegramApi = {
  getStatus: () => api.get<TelegramStatus>('/api/v1/telegram/status'),
  // PUT 语义（契约修订）：渠道已配置时 token 可留空（保持现有 token，仅更新 chat_ids）；
  // 未配置时 token 必填，留空/掩码值后端 422。chat_ids 全量覆盖。
  saveConfig: (token: string | undefined, chat_ids: number[]) =>
    api.put<void>('/api/v1/telegram/config', { token, chat_ids }),
  migrateLegacyFile: () => api.post<void>('/api/v1/telegram/config/migrate'),
  // 200 但 status=failed 表示部分/全部 chat 发送失败（如网络不通），调用方必须检查
  sendTest: (chat_id?: number) =>
    api.post<TelegramTestResult>('/api/v1/telegram/test', chat_id === undefined ? {} : { chat_id }),
  listPendingChats: () => api.get<PendingChat[]>('/api/v1/telegram/pending_chats'),
  resolvePendingChat: (chat_id: number, action: 'allow' | 'deny') =>
    api.post<void>(`/api/v1/telegram/pending_chats/${chat_id}`, { action }),
}

// ---------- Webhook 通知（契约：密钥永不回传——掩码 **** + 尾 4 位；掩码/留空 = 保持已保存的密钥）----------

export type WebhookKind = 'generic' | 'mtphotos'
export type WebhookStage = 'backup_completed'

/** GET /webhooks 的端点形态（密钥字段已掩码，可直接回填表单后原样提交）。 */
export interface WebhookEndpoint {
  id: string
  kind: WebhookKind
  name: string
  stages: WebhookStage[]
  enabled: boolean
  url: string
  method: 'GET' | 'POST'
  headers: Record<string, string>
  body: string
  timeout_seconds: number
  mtphotos?: { base_url: string; gallery_id: string; scan_type: string | null }
}

export interface WebhookStatus {
  running: boolean
  pending: number
  total: number
  enabled: number
  store_available: boolean
}

export interface WebhookStageMeta {
  id: WebhookStage
  label: string
  event_type: string
  variables: Record<string, string>
}

export interface WebhookTestResult {
  success: boolean
  status: number | null
  duration_ms: number
  response: { content_type: string | null; body: string; truncated: boolean } | null
  error: { kind: string; detail: string } | null
  note?: string
  // 实际发出的请求（密钥已掩码）；body 为渲染后的请求体或 null
  request: { method: 'GET' | 'POST'; url: string; headers: Record<string, string>; body: string | null }
}

export interface MtGalleriesResult {
  server: { reachable: boolean; version?: string; build?: string; status?: number }
  galleries: { id: string; name: string; folders: string[] }[]
}

/** 新建/更新共用的提交载荷（PUT 时带 id）。两种类型字段集不同：
 *  generic 提交展开后的请求；mtphotos 只提交预设参数（请求由后端展开）。 */
interface WebhookPayloadBase {
  id?: string
  name: string
  stages: WebhookStage[]
  enabled: boolean
  timeout_seconds?: number
}
export type WebhookPayload =
  | (WebhookPayloadBase & {
      kind: 'generic'
      method: 'GET' | 'POST'
      url: string
      headers: Record<string, string>
      body: string
    })
  | (WebhookPayloadBase & {
      kind: 'mtphotos'
      mtphotos: { base_url: string; api_key: string; gallery_id: string; scan_type: string | null }
    })

export const webhookApi = {
  list: () => api.get<{ endpoints: WebhookEndpoint[]; status: WebhookStatus }>('/api/v1/webhooks'),
  meta: () => api.get<{ stages: WebhookStageMeta[]; sample_event: Record<string, unknown> }>('/api/v1/webhooks/meta'),
  create: (payload: WebhookPayload) => api.post<WebhookEndpoint>('/api/v1/webhooks', payload),
  update: (id: string, payload: WebhookPayload) =>
    api.put<WebhookEndpoint>(`/api/v1/webhooks/${encodeURIComponent(id)}`, { ...payload, id }),
  remove: (id: string) => api.delete<void>(`/api/v1/webhooks/${encodeURIComponent(id)}`),
  setEnabled: (id: string, enabled: boolean) =>
    api.patch<WebhookEndpoint>(`/api/v1/webhooks/${encodeURIComponent(id)}`, { enabled }),
  // 测试发送会【真实】请求目标端点（MT Photos 预设 = 真的触发一次图库扫描）
  testSaved: (id: string) => api.post<WebhookTestResult>(`/api/v1/webhooks/${encodeURIComponent(id)}/test`),
  // 对未保存的表单做测试发送：不落库。id 一律剔除（未保存的表单若沿用已保存密钥，
  // 用 mtGalleries/headers 的掩码值由后端按「无 id」处理会拿不到密钥——保存后再测）
  testUnsaved: (payload: WebhookPayload) =>
    api.post<WebhookTestResult>('/api/v1/webhooks/test', { ...payload, id: undefined }),
  mtGalleries: (body: { base_url: string; api_key: string; id?: string }) =>
    api.post<MtGalleriesResult>('/api/v1/webhooks/mtphotos/galleries', body),
}
