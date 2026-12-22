import { describe, expect, it } from 'vitest'
import { LOG_KEEP_MAX, logStreamActive, mergeLogEntry } from './scanLogs'

interface L {
  seq: number
  phase?: string
  message?: string
}

function fresh() {
  const logs: L[] = []
  const seen = new Set<number>()
  return { logs, seen }
}

describe('mergeLogEntry', () => {
  it('按 seq 去重：同一 seq 第二次合并返回 false 且不重复', () => {
    const { logs, seen } = fresh()
    expect(mergeLogEntry(logs, seen, { seq: 1 })).toBe(true)
    expect(mergeLogEntry(logs, seen, { seq: 1 })).toBe(false)
    expect(mergeLogEntry(logs, seen, { seq: 2 })).toBe(true)
    expect(logs.map((l) => l.seq)).toEqual([1, 2])
    expect([...seen]).toEqual([1, 2])
  })

  it('乱序到达保持升序（HTTP 结果与 SSE 帧交错）', () => {
    const { logs, seen } = fresh()
    mergeLogEntry(logs, seen, { seq: 3 })
    mergeLogEntry(logs, seen, { seq: 1 })
    mergeLogEntry(logs, seen, { seq: 2 })
    expect(logs.map((l) => l.seq)).toEqual([1, 2, 3])
    mergeLogEntry(logs, seen, { seq: 5 })
    mergeLogEntry(logs, seen, { seq: 4 })
    expect(logs.map((l) => l.seq)).toEqual([1, 2, 3, 4, 5])
  })

  it('超出上限裁掉最旧的条目并释放其 seq，释放的 seq 可重新加入', () => {
    const { logs, seen } = fresh()
    for (const seq of [1, 2, 3, 4]) mergeLogEntry(logs, seen, { seq }, 3)
    expect(logs.map((l) => l.seq)).toEqual([2, 3, 4])
    expect(seen.has(1)).toBe(false)
    // 已被裁掉的旧 seq 再次到达（如 SSE 回放）视为新增；就位后仍超上限 → 再次裁掉最旧（仍是 1）
    expect(mergeLogEntry(logs, seen, { seq: 1 }, 3)).toBe(true)
    expect(logs.map((l) => l.seq)).toEqual([2, 3, 4])
    expect(seen.has(1)).toBe(false)
    expect([...seen].sort()).toEqual([2, 3, 4])
  })

  it('默认上限为 LOG_KEEP_MAX', () => {
    const { logs, seen } = fresh()
    for (let seq = 1; seq <= LOG_KEEP_MAX + 10; seq++) mergeLogEntry(logs, seen, { seq })
    expect(logs).toHaveLength(LOG_KEEP_MAX)
    expect(logs[0].seq).toBe(11)
    expect(seen.size).toBe(LOG_KEEP_MAX)
  })

  it('非法条目被拒绝：null/undefined/seq 非数字或非有限', () => {
    const { logs, seen } = fresh()
    expect(mergeLogEntry(logs, seen, null)).toBe(false)
    expect(mergeLogEntry(logs, seen, undefined)).toBe(false)
    expect(mergeLogEntry(logs, seen, { seq: Number.NaN })).toBe(false)
    expect(mergeLogEntry(logs, seen, { seq: Number.POSITIVE_INFINITY })).toBe(false)
    expect(mergeLogEntry(logs, seen, { seq: '7' as unknown as number })).toBe(false)
    expect(logs).toEqual([])
    expect(seen.size).toBe(0)
  })
})

describe('logStreamActive', () => {
  it('空日志 → 不在滚动', () => {
    expect(logStreamActive([])).toBe(false)
  })

  it('最后一条不是终态 → 在滚动', () => {
    expect(logStreamActive([{ phase: 'started' }])).toBe(true)
    expect(logStreamActive([{ phase: 'scanning' }])).toBe(true)
    expect(logStreamActive([{ phase: 'validating' }])).toBe(true)
    expect(logStreamActive([{ phase: 'local_indexing' }])).toBe(true)
  })

  it('最后一条是终态 done → 不在滚动（只看最后一条）', () => {
    expect(logStreamActive([{ phase: 'done' }])).toBe(false)
    expect(logStreamActive([{ phase: 'done' }, { phase: 'scanning' }, { phase: 'done' }])).toBe(false)
  })

  it('最后一条没有 phase（undefined/null）→ 不在滚动', () => {
    expect(logStreamActive([{}])).toBe(false)
    expect(logStreamActive([{ phase: undefined }])).toBe(false)
    expect(logStreamActive([{ phase: null as unknown as string }])).toBe(false)
  })
})
