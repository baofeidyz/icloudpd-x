// 全局共享的 SSE 客户端：整页只维持一条 /api/v1/events 连接，多个组件按事件类型订阅。
// 事件类型：snapshot（建连及每次断线重连后的状态快照）、scan_progress（扫描日志）、task / scan / plan、
// telegram（渠道状态/pending chat 变化）。
// 浏览器 EventSource 断线后自动重连，重连成功时服务端先发 snapshot——订阅方据此刷新状态即可自愈。
//
// 存活检测（watchdog）：浏览器只会在连接「明确断开」时重连，且有两种情况它不会自愈：
// (1) 连接保持 OPEN 却不再传数据的「半死」连接；(2) 响应非 200 / 非 text/event-stream 时
// 浏览器直接放弃（readyState=CLOSED，不再重连）。两者都由看门狗重建连接。
// 「半死」连接（典型：容器重建后，宿主机端口转发上的旧连接不会再有数据，但也不会被复位）
// 浏览器不会自愈——表现为状态轮询照常更新、事件驱动的区域（如扫描日志）却一直不动，
// 刷新页面才恢复。服务端空闲时每 15s 发一帧 ping，据此判定半死：超过 SSE_STALE_MS 没有任何帧
// 就强制重建连接（新连接会收到服务端的 snapshot 与日志回放，订阅方按 seq 去重）。

export type EventHandler = (data: unknown) => void

const EVENT_TYPES = ['snapshot', 'scan_progress', 'task', 'scan', 'plan', 'telegram'] as const

// 兜底轮询间隔：无事件覆盖的状态变化（如经 Telegram 暂停/恢复、会话过期）最迟这么久收敛
export const SSE_FALLBACK_POLL_MS = 30_000

// 超过这么久没有任何帧（含 ping）→ 判定连接半死，强制重建（服务端 ping 间隔 15s，容许连丢 2 帧）
export const SSE_STALE_MS = 45_000
export const SSE_WATCH_INTERVAL_MS = 10_000

const EVENT_SOURCE_CLOSED = 2 // EventSource.CLOSED
const EVENT_SOURCE_OPEN = 1 // EventSource.OPEN

const handlers = new Map<string, Set<EventHandler>>()
let source: EventSource | null = null
let watchTimer: number | null = null
let lastFrameAt = 0

function touch(): void {
  lastFrameAt = Date.now()
}

function dispatch(ev: Event): void {
  touch()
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

function open(): void {
  touch() // 建连瞬间计时；服务端建连即发 snapshot
  // 回放最近日志（服务端取最新一批），与实时流的交叠由订阅方按 seq 去重
  const es = new EventSource('/api/v1/events?after_seq=0')
  source = es
  // 只接受当前连接的帧：被 reconnectEvents 放弃的旧连接若还有迟到帧，一律丢弃
  const current = (fn: (ev: Event) => void) => (ev: Event) => {
    if (source === es) fn(ev)
  }
  for (const type of EVENT_TYPES) es.addEventListener(type, current(dispatch))
  es.addEventListener('ping', current(touch)) // 心跳：只刷新「最后收到帧」的时间
  es.onerror = () => {
    // 浏览器自动重连；无需手动处理
  }
}

/** 连接保持 OPEN 却超时没有任何帧 → 半死连接。 */
export function isStale(now: number = Date.now()): boolean {
  return source !== null && source.readyState === EVENT_SOURCE_OPEN && now - lastFrameAt > SSE_STALE_MS
}

/**
 * 浏览器已放弃连接（readyState=CLOSED）。与 CONNECTING（浏览器在自动重试）不同：
 * 响应非 200 或 Content-Type 不是 text/event-stream（典型：容器重建期间端口转发/反向代理
 * 回一个错误页）时 EventSource 直接进入 CLOSED，浏览器不再重连——只能由我们重建。
 */
export function isAbandoned(): boolean {
  return source !== null && source.readyState === EVENT_SOURCE_CLOSED
}

/** 强制重建连接（即使浏览器认为它仍然正常）。返回是否真的重建了。 */
export function reconnectEvents(): boolean {
  if (source === null) return false
  source.close()
  source = null
  if ([...handlers.values()].every((s) => s.size === 0)) return false
  open()
  return true
}

// CONNECTING 交给浏览器自动重连；OPEN 超时无帧（半死）与 CLOSED（浏览器已放弃）由看门狗重建
function needsRebuild(): boolean {
  return isStale() || isAbandoned()
}

function onWatchTick(): void {
  if (needsRebuild()) reconnectEvents()
}

// 从后台切回前台：休眠/切走期间连接可能早已半死，立即检查而不等下一个 tick
function onVisibilityChange(): void {
  if (document.visibilityState === 'visible' && needsRebuild()) reconnectEvents()
}

function startWatchdog(): void {
  if (watchTimer !== null) return
  watchTimer = window.setInterval(onWatchTick, SSE_WATCH_INTERVAL_MS)
  document.addEventListener('visibilitychange', onVisibilityChange)
}

function stopWatchdog(): void {
  if (watchTimer !== null) {
    window.clearInterval(watchTimer)
    watchTimer = null
  }
  document.removeEventListener('visibilitychange', onVisibilityChange)
}

function connect(): void {
  if (source) return
  open()
  startWatchdog()
}

function disconnect(): void {
  stopWatchdog()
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

/** 测试接缝：复位模块级连接状态（不断开伪造的 EventSource）。 */
export function __resetEventsForTests(): void {
  stopWatchdog()
  handlers.clear()
  source = null
  lastFrameAt = 0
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
