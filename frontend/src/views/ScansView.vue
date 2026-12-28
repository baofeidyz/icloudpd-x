<script setup lang="ts">
import { ref, onMounted, onUnmounted } from 'vue'
import { api } from '../api'
import { useI18n } from '../i18n'
import Icon from '../components/Icon.vue'
import ActivityHistory from '../components/ActivityHistory.vue'
import ScanDetailsPanel from '../components/ScanDetailsPanel.vue'
import { formatLocalTime } from '../format'
import { accountLabel, selectedAccountId, sharedLibraryLabel } from '../accountStore'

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
type Fallback = {reason:string;kind:string;count:number;at:string}
// 没有建立起基线的库没有时间和模式，只有回退原因。
type Checkpoint = {account_id:number;library:string;checked_at:string|null;full_at:string|null;mode:string|null;changes:number;fallback?:Fallback|null}
// 回退原因由后端归类；未知类别退回通用文案，原文放在 title 里。
const WHY = ['token','zone','records','volume','malformed','unreadable']
const whyLabel = (kind:string) => t('v.check.why.' + (WHY.includes(kind) ? kind : 'unreadable'))
const checkpoints = ref<Checkpoint[]>([])
const mode = ref('auto')
const scanning = ref(false)
// 实时进度（日志与最近扫描详情由 ScanDetailsPanel 自行轮询）
const progress = ref<ScanProgressEntry[]>([])
const scanActive = ref(false)
const historyRevision = ref(0)
let timer: number | null = null

async function refresh() {
  try {
    const status = await api.get<{
      scan_in_progress: boolean
      library_checkpoints?: Checkpoint[]
      scan_progress?: ScanProgressEntry[]
    }>('/api/v1/status')
    checkpoints.value = status.library_checkpoints ?? []
    if (scanActive.value && !status.scan_in_progress) historyRevision.value++
    scanActive.value = status.scan_in_progress
    progress.value = status.scan_progress ?? []
  } catch (e: any) {
    error.value = e.message
  }
}

async function startScan() {
  scanning.value = true
  try {
    await api.post('/api/v1/scans', { account_id: selectedAccountId.value ?? undefined, mode: mode.value })
    historyRevision.value++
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
    <select v-model="mode" class="btn" :aria-label="t('v.scans.title')">
      <option v-for="k in ['auto','full','incremental']" :key="k" :value="k">{{ t('v.check.' + (k === 'full' ? 'fullScan' : k)) }}</option>
    </select>
    <button class="btn primary" @click="startScan" :disabled="scanning || scanActive">
      <Icon name="scan" :size="15" /> {{ scanning || scanActive ? t('v.scans.scanning') : t('v.scans.scanNow') }}
    </button>
  </div>
  <ActivityHistory kind="scan" :revision="historyRevision" />
  <div class="glass panel" v-for="c in checkpoints.filter(x => selectedAccountId == null || x.account_id === selectedAccountId)" :key="c.account_id + c.library">
    <b>{{ t('auth.accountNo', {id:c.account_id}) }} · {{ sharedLibraryLabel(c.library.replace('shared-lib:', ''), t) }}</b>
    <template v-if="c.full_at">
      <p>{{ t('v.check.fullScan') }} · {{ formatLocalTime(c.full_at) }}</p>
      <p v-if="c.mode === 'incremental'">{{ t('v.check.incremental') }} · {{ formatLocalTime(c.checked_at) }} · {{ t('v.check.changes') }} {{ c.changes }}</p>
    </template>
    <p v-else :data-testid="'nobaseline-' + c.account_id + '-' + c.library">{{ t('v.check.noBaseline') }}</p>
    <p v-if="c.fallback" :title="c.fallback.reason" :data-testid="'fallback-' + c.account_id + '-' + c.library">
      {{ t('v.check.fallback', {why: whyLabel(c.fallback.kind), n: c.fallback.count, when: formatLocalTime(c.fallback.at)}) }}
    </p>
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
        <span style="min-width: 10rem">{{ accountLabel(p, t) }}</span>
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

