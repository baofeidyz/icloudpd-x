// 全局共享的 SSE 客户端：整页只维持一条 /api/v1/events 连接，多个组件按事件类型订阅。
// 事件类型：snapshot（建连及每次断线重连后的状态快照）、scan_progress（扫描日志）、task / scan / plan、
// telegram（渠道状态/pending chat 变化）。
// 浏览器 EventSource 断线后自动重连，重连成功时服务端先发 snapshot——订阅方据此刷新状态即可自愈。

export type EventHandler = (data: unknown) => void

const EVENT_TYPES = ['snapshot', 'scan_progress', 'task', 'scan', 'plan', 'telegram'] as const

// 兜底轮询间隔：无事件覆盖的状态变化（如经 Telegram 暂停/恢复、会话过期）最迟这么久收敛
export const SSE_FALLBACK_POLL_MS = 30_000

const handlers = new Map<string, Set<EventHandler>>()
let source: EventSource | null = null

function dispatch(ev: Event): void {
  const set = handlers.get(ev.type)
  if (!set || set.size === 0) return
  let data: unknown
  try {
    data = JSON.parse((ev as MessageEvent).data)
  } catch {
    return // 坏帧忽略
  }
  for (const handler of [...set]) handler(data)
}

function connect(): void {
  if (source) return
  // 回放最近日志（服务端取最新一批），与实时流的交叠由订阅方按 seq 去重
  source = new EventSource('/api/v1/events?after_seq=0')
  for (const type of EVENT_TYPES) source.addEventListener(type, dispatch)
  source.onerror = () => {
    // 浏览器自动重连；无需手动处理
  }
}

function disconnect(): void {
  source?.close()
  source = null
}

/** 订阅某一类型的事件，返回取消订阅函数；最后一个订阅者离开时断开连接。 */
export function subscribeEvents(type: string, handler: EventHandler): () => void {
  let set = handlers.get(type)
  if (!set) {
    set = new Set()
    handlers.set(type, set)
  }
  set.add(handler)
  connect()
  return () => {
    set!.delete(handler)
    if (set!.size === 0) handlers.delete(type)
    if ([...handlers.values()].every((s) => s.size === 0)) disconnect()
  }
}

/**
 * 节流包装：事件风暴（如批量任务终态）下至多每 minGapMs 触发一次 fn，间隔内的调用合并为末尾一次。
 * fn 执行期间又来了新事件则执行完补跑一次——进行中的那次结果可能已过期，不能丢。
 */
export function createThrottled(fn: () => Promise<void> | void, minGapMs = 1000) {
  let last = -Infinity
  let timer: number | null = null
  let inFlight = false
  let dirty = false
  let cancelled = false

  async function run(): Promise<void> {
    timer = null
    if (cancelled) return
    last = Date.now()
    inFlight = true
    dirty = false
    try {
      await fn()
    } catch {
      // 调用方自行处理错误
    } finally {
      inFlight = false
      if (dirty && !cancelled) call()
    }
  }

  function call(): void {
    if (cancelled) return
    if (inFlight) {
      dirty = true
      return
    }
    const wait = last + minGapMs - Date.now()
    if (wait <= 0) {
      if (timer !== null) clearTimeout(timer)
      void run()
    } else if (timer === null) {
      timer = window.setTimeout(run, wait)
    }
  }

  function cancel(): void {
    cancelled = true
    if (timer !== null) clearTimeout(timer)
  }

  return { call, cancel }
}
