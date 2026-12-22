// 扫描日志合并：SSE 实时推送与 HTTP 增量拉取是两个数据源，同一 seq 可能先后到达，
// 也可能乱序到达（先收到实时帧，再收到包含更早条目的拉取结果）。这里保证：
// - 按 seq 去重（seq 由服务端持久化、跨重启单调递增）
// - 日志数组始终按 seq 升序（乱序到达时就地重排，保持响应式引用不变）
// - 超出上限时裁掉最旧的条目，并同步释放去重集合

export interface SeqEntry {
  seq: number
}

export const LOG_KEEP_MAX = 400

/** 合并一条日志；返回是否真的新增（重复或非法返回 false）。 */
export function mergeLogEntry<T extends SeqEntry>(
  logs: T[],
  seen: Set<number>,
  entry: T | null | undefined,
  max: number = LOG_KEEP_MAX,
): boolean {
  if (!entry || typeof entry.seq !== 'number' || !Number.isFinite(entry.seq)) return false
  if (seen.has(entry.seq)) return false
  seen.add(entry.seq)
  const inOrder = logs.length === 0 || logs[logs.length - 1].seq < entry.seq
  logs.push(entry)
  if (!inOrder) logs.sort((a, b) => a.seq - b.seq)
  if (logs.length > max) {
    for (const dropped of logs.splice(0, logs.length - max)) seen.delete(dropped.seq)
  }
  return true
}

/** 日志是否仍在滚动：最后一条不是终态（phase=done）→ 扫描进行中，拉取用短间隔。 */
export function logStreamActive(logs: Array<{ phase?: string | null }>): boolean {
  if (logs.length === 0) return false
  const last = logs[logs.length - 1]
  // phase 缺失/null（非扫描进度条目）视为不在滚动，避免永久短间隔轮询
  return typeof last.phase === 'string' && last.phase !== 'done'
}
