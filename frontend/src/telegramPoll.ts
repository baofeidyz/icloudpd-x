// Telegram 轮询错误：后端原因码（classify_poll_error）→ 前端 i18n key / 连通性判定。
// 纯函数，便于单测；TelegramView 据此本地化展示，并决定是否提示「需要代理」。
// 绝不展示原始异常消息（可能含 /bot<token>/ 路径），后端也只回传原因码 + 类名。

export const POLL_ERROR_KINDS = [
  'proxy',
  'proxy_config',
  'connect_timeout',
  'connection',
  'tls',
  'timeout',
  'http',
  'bad_response',
  'api',
  'unknown',
] as const

export type PollErrorKind = (typeof POLL_ERROR_KINDS)[number]

/** 原因码 → i18n key；未知/缺失（含旧后端回传的原始类名）一律落到 unknown。 */
export function pollErrorKey(kind: string | undefined | null): string {
  const known = (POLL_ERROR_KINDS as readonly string[]).includes(kind ?? '')
  return `v.tg.pollError.${known ? kind : 'unknown'}`
}

/**
 * 连接层失败（代理/超时/DNS/TLS）：bot 完全收不到消息，且代理提示有意义；
 * api / http / bad_response 是 Telegram 已应答的业务/响应异常，与代理无关。
 */
export function isConnectivityKind(kind: string | undefined | null): boolean {
  return ['proxy', 'proxy_config', 'connect_timeout', 'connection', 'tls', 'timeout', 'unknown'].includes(
    kind ?? '',
  )
}
