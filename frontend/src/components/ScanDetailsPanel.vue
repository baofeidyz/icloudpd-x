<script setup lang="ts">
// 扫描详情与日志面板：实时日志 + 最近扫描详情表。
// 供仪表盘内嵌（仅扫描进行中挂载）与扫描页复用。
// 日志有两个数据源，统一经 mergeLogEntry 按 seq 去重合并（两者可能乱序到达）：
// - SSE scan_progress（/api/v1/events，整页共享一条连接；建连时服务端回放最近日志）
// - HTTP 增量拉取 /api/v1/scans/logs?after_seq=：挂载即拉一次（不依赖 SSE 是否存活），
//   之后扫描进行中 5s 一拉、否则 30s 兜底一拉——SSE 半死时日志仍持续滚动。
// 详情表由 SSE 事件驱动刷新 + 低速兜底轮询。
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { api } from '../api'
import { SSE_FALLBACK_POLL_MS, createThrottled, subscribeEvents } from '../events'
import { formatLocalTime } from '../format'
import { coverageLabel, outcome } from '../dashboardText'
import { useI18n } from '../i18n'
import { logStreamActive, mergeLogEntry } from '../scanLogs'

const { t } = useI18n()

// 父组件在「扫描进行中」展示本面板时传 true：多账号下最后一条日志可能已是某账号的 done，
// 仅凭日志尾部判断会提前降到慢速轮询
const props = withDefaults(defineProps<{ active?: boolean }>(), { active: false })

// 日志拉取间隔：扫描进行中（props.active 或日志流未终止）用短间隔，否则用兜底长间隔
const LOG_POLL_ACTIVE_MS = 5_000
// 单次拉取上限（服务端上限 500）
const LOG_FETCH_LIMIT = 200
// 距底部不超过这么多像素视为「在底部」，新日志到达时才自动跟随滚动
const STICK_THRESHOLD_PX = 32

interface ScanDetail {
  id: number
  state: string
  coverage_state: string | null
  page_count: number | null
  observed_unique_count: number | null
  duplicate_count: number | null
  terminal_observed: boolean | null
  expected_asset_count: number | null
  manifest_digest: string | null
  error_code: string | null
  started_at: string | null
}

interface LogEntry {
  seq: number
  time: string
  account_id: number
  display_name: string | null
  message: string
  phase?: string | null
}

const scans = ref<ScanDetail[]>([])
const logs = ref<LogEntry[]>([])
const logBox = ref<HTMLElement | null>(null)
// 按 seq 去重（SSE 回放与 HTTP 结果、实时帧与拉取结果都会交叠）
const seen = new Set<number>()
// 已展示的最高 seq：下一次 HTTP 拉取的 after_seq
let lastSeq = 0
let inFlight = false
let pollTimer: number | null = null
let disposed = false
let detailTimer: number | null = null

async function refresh() {
  try {
    const status = await api.get<{
      last_scan_run_id: number | null
      confirmation_run_id: number | null
    }>('/api/v1/status')
    const ids = new Set<number>()
    if (status.last_scan_run_id) ids.add(status.last_scan_run_id)
    if (status.confirmation_run_id) ids.add(status.confirmation_run_id)
    const details: ScanDetail[] = []
    for (const id of ids) {
      details.push(await api.get<ScanDetail>(`/api/v1/scans/${id}`))
    }
    scans.value = details.sort((a, b) => b.id - a.id)
  } catch {
    // 详情拉取失败不打断日志展示
  }
}

function nearBottom(): boolean {
  const el = logBox.value
  if (!el) return true
  return el.scrollHeight - el.scrollTop - el.clientHeight <= STICK_THRESHOLD_PX
}

function scrollToEnd(): void {
  void nextTick(() => {
    if (!disposed && logBox.value) logBox.value.scrollTop = logBox.value.scrollHeight
  })
}

/** 合并一批日志（SSE 帧或 HTTP 结果通用），返回新增条数；仅在用户停在底部时自动跟随滚动。 */
function mergeLogs(entries: Iterable<LogEntry | null | undefined>): number {
  // 在 DOM 更新前测量：内容增长不改变 scrollTop，此时测得的即用户当前的停留位置；
  // 用户正在往上翻阅时不打断
  const stick = nearBottom()
  let added = 0
  for (const entry of entries) {
    if (!mergeLogEntry(logs.value, seen, entry)) continue
    added++
    const seq = entry!.seq
    if (seq > lastSeq) lastSeq = seq
  }
  if (added > 0 && stick) scrollToEnd()
  return added
}

