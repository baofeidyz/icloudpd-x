import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  SSE_STALE_MS,
  SSE_WATCH_INTERVAL_MS,
  __resetEventsForTests,
  createThrottled,
  reconnectEvents,
  subscribeEvents,
} from './events'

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

// ---------- SSE 看门狗（stub EventSource，断言关闭/重建次数） ----------

/** 伪造的 EventSource：记录实例、监听器与 close()；readyState 由测试显式推进。 */
class FakeEventSource {
  static instances: FakeEventSource[] = []
  readyState = 0 // CONNECTING
  onerror: ((ev: Event) => void) | null = null
  closed = false
  readonly listeners = new Map<string, Set<(ev: Event) => void>>()

  constructor(
    public url: string,
    _withCredentials?: boolean,
  ) {
    FakeEventSource.instances.push(this)
  }

  addEventListener(type: string, fn: (ev: Event) => void): void {
    let set = this.listeners.get(type)
    if (!set) this.listeners.set(type, (set = new Set()))
    set!.add(fn)
  }

  close(): void {
    this.closed = true
    this.readyState = 2
  }

  /** 浏览器建连完成（OPEN）。 */
  established(): this {
    this.readyState = 1
    return this
  }

  /** 服务端推来一帧。 */
  emit(type: string, data: unknown = {}): void {
    for (const fn of [...(this.listeners.get(type) ?? [])]) {
      fn({ type, data: JSON.stringify(data) } as MessageEvent)
    }
  }
}

const latest = (): FakeEventSource => FakeEventSource.instances[FakeEventSource.instances.length - 1]

