<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import { api } from '../api'
import { d, outcome } from '../dashboardText'
import { formatLocalTime } from '../format'
import { useI18n } from '../i18n'

const props = defineProps<{ kind: 'scan' | 'backup'; revision?: number }>()
const { t, locale } = useI18n()
interface Entry {
  id: number
  at: string
  mode?: string
  state: string
  name?: string
  error?: string
  count?: number
}

const records = ref<Entry[]>([])
const cursors = ref<number[]>([])
const loading = ref(false)
const failure = ref('')
const panel = ref<HTMLElement>()
let request = 0
async function load(path: number[], scroll = false) {
  const version = ++request
  loading.value = true
  failure.value = ''
  const before = path.at(-1)
  try {
    const rows = await api.get<Entry[]>(
      '/api/v1/dashboard/history/' + props.kind + (before ? '?before=' + before : '')
    )
    if (version !== request) return
    records.value = rows
    cursors.value = path
    if (scroll) panel.value?.scrollIntoView({ block: 'start' })
  } catch (e) {
    if (version === request) failure.value = String(e)
  } finally {
    if (version === request) loading.value = false
  }
}
onMounted(() => load([]))
watch(
  () => props.revision,
  () => load([])
)
</script>

<template>
  <section
    class="glass panel activity-history"
    ref="panel"
    :aria-label="t(kind === 'scan' ? 'nav.scans' : 'nav.backups')"
  >
    <p v-if="loading" role="status">{{ d('loading') }}</p>
    <p v-if="failure" role="alert">{{ failure }}</p>
    <p v-if="!loading && !failure && !records.length">{{ d('none') }}</p>
    <ul v-if="records.length">
      <li v-for="row in records.slice(0, 20)" :key="row.id">
        <div>
          <b>{{ row.name || (row.mode ? t('v.check.' + row.mode) : '—') }}</b>
          <template v-if="row.count != null">
            · {{ d('observed') }} {{ row.count.toLocaleString(locale) }}</template
          >
          <div class="stamp">{{ formatLocalTime(row.at) }} · #{{ row.id }}</div>
        </div>
        <span :class="{ problem: row.error }">{{ outcome(row.state) }} {{ row.error }}</span>
      </li>
    </ul>
    <div class="actions" v-if="cursors.length || records.length > 20">
      <button class="btn" :disabled="loading || !cursors.length" @click="load(cursors.slice(0, -1), true)">
        {{ t('v.cleanup.prev') }}
      </button>
      <button
        class="btn"
        :disabled="loading || records.length <= 20"
        @click="load([...cursors, records[19].id], true)"
      >
        {{ t('v.cleanup.next') }}
      </button>
    </div>
  </section>
</template>

<style scoped>
.activity-history {
  margin-top: 1rem;
  scroll-margin-top: 100px;
  font-size: 0.88rem;
}
ul {
  padding: 0;
}
li {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 12px 0;
  flex-wrap: wrap;
  overflow-wrap: anywhere;
}
li + li {
  border-top: 1px solid var(--track);
}
.stamp {
  color: var(--text-dim);
  font-size: 0.8rem;
  font-variant-numeric: tabular-nums;
}
.problem {
  color: var(--bad);
}
.actions {
  margin-top: 1rem;
  flex-wrap: wrap;
}
</style>
