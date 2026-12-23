// Webhook 表单的纯逻辑（无 Vue 依赖，可单测）：
// - 掩码/留空的密钥字段在提交时「保持已保存的值」（后端契约），前端只需原样回传
// - 表单 ↔ 提交载荷的转换；请求头以「每行一个 Name: value」的文本编辑，避免逐键输入框的繁琐
// - 发送前的前端校验只做 UX 提示；安全与完整性由后端保证

import type { WebhookEndpoint, WebhookKind, WebhookPayload, WebhookStage } from './api'

export const MASK = '****'

export interface HeaderRow {
  name: string
  value: string
  /** 该行的值是后端回传的掩码（用户未改动）：提交时后端沿用已保存的密钥。 */
  masked: boolean
}

export interface WebhookForm {
  id: string | null
  kind: WebhookKind
  name: string
  stages: WebhookStage[]
  enabled: boolean
  method: 'GET' | 'POST'
  url: string
  headers: HeaderRow[]
  body: string
  timeoutSeconds: number
  // mtphotos 预设（kind === 'mtphotos' 时有效）
  mtBaseUrl: string
  mtApiKey: string
  mtGalleryId: string
  mtScanType: string
}

export const DEFAULT_TIMEOUT_SECONDS = 10

/** 新建时可选的模板。顺序即表单里的展示顺序；以后加新模板 = 在此登记 + 表单加一段字段。 */
export const WEBHOOK_TEMPLATES: readonly WebhookKind[] = ['generic', 'mtphotos']

export function emptyForm(kind: WebhookKind = 'generic'): WebhookForm {
  return {
    id: null,
    kind,
    name: '',
    stages: ['backup_completed'],
    enabled: true,
    method: 'POST',
    url: '',
    headers: [],
    body: '',
    timeoutSeconds: DEFAULT_TIMEOUT_SECONDS,
    mtBaseUrl: '',
    mtApiKey: '',
    mtGalleryId: '',
    mtScanType: '',
  }
}

/**
 * 新建时切换模板：两种模板的字段集不同，目标模板的字段从空开始；
 * 两边通用的「名称 / 阶段 / 启用 / 超时」保留，用户不必重填名称。
 * 只应在【未保存】的表单上调用——已保存端点的类型创建后不可更改。
 */
export function switchTemplate(form: WebhookForm, kind: WebhookKind): WebhookForm {
  if (form.kind === kind) return form
  return {
    ...emptyForm(kind),
    name: form.name,
    stages: [...form.stages],
    enabled: form.enabled,
    timeoutSeconds: form.timeoutSeconds,
  }
}

/** 密钥类请求头：值整行用密码框展示并提供显隐切换。与后端 header_is_secret 的判定词保持一致。 */
const SECRET_HEADER_HINTS = ['authorization', 'api-key', 'apikey', 'token', 'secret', 'password']

export function headerIsSecret(name: string): boolean {
  const lowered = name.toLowerCase()
  return SECRET_HEADER_HINTS.some((hint) => lowered.includes(hint))
}

/** 端点（后端掩码形态）→ 表单。掩码的密钥行标记 masked，提示「未修改则保持」。 */
export function formFromEndpoint(ep: WebhookEndpoint): WebhookForm {
  const headers = Object.entries(ep.headers ?? {}).map(([name, value]) => ({
    name,
    value,
    masked: value.startsWith(MASK),
  }))
  // mtphotos 预设的 Key 存于展开后的 x-api-key 头；表单里改用专用字段承载
  const mtKeyIndex = ep.kind === 'mtphotos' ? headers.findIndex((h) => h.name.toLowerCase() === 'x-api-key') : -1
  const mtApiKey = mtKeyIndex >= 0 ? headers.splice(mtKeyIndex, 1)[0].value : ''
  return {
    id: ep.id,
    kind: ep.kind,
    name: ep.name,
    stages: [...ep.stages],
    enabled: ep.enabled,
    method: ep.method,
    url: ep.kind === 'mtphotos' ? '' : ep.url,
    headers: ep.kind === 'mtphotos' ? [] : headers,
    body: ep.body ?? '',
    timeoutSeconds: ep.timeout_seconds || DEFAULT_TIMEOUT_SECONDS,
    mtBaseUrl: ep.mtphotos?.base_url ?? '',
    mtApiKey,
    mtGalleryId: ep.mtphotos?.gallery_id ?? '',
    mtScanType: ep.mtphotos?.scan_type ?? '',
  }
}

