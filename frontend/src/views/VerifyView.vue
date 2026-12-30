<script setup lang="ts">
import LoadingRows from '../components/LoadingRows.vue'
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { selectedAccountId } from '../accountStore'
import { api } from '../api'
import { fmtBytes } from '../bytes'
import { formatLocalTime } from '../format'
import { useI18n } from '../i18n'
import { d } from '../dashboardText'
import Icon from '../components/Icon.vue'

interface Report {
  run_id: number
  mode: string
  state: string
  source: string
  started_at: string
  finished_at?: string
  total: number
  checked: number
  hashed: number
  hashed_bytes: number
  skipped: number
  promoted: number
  issues: number
  repair_tasks: number
  levels: Record<string, number>
  details_expired?: boolean
  account_id: number | null
}
interface Finding {
  id: number
  path: string
  kind: string
  quarantine?: string
  account_id: number
  repair_state?: string
  task_id?: number
}
const { t } = useI18n()
const base = '/api/v1/verifications'
const mode = ref('full')
const active = ref<Report | null>(null)
const selected = ref<Report | null>(null)
// Only levels that exist today are shown; a report saved by an older version may name another.
const LEVELS = ['UNVERIFIED', 'SIZE_MATCH', 'TRANSFER_VERIFIED', 'CORRUPT']
const initializing = ref(true)
const history = ref<Report[]>([])
const findings = ref<Finding[]>([])
const error = ref('')
const busy = ref(false)
const kind = ref('')
const offset = ref(0)
const historyOffset = ref(0)
const kinds = ['missing', 'corrupt', 'offline', 'changed', 'read_error', 'quarantine_failed']
const seconds = (r: Report) => Math.max(0, Math.floor(((r.finished_at ? Date.parse(r.finished_at) : Date.now()) - Date.parse(r.started_at)) / 1000))
const stats = computed(() => {
  const r = selected.value
  return r ? [
    [t('v.verify.checked'), r.checked + ' / ' + r.total],
    [t('v.check.hashed'), r.hashed + ' · ' + fmtBytes(r.hashed_bytes)],
    [t('v.check.skipped'), r.skipped], [t('v.check.promoted'), r.promoted],
    [t('v.check.issues'), r.issues], [t('v.verify.repairTasks'), r.repair_tasks],
  ] : []
})
let timer: number | undefined
let disposed = false
let requestId = 0
function scope(row: Report) {
  return row.account_id == null ? t('auth.allAccounts') : t('auth.accountNo', { id: row.account_id })
}
function filteredQuery(params: Record<string, string>) {
  const query = new URLSearchParams(params)
  if (kind.value) query.set('kind', kind.value)
  if (selectedAccountId.value != null) query.set('account_id', String(selectedAccountId.value))
  return query
}
async function details() {
  const id = ++requestId
  findings.value = []
  if (!selected.value?.issues || selected.value.details_expired) return
  const query = filteredQuery({ offset: String(offset.value), limit: '50' })
  try {
    const rows = await api.get<Finding[]>(base + '/' + selected.value.run_id + '/findings?' + query)
    if (id === requestId) findings.value = rows
  } catch (e: any) { error.value = e.message }
}
function choose(row: Report | null) {
  selected.value = row
  offset.value = 0
  kind.value = ''
  void details()
}
async function loadHistory() {
  history.value = await api.get<Report[]>(base + '/history?offset=' + historyOffset.value)
}
async function refresh(initial = false) {
  window.clearTimeout(timer)
  try {
    const s = await api.get<{running: boolean; active_run: Report | null; report: Report | null}>(base)
    const previous = active.value
    active.value = s.running ? s.active_run : null
    if (initial || !s.running) {
      await loadHistory()
      if (initial || previous?.source !== 'index') choose(s.report)
    }
    error.value = ''
    if (s.running && !disposed) timer = window.setTimeout(refresh, 1500)
  } catch (e: any) {
    error.value = e.message
    if (!disposed) timer = window.setTimeout(() => refresh(true), 5000)
  } finally {
    initializing.value = false
  }
}
async function start() {
  busy.value = true
  error.value = ''
  try {
    await api.post(base, { mode: mode.value, account_id: selectedAccountId.value })
    historyOffset.value = 0
    await refresh(true)
  } catch (e: any) { error.value = e.message }
  finally { busy.value = false }
}
watch([kind, selectedAccountId], () => { offset.value = 0; void details() })
const historyHeading = ref<HTMLElement>()
onMounted(async () => {
  await refresh(true)
  await nextTick()
  if (window.location.hash === '#history') historyHeading.value?.scrollIntoView({ block: 'start' })
})
onUnmounted(() => { disposed = true; window.clearTimeout(timer) })
</script>