async function fetchLogs(): Promise<void> {
  // 上一请求未返回则跳过本次（不重叠）
  if (inFlight) return
  inFlight = true
  try {
    const res = await api.get<{ entries: LogEntry[] | null; last_seq: number }>(
      `/api/v1/scans/logs?after_seq=${lastSeq}&limit=${LOG_FETCH_LIMIT}`,
    )
    if (disposed) return
    if (Array.isArray(res?.entries)) mergeLogs(res.entries)
  } catch {
    // 会话过期（api.get 已处理跳转）/网络错误：不打断展示、不刷控制台；下次轮询再试
  } finally {
    inFlight = false
  }
}

/** 扫描进行中（父组件告知，或日志尾部尚未终止）→ 日志用短间隔拉取。 */
function logStreamRunning(): boolean {
  return props.active || logStreamActive(logs.value)
}

// 串行轮询：上一次拉取结束后才排程下一次，天然不重叠；间隔在每次排程时按当前状态决定
function scheduleLogPoll(): void {
  if (disposed || pollTimer !== null) return
  pollTimer = window.setTimeout(async () => {
    pollTimer = null
    await fetchLogs()
    scheduleLogPoll()
  }, logStreamRunning() ? LOG_POLL_ACTIVE_MS : SSE_FALLBACK_POLL_MS)
}

// 详情表由 SSE 事件驱动刷新；task 事件在批量下载时很密，节流到至多每 2 秒一次
const throttledRefresh = createThrottled(refresh, 2000)
let unsubscribers: Array<() => void> = []

function stateClass(state: string): string {
  if (state === 'COMPLETE') return 'ok'
  if (state === 'FAILED') return 'bad'
  return 'warn'
}

// 「最近扫描」空状态措辞：扫描进行中（父级标记，或日志流未终止）时不说「尚无扫描记录」
const scanRunning = computed(() => props.active || logStreamActive(logs.value))
// 父组件把 active 切为 true（扫描开始）时立即拉一次，不等当前可能长达 30s 的排程
watch(
  () => props.active,
  (active) => {
    if (active) void fetchLogs()
  },
)

onMounted(() => {
  throttledRefresh.call()
  unsubscribers.push(
    // snapshot 覆盖建连与每次断线重连；scan/plan 覆盖扫描终态与计划生成；task 覆盖同步任务终态
    ...['snapshot', 'task', 'scan', 'plan'].map((type) => subscribeEvents(type, throttledRefresh.call)),
    // 实时日志帧与 HTTP 拉取结果走同一合并路径，按 seq 去重
    subscribeEvents('scan_progress', (data) => mergeLogs([data as LogEntry])),
  )
  // 挂载即经 HTTP 拉取既有日志：不依赖 SSE 连接是否存活、是否已回放
  void fetchLogs()
  scheduleLogPoll()
  // 兜底：SSE 不可用时详情最迟 30 秒收敛
  detailTimer = window.setInterval(throttledRefresh.call, SSE_FALLBACK_POLL_MS)
})
onUnmounted(() => {
  disposed = true
  if (pollTimer !== null) clearTimeout(pollTimer)
  pollTimer = null
  if (detailTimer !== null) clearInterval(detailTimer)
  detailTimer = null
  unsubscribers.forEach((u) => u())
  unsubscribers = []
  throttledRefresh.cancel()
})
</script>