/** 表单 → 提交载荷。URL 中的密钥参数后端自行按掩码合并，这里原样提交。 */
export function payloadFromForm(f: WebhookForm): WebhookPayload {
  const base = {
    id: f.id ?? undefined,
    name: f.name.trim(),
    stages: [...f.stages],
    enabled: f.enabled,
    timeout_seconds: f.timeoutSeconds,
  }
  if (f.kind === 'mtphotos') {
    return {
      ...base,
      kind: 'mtphotos',
      mtphotos: {
        base_url: f.mtBaseUrl.trim(),
        api_key: f.mtApiKey.trim(),
        gallery_id: f.mtGalleryId.trim(),
        scan_type: f.mtScanType.trim() || null,
      },
    }
  }
  const headers: Record<string, string> = {}
  for (const h of f.headers) {
    const name = h.name.trim()
    if (!name) continue // 没写名字的空行忽略
    headers[name.toLowerCase()] = h.value
  }
  return {
    ...base,
    kind: 'generic',
    method: f.method,
    url: f.url.trim(),
    headers,
    body: f.method === 'POST' ? f.body : '',
  }
}

export interface FormIssue {
  field:
    | 'name' | 'url' | 'body' | 'headers'
    | 'mtBaseUrl' | 'mtApiKey' | 'mtGalleryId' | 'mtScanType'
  messageKey: string
}

/** 提交前的 UX 校验（后端才是最终防线）。返回按字段顺序排列的问题列表。 */
export function validateForm(f: WebhookForm): FormIssue[] {
  const issues: FormIssue[] = []
  if (!f.name.trim()) issues.push({ field: 'name', messageKey: 'v.wh.issue.nameRequired' })
  if (f.kind === 'mtphotos') {
    if (!f.mtBaseUrl.trim()) issues.push({ field: 'mtBaseUrl', messageKey: 'v.wh.issue.baseUrlRequired' })
    if (!f.mtApiKey.trim()) issues.push({ field: 'mtApiKey', messageKey: 'v.wh.issue.apiKeyRequired' })
    const gid = f.mtGalleryId.trim()
    if (!gid) issues.push({ field: 'mtGalleryId', messageKey: 'v.wh.issue.galleryRequired' })
    else if (/[/ ?#]/.test(gid)) issues.push({ field: 'mtGalleryId', messageKey: 'v.wh.issue.galleryInvalid' })
    if (f.mtScanType.trim() && !/^[A-Za-z0-9_-]+$/.test(f.mtScanType.trim()))
      issues.push({ field: 'mtScanType', messageKey: 'v.wh.issue.scanTypeInvalid' })
    return issues
  }
  if (!/^https?:\/\/\S+$/i.test(f.url.trim()))
    issues.push({ field: 'url', messageKey: 'v.wh.issue.urlInvalid' })
  if (f.method === 'GET' && f.body.trim()) issues.push({ field: 'body', messageKey: 'v.wh.issue.getCannotHaveBody' })
  const dup = duplicatedHeaderNames(f.headers)
  if (dup) issues.push({ field: 'headers', messageKey: 'v.wh.issue.duplicateHeader' })
  return issues
}

/** 重复（大小写不敏感）的非空请求头名；后端会 422，这里提前提示。 */
export function duplicatedHeaderNames(rows: HeaderRow[]): string | null {
  const seen = new Set<string>()
  for (const r of rows) {
    const key = r.name.trim().toLowerCase()
    if (!key) continue
    if (seen.has(key)) return key
    seen.add(key)
  }
  return null
}

// 有专属文案的后端稳定原因码。其余（含后端兜底的 error）一律回退通用失败文案：
// v.wh.err.* 的键集合必须与此处同步，由 i18n-webhooks.test.ts 锁定。
const DELIVERY_ERROR_KINDS = ['timeout', 'connection', 'ssl', 'redirect_blocked', 'http_status', 'render'] as const

/** 把后端的稳定原因码映射为可本地化的键；未知码回退通用失败文案。 */
export function deliveryErrorKey(kind: string | null | undefined): string {
  return kind && (DELIVERY_ERROR_KINDS as readonly string[]).includes(kind)
    ? `v.wh.err.${kind}`
    : 'v.wh.err.unknown'
}

/** 一行请求头文本「Name: value」→ 结构；没有冒号的行视为只有名字。 */
export function parseHeaderText(text: string): Array<{ name: string; value: string }> {
  return text
    .split('\n')
    .map((line) => {
      const idx = line.indexOf(':')
      if (idx === -1) return { name: line.trim(), value: '' }
      return { name: line.slice(0, idx).trim(), value: line.slice(idx + 1).trim() }
    })
    .filter((h) => h.name || h.value)
}