<template>
  <h1>{{ t('v.verify.title') }}</h1>
  <div class="page-sub">{{ t('v.verify.subtitle') }}</div>
  <div v-if="error" class="error-box" role="alert">{{ error }}</div>
  <div class="actions controls">
    <select v-model="mode" class="btn" :aria-label="t('v.verify.title')" :disabled="!!active">
      <option value="full">{{ t('v.check.full') }}</option>
      <option value="fast">{{ t('v.check.fast') }}</option>
    </select>
    <button class="btn primary" :disabled="busy || !!active" @click="start">
      <Icon name="verify" :size="15" />{{ t(active ? 'v.verify.verifying' : 'v.verify.verifyNow') }}
    </button>
  </div>
  <section v-if="active" class="glass panel" role="status">
    #{{ active.run_id }} · {{ scope(active) }} · {{ t('v.check.' + active.mode) }} · {{ active.checked }} / {{ active.total }} · {{ fmtBytes(active.hashed_bytes) }} · {{ seconds(active) }} s
    <progress :value="active.checked" :max="active.total || 1" />
  </section>
  <div v-if="!initializing && !error && !selected && !active" class="empty-state">{{ t('v.verify.neverRunTitle') }}</div>
  <template v-if="selected">
    <h2 class="section">#{{ selected.run_id }} · {{ t('v.check.' + selected.state) }} · {{ t('v.check.' + selected.mode) }}</h2>
    <div class="glass panel">
      <div class="stamp">{{ formatLocalTime(selected.started_at) }} · {{ seconds(selected) }} s · {{ t('v.check.' + selected.source) }}
        <span> · {{ scope(selected) }}</span>
      </div>
      <div class="metrics">
        <div v-for="([label, value], i) in stats" :key="i">
          <small>{{ label }}</small><strong :class="{ problem: i === 4 && selected.issues }">{{ value }}</strong>
        </div>
      </div>
      <div class="levels">
        <span v-for="key in LEVELS.filter(k => k in (selected?.levels ?? {}))" :key="key" :data-testid="'level-' + key">{{ t('v.check.' + key) }} · {{ selected.levels[key] }}</span>
      </div>
      <div class="actions">
        <a v-for="fmt in ['json','csv']" :key="fmt" class="btn" :href="base + '/' + selected.run_id + '/export?' + filteredQuery({ format: fmt })" download>{{ fmt.toUpperCase() }} ↓</a>
      </div>
    </div>
    <div v-if="selected.details_expired" class="notice">{{ t('v.check.expired') }}</div>
    <template v-else-if="selected.issues">
      <h2 class="section">{{ t('v.check.issues') }} · {{ selectedAccountId == null ? t('auth.allAccounts') : t('auth.accountNo', { id: selectedAccountId }) }}</h2>
      <div class="glass panel">
        <select v-model="kind" class="btn" :aria-label="t('v.check.issues')">
          <option value="">{{ t('v.check.all') }}</option>
          <option v-for="k in kinds" :key="k" :value="k">{{ t('v.check.' + k) }}</option>
        </select>
        <div class="row" v-for="item in findings" :key="item.id">
          <span class="problem">{{ t('v.check.' + item.kind) }}</span>
          <span>{{ item.path }} <small v-if="item.quarantine">→ {{ item.quarantine }}</small></span>
          <span>{{ t('auth.accountNo', {id:item.account_id}) }} <small v-if="item.task_id">#{{ item.task_id }} {{ item.repair_state }}</small></span>
        </div>
        <div class="actions controls">
          <button class="btn" :disabled="!offset" @click="offset -= 50; details()">{{ t('v.cleanup.prev') }}</button>
          <button class="btn" :disabled="findings.length < 50" @click="offset += 50; details()">{{ t('v.cleanup.next') }}</button>
        </div>
      </div>
    </template>
  </template>
  <h2 id="history" ref="historyHeading" class="section" style="scroll-margin-top:100px">{{ t('v.check.history') }}</h2>
  <LoadingRows v-if="initializing" />
  <p v-else-if="!history.length && !historyOffset && !error">{{ d('none') }}</p>
  <div v-if="history.length || historyOffset" class="glass list-wrap">
    <button v-for="r in history" :key="r.run_id" class="row" :class="{chosen: r.run_id === selected?.run_id}" :disabled="r.state === 'RUNNING'" @click="choose(r)">
      <span>#{{ r.run_id }} · {{ scope(r) }} · {{ formatLocalTime(r.started_at) }}</span>
      <span>{{ t('v.check.' + r.source) }} · {{ t('v.check.' + r.state) }} · {{ seconds(r) }} s</span>
      <span :class="{problem:r.issues}">{{ t('v.check.issues') }} {{ r.issues }}</span>
    </button>
    <div v-if="historyOffset || history.length >= 20" class="actions controls" style="padding-inline: var(--row-inset)">
      <button class="btn" :disabled="!historyOffset" @click="historyOffset -= 20; loadHistory()">{{ t('v.cleanup.prev') }}</button>
      <button class="btn" :disabled="history.length < 20" @click="historyOffset += 20; loadHistory()">{{ t('v.cleanup.next') }}</button>
    </div>
  </div>
</template>

<style scoped>
.controls { margin: 1rem 0; flex-wrap: wrap }
progress { width:100%; accent-color:var(--accent); display:block; margin-top:.65rem }
.metrics { display:grid; gap:1rem; grid-template-columns:repeat(auto-fit,minmax(155px,1fr)); margin:1.25rem 0 }
strong,small { display:block }
strong { font-size:1.08rem; margin-top:.3rem; font-variant-numeric:tabular-nums }
small,.stamp { color:var(--text-dim); font-size:.82rem }
.levels { display:flex; gap:.6rem 1rem; flex-wrap:wrap; font-size:.8rem; padding:1rem 0; border-top:1px solid var(--track) }
.problem { color:var(--bad) }
.row { width:100%; display:flex; gap:1rem; justify-content:space-between; align-items:center; text-align:left; min-height:var(--row-height); padding:3px var(--row-inset); font:inherit; font-size:.83rem; color:inherit; border:0; border-bottom:1px solid var(--track); background:none; border-radius:14px; overflow-wrap:anywhere }
/* History entries are pills, not a divided list: no rule between them, room around each. */
button.row { cursor:pointer; border-bottom:0 }
button.row + button.row { border-top:1px solid var(--track) }
button.row:disabled { cursor:default }
button.row:hover:not(:disabled),.chosen { background:var(--run-bg); color:var(--accent) }
@media (max-width:600px) { .metrics { grid-template-columns:1fr 1fr } .row { flex-wrap:wrap; gap:2px .5rem; justify-content:start; font-size:.76rem } button.row span:first-child { flex-basis:100% } }
</style>
