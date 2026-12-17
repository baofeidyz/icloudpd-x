<script setup lang="ts">
// 校验报告页：校验在后台执行，状态与最近结果存于后端——
// 切换页面/重进本页数据不丢（不再只存组件内存）。
import { ref, onMounted, onUnmounted } from 'vue'
import { api } from '../api'
import { useI18n } from '../i18n'
import Icon from '../components/Icon.vue'

const { t } = useI18n()

const report = ref<Record<string, any> | null>(null)
const running = ref(false)
const starting = ref(false)
const error = ref('')
let pollTimer: number | null = null

async function loadStatus() {
  try {
    const s = await api.get<{ running: boolean; report: Record<string, any> | null }>('/api/v1/verifications')
    running.value = s.running
    if (s.report) report.value = s.report
    if (s.running) startPolling()
    else stopPolling()
  } catch {
    /* 状态读取失败静默（页面其余部分可用） */
  }
}

function startPolling() {
  if (pollTimer !== null) return
  pollTimer = window.setInterval(async () => {
    try {
      const s = await api.get<{ running: boolean; report: Record<string, any> | null }>('/api/v1/verifications')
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

async function runScrub() {
  starting.value = true
  error.value = ''
  try {
    const r = await api.post<{ status: string; report?: Record<string, any> | null }>('/api/v1/verifications')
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
  const status = await api.get('/api/v1/status')
  const blob = new Blob([JSON.stringify(status, null, 2)], { type: 'application/json' })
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
    <button class="btn primary" @click="runScrub" :disabled="running || starting">
      <Icon name="verify" :size="15" />
      {{ running ? t('v.verify.verifying') : starting ? t('v.verify.verifying') : t('v.verify.verifyNow') }}
    </button>
    <button class="btn" @click="exportJson">{{ t('v.verify.exportJson') }}</button>
  </div>

  <p class="notice">
    {{ t('v.verify.notice') }}
  </p>

  <div v-if="report" class="glass panel" style="margin-top: 1rem">
    <div style="display: flex; flex-direction: column; gap: 0.6rem; font-size: 0.85rem">
      <div style="display: flex"><span style="color: var(--text-dim)">{{ t('v.verify.checked') }}</span><span style="margin-left: auto">{{ report.checked }}</span></div>
      <div style="display: flex"><span style="color: var(--text-dim)">{{ t('v.verify.corrupt') }}</span><span style="margin-left: auto">{{ report.corrupt }}{{ t('v.verify.corruptSuffix') }}</span></div>
      <div style="display: flex"><span style="color: var(--text-dim)">{{ t('v.verify.missing') }}</span><span style="margin-left: auto">{{ report.missing }}</span></div>
      <div style="display: flex"><span style="color: var(--text-dim)">{{ t('v.verify.repairTasks') }}</span><span style="margin-left: auto">{{ report.repair_tasks }}</span></div>
    </div>
  </div>
</template>
