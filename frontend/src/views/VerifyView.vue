<script setup lang="ts">
import { ref } from 'vue'
import { api } from '../api'
import { useI18n } from '../i18n'
import Icon from '../components/Icon.vue'

const { t } = useI18n()

const report = ref<Record<string, unknown> | null>(null)
const running = ref(false)
const error = ref('')

async function runScrub() {
  running.value = true
  error.value = ''
  try {
    report.value = await api.post('/api/v1/verifications')
  } catch (e: any) {
    error.value = e.message
  } finally {
    running.value = false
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
</script>

<template>
  <h1>{{ t('v.verify.title') }}</h1>
  <div class="page-sub">{{ t('v.verify.subtitle') }}</div>
  <div v-if="error" class="error-box" style="margin-top: 1rem">{{ error }}</div>

  <div class="actions" style="margin: 1.1rem 0">
    <button class="btn primary" @click="runScrub" :disabled="running">
      <Icon name="verify" :size="15" /> {{ running ? t('v.verify.verifying') : t('v.verify.verifyNow') }}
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