<template>
  <div class="scan-details-panel">
    <!-- 实时日志：SSE 推送 + HTTP 增量拉取，按 seq 去重（保留最近 400 行） -->
    <h2 class="section">{{ t('scan.logs') }}</h2>
    <!-- 外层只负责玻璃圆角；滚动交给内层 .log-scroll，滚动条整体落在圆角带之内 -->
    <div class="glass list-wrap log-box">
      <div ref="logBox" class="log-scroll">
      <div v-if="logs.length" class="mono" style="font-size: 12px; padding: 0.6rem; line-height: 1.7">
        <div v-for="l in logs" :key="l.seq">
          <span style="color: var(--text-dim)">{{ formatLocalTime(l.time) }}</span>
          <span v-if="l.display_name" style="color: var(--text-dim)"> [{{ l.display_name }}]</span>
          · {{ l.message }}
        </div>
      </div>
      <p v-else class="notice" style="padding: 0.6rem">{{ t('scan.noLogs') }}</p>
      </div>
    </div>

    <h2 class="section">{{ t('v.scans.recent') }}</h2>
    <div v-if="scans.length" class="glass list-wrap">
      <table class="table">
        <thead><tr>
          <th>{{ t('v.th.id') }}</th><th>{{ t('v.th.state') }}</th><th>{{ t('v.scans.th.coverage') }}</th><th>{{ t('v.scans.th.pages') }}</th><th>{{ t('v.scans.th.uniqueAssets') }}</th>
          <th>{{ t('v.scans.th.duplicates') }}</th><th>{{ t('v.scans.th.terminal') }}</th><th>{{ t('v.scans.th.cloudCount') }}</th><th>{{ t('v.scans.th.manifest') }}</th><th>{{ t('v.scans.th.startedAt') }}</th>
        </tr></thead>
        <tbody>
        <tr v-for="s in scans" :key="s.id">
          <td>{{ s.id }}</td>
          <td>
            <span class="state-badge" :class="stateClass(s.state)">{{ outcome(s.state) }}</span>
            <div v-if="s.error_code" style="color: var(--bad); font-size: 11px; margin-top: 2px">{{ s.error_code }}</div>
          </td>
          <td>{{ coverageLabel(s.coverage_state) }}</td>
          <td>{{ s.page_count ?? '—' }}</td>
          <td>{{ s.observed_unique_count ?? '—' }}</td>
          <td>{{ s.duplicate_count ?? '—' }}</td>
          <td>{{ s.terminal_observed ? '✓' : '✗' }}</td>
          <td>{{ s.expected_asset_count ?? t('v.scans.unknown') }}</td>
          <td class="mono">{{ s.manifest_digest?.slice(0, 12) ?? '—' }}</td>
          <td>{{ formatLocalTime(s.started_at) }}</td>
        </tr>
        </tbody>
      </table>
    </div>
    <!-- 扫描进行中：当前扫描尚未入账（last_scan_run_id 仍为空），不能提示「尚无扫描记录」 -->
    <p v-else class="notice" style="margin-top: 0.6rem">
      {{ scanRunning ? t('v.scans.scanningNotice') : t('v.scans.empty') }}
    </p>
  </div>
</template>

<style scoped>
/* 玻璃块本身不滚动：经典（非悬浮）滚动条按矩形滚动口绘制，不会被圆角裁切，
   拇指两端会伸进右下圆角区。这里让滚动发生在内层，并给外层留出 = 圆角半径
   (22px) 的右侧内边距，滚动条整体位于圆角带以内，任何滚动位置都不压弧线。 */
.log-box {
  padding-inline-end: 1.375rem; /* 22px = .list-wrap 圆角半径 */
}
.log-scroll {
  max-height: 22rem;
  overflow-y: auto;
  /* 自定义滚动条：标准属性优先；透明轨道贴合玻璃拟态，
     拇指用 text-dim 半透明（对玻璃底 ≥3:1 对比，悬停加深） */
  --scrollbar-thumb: color-mix(in oklab, var(--text-dim) 55%, transparent);
  --scrollbar-track: transparent;
  scrollbar-color: var(--scrollbar-thumb) var(--scrollbar-track);
  scrollbar-width: thin;
}

/* 旧 WebKit/Blink 回退：不支持 scrollbar-color 时用 ::-webkit-scrollbar */
@supports not (scrollbar-color: auto) {
  .log-scroll {
    /* 重置 thin，避免其禁用 ::-webkit-scrollbar 自绘 */
    scrollbar-width: auto;
  }
  .log-scroll::-webkit-scrollbar {
    width: 8px;
  }
  .log-scroll::-webkit-scrollbar-thumb {
    background: var(--scrollbar-thumb);
    border-radius: 999px;
  }
  .log-scroll::-webkit-scrollbar-thumb:hover {
    background: var(--text-dim);
  }
  .log-scroll::-webkit-scrollbar-track {
    background: transparent;
  }
}
</style>
