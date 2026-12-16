<script setup lang="ts">
// 扫描详情与日志面板：实时日志（SSE 推送 + 环形缓冲回放）+ 最近扫描详情表。
// 供仪表盘内嵌（默认展开，无需跳转）与扫描页复用；日志与详情表都由 /api/v1/events
// SSE 事件驱动刷新（整页共享一条连接），仅保留低速兜底轮询。
import { ref, onMounted, onUnmounted, nextTick } from 'vue'
import { api } from '../api'
import { SSE_FALLBACK_POLL_MS, createThrottled, subscribeEvents } from '../events'
import { formatLocalTime } from '../format'
import { useI18n } from '../i18n'

const { t } = useI18n()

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
}

const scans = ref<ScanDetail[]>([])
const logs = ref<LogEntry[]>([])
const logBox = ref<HTMLElement | null>(null)
let lastSeq = 0
let timer: number | null = null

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

function appendLog(entry: LogEntry) {
  // 服务端「订阅先于回放」：回放与实时流的交叠部分按 seq 去重
  if (entry.seq <= lastSeq) return
  logs.value.push(entry)
  lastSeq = entry.seq
  if (logs.value.length > 400) logs.value = logs.value.slice(-400)
  void nextTick(() => {
    if (logBox.value) logBox.value.scrollTop = logBox.value.scrollHeight
  })
}

// 详情表由 SSE 事件驱动刷新；task 事件在批量下载时很密，节流到至多每 2 秒一次
const throttledRefresh = createThrottled(refresh, 2000)
let unsubscribers: Array<() => void> = []

function stateClass(state: string): string {
  if (state === 'COMPLETE') return 'ok'
  if (state === 'FAILED') return 'bad'
  return 'warn'
}

onMounted(() => {
  throttledRefresh.call()
  unsubscribers.push(
    // snapshot 覆盖建连与每次断线重连；scan/plan 覆盖扫描终态与计划生成；task 覆盖同步任务终态
    ...['snapshot', 'task', 'scan', 'plan'].map((type) => subscribeEvents(type, throttledRefresh.call)),
    // 断线重连后服务端回放最近日志，与实时流的交叠由 appendLog 按 seq 去重
    subscribeEvents('scan_progress', (data) => appendLog(data as LogEntry)),
  )
  // 兜底：SSE 不可用时最迟 30 秒收敛
  timer = window.setInterval(throttledRefresh.call, SSE_FALLBACK_POLL_MS)
})
onUnmounted(() => {
  if (timer) clearInterval(timer)
  unsubscribers.forEach((u) => u())
  unsubscribers = []
  throttledRefresh.cancel()
})
</script>

<template>
  <div class="scan-details-panel">
    <!-- 实时日志：SSE 推送 + 断线环形回放（保留最近 400 行） -->
    <h2 class="section">{{ t('scan.logs') }}</h2>
    <div ref="logBox" class="glass list-wrap log-box">
      <div v-if="logs.length" class="mono" style="font-size: 12px; padding: 0.6rem; line-height: 1.7">
        <div v-for="l in logs" :key="l.seq">
          <span style="color: var(--text-dim)">{{ formatLocalTime(l.time) }}</span>
          <span v-if="l.display_name" style="color: var(--text-dim)"> [{{ l.display_name }}]</span>
          · {{ l.message }}
        </div>
      </div>
      <p v-else class="notice" style="padding: 0.6rem">{{ t('scan.noLogs') }}</p>
    </div>

    <h2 class="section">{{ t('v.scans.recent') }}</h2>
    <div v-if="scans.length" class="glass list-wrap">
      <table class="table">
        <tr>
          <th>{{ t('v.th.id') }}</th><th>{{ t('v.th.state') }}</th><th>{{ t('v.scans.th.coverage') }}</th><th>{{ t('v.scans.th.pages') }}</th><th>{{ t('v.scans.th.uniqueAssets') }}</th>
          <th>{{ t('v.scans.th.duplicates') }}</th><th>{{ t('v.scans.th.terminal') }}</th><th>{{ t('v.scans.th.cloudCount') }}</th><th>{{ t('v.scans.th.manifest') }}</th><th>{{ t('v.scans.th.startedAt') }}</th>
        </tr>
        <tr v-for="s in scans" :key="s.id">
          <td>{{ s.id }}</td>
          <td>
            <span class="state-badge" :class="stateClass(s.state)">{{ s.state }}</span>
            <div v-if="s.error_code" style="color: var(--bad); font-size: 11px; margin-top: 2px">{{ s.error_code }}</div>
          </td>
          <td>{{ s.coverage_state ?? '—' }}</td>
          <td>{{ s.page_count ?? '—' }}</td>
          <td>{{ s.observed_unique_count ?? '—' }}</td>
          <td>{{ s.duplicate_count ?? '—' }}</td>
          <td>{{ s.terminal_observed ? '✓' : '✗' }}</td>
          <td>{{ s.expected_asset_count ?? t('v.scans.unknown') }}</td>
          <td class="mono">{{ s.manifest_digest?.slice(0, 12) ?? '—' }}</td>
          <td>{{ formatLocalTime(s.started_at) }}</td>
        </tr>
      </table>
    </div>
    <p v-else class="notice" style="margin-top: 0.6rem">{{ t('v.scans.empty') }}</p>
  </div>
</template>

<style scoped>
.log-box {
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
  .log-box {
    /* 重置 thin，避免其禁用 ::-webkit-scrollbar 自绘 */
    scrollbar-width: auto;
  }
  .log-box::-webkit-scrollbar {
    width: 8px;
  }
  .log-box::-webkit-scrollbar-thumb {
    background: var(--scrollbar-thumb);
    border-radius: 999px;
  }
  .log-box::-webkit-scrollbar-thumb:hover {
    background: var(--text-dim);
  }
  .log-box::-webkit-scrollbar-track {
    background: transparent;
  }
}
</style>
