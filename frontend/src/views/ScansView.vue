<script setup lang="ts">
import { ref, onMounted, onUnmounted } from 'vue'
import { api } from '../api'
import { useI18n } from '../i18n'
import Icon from '../components/Icon.vue'
import ScanDetailsPanel from '../components/ScanDetailsPanel.vue'
import { selectedAccountId } from '../accountStore'

const { t } = useI18n()

interface ScanProgressEntry {
  account_id: number
  display_name: string | null
  scan_run_id: number
  phase: string
  state: string | null
  pages_done: number
  observed_unique: number
  expected_total: number | null
  problem_count: number
}

const error = ref('')
const scanning = ref(false)
// 实时进度（日志与最近扫描详情由 ScanDetailsPanel 自行轮询）
const progress = ref<ScanProgressEntry[]>([])
const scanActive = ref(false)
let timer: number | null = null

async function refresh() {
  try {
    const status = await api.get<{
      scan_in_progress: boolean
      scan_progress?: ScanProgressEntry[]
    }>('/api/v1/status')
    scanActive.value = status.scan_in_progress
    progress.value = status.scan_progress ?? []
  } catch (e: any) {
    error.value = e.message
  }
}

async function startScan() {
  scanning.value = true
  try {
    await api.post('/api/v1/scans', selectedAccountId != null ? { account_id: selectedAccountId } : {})
    await refresh()
  } catch (e: any) {
    error.value = e.message
  } finally {
    scanning.value = false
  }
}

function phaseClass(phase: string): string {
  if (phase === 'done') return 'ok'
  return 'run'
}

onMounted(() => {
  void refresh()
  timer = window.setInterval(refresh, 2000)
})
onUnmounted(() => {
  if (timer) clearInterval(timer)
})
</script>

<template>
  <h1>{{ t('v.scans.title') }}</h1>
  <div class="page-sub">{{ t('v.scans.subtitle') }}</div>
  <div v-if="error" class="error-box" style="margin-top: 1rem">{{ error }}</div>

  <div class="actions" style="margin: 1.1rem 0">
    <button class="btn primary" @click="startScan" :disabled="scanning || scanActive">
      <Icon name="scan" :size="15" /> {{ scanning || scanActive ? t('v.scans.scanning') : t('v.scans.scanNow') }}
    </button>
  </div>

  <!-- 实时进度：逐账号展示页数/观察计数/云端计数 -->
  <template v-if="progress.length">
    <h2 class="section">{{ t('scan.progressTitle') }}</h2>
    <div class="glass panel">
      <div
        v-for="p in progress"
        :key="p.account_id"
        style="display: flex; align-items: center; gap: 0.8rem; padding: 0.4rem 0; flex-wrap: wrap; font-size: 0.88rem"
      >
        <span style="min-width: 10rem">{{ p.display_name || t('auth.unnamedAccount') }}</span>
        <span class="state-badge" :class="phaseClass(p.phase)">{{ t(`scan.phase.${p.phase}`) }}</span>
        <span style="margin-left: auto; color: var(--text-dim)">
          {{ t('scan.pagesDone', { n: p.pages_done }) }}
          · {{ t('scan.observedN', { n: p.observed_unique }) }}
          <span class="hint-icon" :title="t('scan.itemsHint')" aria-label="items" role="img">
            <Icon name="info" :size="13" />
          </span>
          <template v-if="p.expected_total != null">
            · {{ t('scan.expectedN', { n: p.expected_total }) }}
          </template>
          <template v-if="p.problem_count > 0">
            · <span style="color: var(--warn)">{{ t('scan.problemsN', { n: p.problem_count }) }}</span>
          </template>
        </span>
      </div>
    </div>
  </template>

  <!-- 实时日志 + 最近扫描详情：与仪表盘共用同一面板组件 -->
  <ScanDetailsPanel />
</template>

