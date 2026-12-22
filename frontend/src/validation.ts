// 纯函数表单校验规则（无 DOM 依赖，便于单元测试）。
// 目录模板规则与后端 backend/app/domain/storage_layout.py::normalize_dir_template 逐条对齐：
//   - "/" 分隔层级，1–4 层，首尾 "/" 剥离，空段忽略；
//   - 每层至少含一个 {year}/{month}/{day}；
//   - 任何未知的 {...} token 整条拒绝。
// 后端对非法模板静默回退平铺；前端在保存前就给出原因，避免"保存了却不生效"。

export type TemplateIssue = 'empty' | 'depth' | 'noToken' | 'unknownToken'

export const MAX_TEMPLATE_DEPTH = 4

const TOKEN_OK = /\{(year|month|day)\}/
// 与后端 _TOKEN_UNKNOWN 同义：不是 year/month/day 的 {...}
const TOKEN_UNKNOWN = /\{(?!year\}|month\}|day\})[^{}]*\}/

/** 校验自定义目录模板；合法返回 null，否则返回问题码。 */
export function validateDirTemplate(value: string): TemplateIssue | null {
  const stripped = value.trim().replace(/^\/+|\/+$/g, '')
  if (!stripped) return 'empty'
  const parts = stripped.split('/').filter((p) => p.length > 0)
  if (parts.length > MAX_TEMPLATE_DEPTH) return 'depth'
  for (const part of parts) {
    if (TOKEN_UNKNOWN.test(part)) return 'unknownToken'
    if (!TOKEN_OK.test(part)) return 'noToken'
  }
  return null
}

/**
 * 解析 Telegram chat_id 输入：只接受数字，允许群组/频道惯用的前导 "-"。
 * 非法（空、仅 "-"、超出安全整数）返回 null。
 */
export function parseChatId(raw: string): number | null {
  const s = raw.trim()
  if (!/^-?\d{1,16}$/.test(s)) return null
  const n = Number(s)
  return Number.isSafeInteger(n) ? n : null
}

/** 过滤 chat_id 输入框中的非法字符（保留数字与前导 "-"）。 */
export function sanitizeChatIdInput(raw: string): string {
  let out = ''
  for (const ch of raw) {
    if (ch === '-' && out === '') out += ch
    else if (/\d/.test(ch)) out += ch
  }
  return out
}

export type PasswordIssue = 'empty' | 'mismatch' | null

/**
 * 修改密码表单校验。后端规则（backend/app/api/common.py::ChangePasswordBody）：
 * new_password 最短 1 个字符——没有长度/复杂度要求，前端不另造策略，只拦空值与两次不一致。
 */
export function validatePasswordChange(
  next: string,
  confirm: string,
): { newIssue: PasswordIssue; confirmIssue: PasswordIssue } {
  return {
    newIssue: next.length === 0 ? 'empty' : null,
    confirmIssue: confirm.length === 0 ? 'empty' : confirm !== next ? 'mismatch' : null,
  }
}

export function passwordChangeValid(next: string, confirm: string): boolean {
  const r = validatePasswordChange(next, confirm)
  return r.newIssue === null && r.confirmIssue === null
}
