<script setup lang="ts">
// 校验报告页：校验在后台执行，状态与最近结果存于后端——
// 切换页面/重进本页数据不丢（不再只存组件内存）。
// 按钮名称与仪表盘统一为「重新校验」；本机没有可校验文件时禁用并说明原因。
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { api } from '../api'
import { formatLocalTime } from '../format'
import { useI18n } from '../i18n'
import Icon from '../components/Icon.vue'
import { hasVerifiableFiles, type StatusLike } from '../statusRules'

const { t } = useI18n()

interface Report {
  checked?: number
  corrupt?: number
  missing?: number
  repair_tasks?: number
  finished_at?: string
}

const report = ref<Report | null>(null)
const running = ref(false)
const starting = ref(false)
const error = ref('')
const status = ref<StatusLike | null>(null)
let pollTimer: number | null = null

// 与仪表盘同一判定：本机一个文件都没有时没有可校验对象
const canVerify = computed(() => hasVerifiableFiles(status.value))
const lastRunAt = computed(() => (report.value?.finished_at ? formatLocalTime(report.value.finished_at) : ''))

async function loadStatus() {
  try {
    const s = await api.get<{ running: boolean; report: Report | null }>('/api/v1/verifications')
    running.value = s.running
    if (s.report) report.value = s.report
    if (s.running) startPolling()
    else stopPolling()
  } catch {
    /* 状态读取失败静默（页面其余部分可用） */
  }
  try {
    status.value = await api.get<StatusLike>('/api/v1/status')
  } catch {
    /* 读取失败按"不可校验"处理，按钮禁用 */
  }
}

function startPolling() {
  if (pollTimer !== null) return
  pollTimer = window.setInterval(async () => {
    try {
      const s = await api.get<{ running: boolean; report: Report | null }>('/api/v1/verifications')
      running.value = s.running
      if (s.report) report.value = s.report
      if (!s.running) stopPolling()
    } catch {
      /* 轮询错误忽略 */
    }
  }, 2000)
}

function stopPolling() {
  if (pollTimer !== null) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

async function runVerify() {
  starting.value = true
  error.value = ''
  try {
    const r = await api.post<{ status: string; report?: Report | null }>('/api/v1/verifications')
    if (r.report) report.value = r.report
    // 后端返回 {status: 'scheduled'|'running', checked, ...}：running 状态表示
    // 校验已在进行中（重入幂等返回），同样要置位并启动轮询
    if (r.status === 'scheduled' || r.status === 'running') {
      running.value = true
      startPolling()
    }
  } catch (e: any) {
    error.value = e.message
  } finally {
    starting.value = false
  }
}

async function exportJson() {
  const s = await api.get('/api/v1/status')
  const blob = new Blob([JSON.stringify(s, null, 2)], { type: 'application/json' })
  const a = document.createElement('a')
  a.href = URL.createObjectURL(blob)
  a.download = `iCloudPD-X-report-${new Date().toISOString().slice(0, 10)}.json`
  a.click()
  URL.revokeObjectURL(a.href)
}

onMounted(loadStatus)
onUnmounted(stopPolling)
</script>

<template>
  <h1>{{ t('v.verify.title') }}</h1>
  <div class="page-sub">{{ t('v.verify.subtitle') }}</div>
  <div v-if="error" class="error-box" style="margin-top: 1rem">{{ error }}</div>

  <div class="actions" style="margin: 1.1rem 0">
    <button
      type="button"
      class="btn primary"
      :disabled="running || starting || !canVerify"
      :title="canVerify || running ? undefined : t('dash.reverifyNoneHint')"
      @click="runVerify"
    >
      <Icon name="verify" :size="15" />
      {{ running || starting ? t('v.verify.verifying') : t('v.verify.verifyNow') }}
    </button>
    <button type="button" class="btn" @click="exportJson">{{ t('v.verify.exportJson') }}</button>
  </div>

  <!-- 空态 / 上次校验信息：未跑过、进行中、已有结果三种状态都明确可见 -->
  <div v-if="running" class="notice" role="status">{{ t('v.verify.running') }}</div>
  <div v-else-if="!report" class="empty-state" style="margin-top: 0.6rem">
    <b>{{ t('v.verify.neverRunTitle') }}</b>
    <span>{{ t('v.verify.neverRun') }}</span>
  </div>

  <p class="notice" style="margin-top: 1rem">
    {{ t('v.verify.notice') }}
  </p>

  <template v-if="report">
    <h2 class="section">
      {{ t('v.verify.reportTitle') }}
      <span v-if="lastRunAt" style="font-weight: 400">· {{ t('v.verify.lastRun', { time: lastRunAt }) }}</span>
    </h2>
    <div class="glass panel">
      <div style="display: flex; flex-direction: column; gap: 0.6rem; font-size: 0.85rem">
        <div style="display: flex"><span style="color: var(--text-dim)">{{ t('v.verify.checked') }}</span><span style="margin-left: auto">{{ report.checked }}</span></div>
        <div style="display: flex"><span style="color: var(--text-dim)">{{ t('v.verify.corrupt') }}</span><span style="margin-left: auto">{{ report.corrupt }}{{ t('v.verify.corruptSuffix') }}</span></div>
        <div style="display: flex"><span style="color: var(--text-dim)">{{ t('v.verify.missing') }}</span><span style="margin-left: auto">{{ report.missing }}</span></div>
        <div style="display: flex"><span style="color: var(--text-dim)">{{ t('v.verify.repairTasks') }}</span><span style="margin-left: auto">{{ report.repair_tasks }}</span></div>
      </div>
    </div>
  </template>
</template>
