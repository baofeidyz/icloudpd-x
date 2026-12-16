import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createThrottled } from './events'

beforeEach(() => vi.useFakeTimers())
afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('createThrottled', () => {
  it('首个调用立即执行', async () => {
    const fn = vi.fn()
    const t = createThrottled(fn, 1000)
    t.call()
    await vi.advanceTimersByTimeAsync(0)
    expect(fn).toHaveBeenCalledTimes(1)
  })

  it('间隔内的调用合并为末尾一次', async () => {
    const fn = vi.fn()
    const t = createThrottled(fn, 1000)
    t.call()
    await vi.advanceTimersByTimeAsync(0) // 首次执行完成
    t.call()
    t.call()
    t.call() // 间隔内三次 → 只排程一次
    await vi.advanceTimersByTimeAsync(1000)
    expect(fn).toHaveBeenCalledTimes(2)
  })

  it('执行中的新调用在完成后补跑一次（dirty 重跑）', async () => {
    let release!: () => void
    const fn = vi.fn((): Promise<void> => new Promise<void>((r) => (release = r)))
    const t = createThrottled(fn, 1000)
    t.call()
    await vi.advanceTimersByTimeAsync(0)
    expect(fn).toHaveBeenCalledTimes(1) // 第一次执行中（promise 未 resolve）

    t.call() // 执行期间到达 → 标记 dirty
    release()
    await vi.advanceTimersByTimeAsync(0)
    // 补跑按节流间隔调度（不丢事件，但也不过频）
    expect(fn).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1000)
    expect(fn).toHaveBeenCalledTimes(2)
  })

  it('cancel 后不再执行排程中的调用', async () => {
    const fn = vi.fn()
    const t = createThrottled(fn, 1000)
    t.call()
    await vi.advanceTimersByTimeAsync(0)
    t.call() // 排程一次
    t.cancel()
    await vi.advanceTimersByTimeAsync(5000)
    expect(fn).toHaveBeenCalledTimes(1)
  })

  it('fn 抛错不外溢、不阻断后续调度', async () => {
    const fn = vi.fn(() => {
      throw new Error('boom')
    })
    const t = createThrottled(fn, 1000)
    expect(() => t.call()).not.toThrow()
    await vi.advanceTimersByTimeAsync(0)
    expect(fn).toHaveBeenCalledTimes(1)
    t.call()
    await vi.advanceTimersByTimeAsync(1000)
    expect(fn).toHaveBeenCalledTimes(2) // 失败后仍可再次调度
  })
})
