// 时间显示工具：后端时间戳统一为 UTC ISO 格式（带 +00:00 后缀），
// 直接截断展示会差一个时区，这里统一转成本地时区的 YYYY-MM-DD HH:mm:ss。
function toDate(value: Date | number | string | null | undefined): Date | null {
  if (value == null) return null
  const d = value instanceof Date ? value : new Date(value)
  return Number.isNaN(d.getTime()) ? null : d
}

const pad = (n: number) => String(n).padStart(2, '0')

export function formatLocalTime(iso: string | null | undefined): string {
  if (!iso) return ''
  const d = toDate(iso)
  // 无法解析的字符串原样截断展示，便于发现问题
  if (!d) return iso.replace('T', ' ').slice(0, 19)
  return (
    `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
    `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
  )
}

/** 本地时区的 HH:mm:ss；value 可为 ISO 字符串、时间戳或 Date。无效/空值返回 ''。 */
export function formatClock(value: Date | number | string | null | undefined): string {
  const d = toDate(value)
  if (!d) return ''
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}