describe('SSE watchdog', () => {
  beforeEach(() => {
    FakeEventSource.instances = []
    vi.stubGlobal('EventSource', FakeEventSource)
  })
  afterEach(() => {
    __resetEventsForTests()
    vi.unstubAllGlobals()
  })

  it('OPEN 连接超过 SSE_STALE_MS 无帧 → 关闭并重建；每次失效只重建一次', async () => {
    const unsub = subscribeEvents('snapshot', () => {})
    expect(FakeEventSource.instances).toHaveLength(1)
    const first = latest().established()

    await vi.advanceTimersByTimeAsync(SSE_STALE_MS)
    expect(FakeEventSource.instances).toHaveLength(1) // 恰好到阈值（含 t=45s 的 tick）仍不算超时

    await vi.advanceTimersByTimeAsync(SSE_WATCH_INTERVAL_MS)
    expect(FakeEventSource.instances).toHaveLength(2)
    expect(first.closed).toBe(true)

    // 新连接若也半死，同样再过 SSE_STALE_MS 才重建一次（期间多个 tick 不重复重建）
    const second = latest().established()
    await vi.advanceTimersByTimeAsync(SSE_STALE_MS + 2 * SSE_WATCH_INTERVAL_MS)
    expect(FakeEventSource.instances).toHaveLength(3)
    expect(second.closed).toBe(true)
    unsub()
  })

  it('ping 心跳帧保活：持续有帧的 OPEN 连接不会被重建', async () => {
    const unsub = subscribeEvents('snapshot', () => {})
    const es = latest().established()
    for (let i = 0; i < 16; i++) {
      await vi.advanceTimersByTimeAsync(15_000)
      es.emit('ping') // 服务端空闲时每 15s 一帧
    }
    await vi.advanceTimersByTimeAsync(SSE_WATCH_INTERVAL_MS)
    expect(FakeEventSource.instances).toHaveLength(1)
    expect(es.closed).toBe(false)
    unsub()
  })

  it('业务事件帧同样计入存活', async () => {
    const unsub = subscribeEvents('task', () => {})
    const es = latest().established()
    for (let i = 0; i < 10; i++) {
      await vi.advanceTimersByTimeAsync(20_000)
      es.emit('task', { n: i })
    }
    expect(FakeEventSource.instances).toHaveLength(1)
    unsub()
  })

  it('CONNECTING（浏览器在自动重连）交给浏览器，不插手', async () => {
    const unsub = subscribeEvents('snapshot', () => {})
    await vi.advanceTimersByTimeAsync(5 * SSE_STALE_MS)
    expect(FakeEventSource.instances).toHaveLength(1)
    expect(latest().closed).toBe(false)
    unsub()
  })

  it('CLOSED（浏览器已放弃：非 200 / 错误 Content-Type）→ 看门狗重建', async () => {
    const unsub = subscribeEvents('snapshot', () => {})
    const first = latest()
    first.readyState = 2
    await vi.advanceTimersByTimeAsync(SSE_WATCH_INTERVAL_MS)
    expect(FakeEventSource.instances).toHaveLength(2)
    expect(first.closed).toBe(true)
    unsub()
  })

  it('最后一个订阅者离开后：连接关闭，看门狗不再重建', async () => {
    const unsub = subscribeEvents('snapshot', () => {})
    const unsub2 = subscribeEvents('scan_progress', () => {})
    const first = latest().established()
    unsub()
    await vi.advanceTimersByTimeAsync(SSE_STALE_MS + SSE_WATCH_INTERVAL_MS)
    expect(FakeEventSource.instances).toHaveLength(2) // 仅一个订阅者时仍由看门狗重建
    const second = latest()
    unsub2()
    expect(second.closed).toBe(true)
    await vi.advanceTimersByTimeAsync(5 * SSE_STALE_MS)
    expect(FakeEventSource.instances).toHaveLength(2)
  })

  it('reconnectEvents 后订阅者从新的连接实例收到事件；旧实例不再触发', () => {
    const handler = vi.fn()
    const unsub = subscribeEvents('scan_progress', handler)
    const first = latest()
    expect(reconnectEvents()).toBe(true)
    expect(first.closed).toBe(true)
    expect(FakeEventSource.instances).toHaveLength(2)
    const second = latest().established()
    second.emit('scan_progress', { seq: 1, message: 'a' })
    expect(handler).toHaveBeenCalledTimes(1)
    expect(handler).toHaveBeenLastCalledWith({ seq: 1, message: 'a' })
    first.emit('scan_progress', { seq: 2, message: 'b' }) // 旧实例的迟到帧不再分发
    expect(handler).toHaveBeenCalledTimes(1)
    unsub()
    expect(second.closed).toBe(true)
  })

  it('没有连接时 reconnectEvents 返回 false', () => {
    expect(reconnectEvents()).toBe(false)
    expect(FakeEventSource.instances).toHaveLength(0)
  })

  it('从后台切回前台时若已半死立即重建；未超时或仍不可见则不动', async () => {
    const visibility = vi.spyOn(document, 'visibilityState', 'get')
    visibility.mockReturnValue('visible')
    const unsub = subscribeEvents('snapshot', () => {})
    const first = latest().established()

    // 未超时：切回不动
    vi.setSystemTime(Date.now() + 10_000)
    document.dispatchEvent(new Event('visibilitychange'))
    expect(FakeEventSource.instances).toHaveLength(1)

    // 时间跳过阈值（休眠唤醒）但不触发定时器：切到后台不动，切回可见立即重建
    vi.setSystemTime(Date.now() + SSE_STALE_MS)
    visibility.mockReturnValue('hidden')
    document.dispatchEvent(new Event('visibilitychange'))
    expect(FakeEventSource.instances).toHaveLength(1)
    visibility.mockReturnValue('visible')
    document.dispatchEvent(new Event('visibilitychange'))
    expect(FakeEventSource.instances).toHaveLength(2)
    expect(first.closed).toBe(true)
    unsub()
  })

  it('订阅时建连 URL 带 after_seq=0（服务端回放最近日志）', () => {
    const unsub = subscribeEvents('snapshot', () => {})
    expect(latest().url).toBe('/api/v1/events?after_seq=0')
    unsub()
  })
})
