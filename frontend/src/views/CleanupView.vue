<script setup lang="ts">
import { computed, nextTick, onUnmounted, ref, watch } from 'vue'
import { accountLabel, accounts, selectedAccountId } from '../accountStore'
import { api, ApiError } from '../api'
import { fmtBytes } from '../bytes'
import Icon from '../components/Icon.vue'
import { useI18n } from '../i18n'

interface Part {
  filename: string
  size_bytes: number | null
  role: string
}
interface Item extends Part {
  scan_id: number
  asset_id: number
  resource_id: number
  scope: string
  local_preview: boolean
  backed_up: boolean
  can_delete: boolean
  components: Part[]
}
interface Inventory {
  phrase: string
  total: number
  items: Item[]
}

const { t, locale } = useI18n()
const account = computed(() => accounts.value.length === 1
  ? accounts.value[0]
  : accounts.value.find(a => a.account_id === selectedAccountId.value))
const accountId = computed(() => account.value?.account_id)
const endpoint = '/api/v1/cleanup'
const pageSize = 50
const page = ref(1)
const order = ref<'asc' | 'desc'>('desc')
const minBytes = ref(0)
const query = ref('')
const inventory = ref<Inventory>()
const pages = computed(() => Math.max(1, Math.ceil((inventory.value?.total ?? 0) / pageSize)))
const loading = ref(false)
const failed = ref(false)
const success = ref('')
const dialog = ref<HTMLDialogElement>()
const target = ref<Item>()
const confirmation = ref('')
const submitting = ref(false)
const problem = ref('')
const size = (n: number | null) => n == null ? t('v.scans.unknown') : fmtBytes(n)
const eligible = (item: Item) =>
  item.can_delete && item.backed_up && item.components.length > 0 &&
  ['personal', 'shared_library'].includes(item.scope) && !!inventory.value?.phrase
const confirmed = computed(() => !problem.value && !submitting.value && target.value &&
  eligible(target.value) && confirmation.value === inventory.value?.phrase)

let revision = 0
let timer: number | undefined

const viewer = ref<HTMLDialogElement>()
const preview = ref<{ name: string, url: string, video: boolean }>()
const variants = ref<string[]>([])
const previewFailed = computed(() => variants.value.length === 0)
const mediaUrl = computed(() => preview.value?.url + '&variant=' + variants.value[0])

function nextVersion() {
  variants.value.shift()
}

function showPreview(item: Item) {
  if (!accountId.value) return
  const params = new URLSearchParams({
    account_id: String(accountId.value), scan_id: String(item.scan_id),
    asset_id: String(item.asset_id), resource_id: String(item.resource_id),
  })
  variants.value = item.local_preview ? ['local', 'rendition', 'original'] : ['rendition', 'original']
  preview.value = {
    name: item.filename, url: `${endpoint}/preview?${params}`,
    video: ['original_video', 'edited_video', 'live_motion'].includes(item.role) || /\.(mov|mp4|m4v|webm)$/i.test(item.filename),
  }
  viewer.value?.showModal()
}

function closePreview() {
  viewer.value?.close()
  preview.value = undefined
}

function close() {
  closePreview()
  dialog.value?.close()
  target.value = undefined
  confirmation.value = ''
  problem.value = ''
}

async function review(item: Item) {
  if (!eligible(item) || submitting.value || !dialog.value) return
  success.value = ''
  target.value = item
  await nextTick()
  if (target.value === item) dialog.value?.showModal()
}

async function load(p = 1) {
  clearTimeout(timer)
  const request = ++revision
  const id = accountId.value
  page.value = p
  inventory.value = undefined
  failed.value = false
  loading.value = id != null
  if (id == null) return
  const params = new URLSearchParams({
    account_id: String(id), locale: locale.value, page: String(p), page_size: String(pageSize),
    order: order.value, q: query.value.trim(), min_bytes: String(minBytes.value),
  })
  try {
    const result = await api.get<Inventory>(endpoint + '?' + params)
    if (request !== revision) return
    const lastPage = Math.max(1, Math.ceil(result.total / pageSize))
    if (p > lastPage) return load(lastPage)
    inventory.value = result
  } catch {
    if (request === revision) failed.value = true
  } finally {
    if (request === revision) loading.value = false
  }
}

watch([accountId, locale], () => {
  close()
  success.value = ''
  void load()
}, { immediate: true })
watch([order, minBytes], () => void load())
watch(query, () => {
  clearTimeout(timer)
  revision++
  inventory.value = undefined
  loading.value = true
  timer = window.setTimeout(() => void load(), 300)
})
onUnmounted(() => {
  revision++
  clearTimeout(timer)
})

async function remove() {
  const item = target.value
  if (!item || !accountId.value || !confirmed.value || !dialog.value?.open) return
  const request = revision
  submitting.value = true
  try {
    const result = await api.postOnce<{ status: string }>(endpoint, {
      account_id: accountId.value, locale: locale.value, scan_id: item.scan_id,
      asset_id: item.asset_id, resource_id: item.resource_id, confirmation: confirmation.value,
    })
    if (request !== revision) return
    if (result?.status !== 'moved') throw new Error()
    close()
    success.value = item.filename
    void load(page.value)
  } catch (e) {
    if (request !== revision) return
    const messages: Record<string, string> = {
      BACKUP_REQUIRED: 'guard', STALE_SNAPSHOT: 'stale', CLEANUP_UNAVAILABLE: 'unavailable',
      CONFIRMATION_REQUIRED: 'unavailable',
    }
    problem.value = e instanceof ApiError ? messages[e.code] ?? 'uncertain' : 'uncertain'
    confirmation.value = ''
  } finally {
    submitting.value = false
  }
}

function dismiss() {
  if (submitting.value) return
  if (problem.value) void load(page.value)
  close()
}
</script>

<template>
  <h1>{{ t('nav.cleanup') }}</h1>
  <p class="page-sub">{{ t('v.cleanup.intro') }}</p>
  <p v-if="!account" class="notice">{{ t('v.cleanup.select') }}</p>
  <template v-else>
    <p class="notice safety"><Icon name="verify" />{{ t('v.cleanup.guard') }}</p>
    <div class="actions filters">
      <input v-model="query" class="input" type="search" maxlength="128"
        :aria-label="t('v.cleanup.query')" :placeholder="t('v.cleanup.query')" />
      <select v-model="minBytes" class="input" :aria-label="t('v.cleanup.all')">
        <option :value="0">{{ t('v.cleanup.all') }}</option>
        <option v-for="n in [10, 100, 500, 1024, 5120]" :key="n" :value="n * 2 ** 20">
          ≥ {{ fmtBytes(n * 2 ** 20) }}
        </option>
      </select>
      <button class="btn" @click="order = order === 'desc' ? 'asc' : 'desc'">
        {{ order === 'desc' ? '↓' : '↑' }} {{ t('v.cleanup.' + order) }}
      </button>
      <button class="btn" :disabled="loading" @click="load(page)">
        <Icon name="scan" :size="15" />{{ t('v.cleanup.refresh') }}
      </button>
    </div>
    <p v-if="success" role="status" class="notice success">{{ success }} · {{ t('v.cleanup.done') }}</p>
    <p v-if="loading" class="notice" role="status">{{ t('v.wh.loading') }}</p>
    <p v-else-if="failed" role="alert" class="notice ops-bad">{{ t('v.cleanup.failed') }}</p>
    <template v-else-if="inventory">
      <p v-if="!inventory.total" class="notice">{{ t('v.cleanup.empty') }}</p>
      <template v-else>
        <div class="summary">
          <strong>{{ t('v.cleanup.total', { n: inventory.total.toLocaleString(locale) }) }}</strong>
          <span>{{ page }} / {{ pages }}</span>
        </div>
        <ul class="glass list-wrap files">
          <li v-for="item in inventory.items" :key="[item.scan_id, item.asset_id, item.resource_id].join('-')">
            <div class="name">
              <button class="preview-link" @click="showPreview(item)">
                <bdi>{{ item.filename }}</bdi>
              </button>
              <div class="meta">
                {{ item.scope === 'shared_library' ? t('scope.sharedLibs') : t('scope.personal') }}
                · #{{ item.scan_id }}/{{ item.asset_id }}
              </div>
              <details v-if="item.components.length > 1">
                <summary>{{ t('v.cleanup.related', { n: item.components.length }) }}</summary>
                <div v-for="(part, i) in item.components" :key="i">
                  <bdi>{{ part.filename }}</bdi> · {{ size(part.size_bytes) }}
                </div>
              </details>
            </div>
            <strong class="size">{{ size(item.size_bytes) }}</strong>
            <span :class="item.backed_up ? 'success' : 'meta'">
              {{ t(item.backed_up ? 'dash.backupDone' : 'v.cleanup.incomplete') }}
            </span>
            <button class="btn" :class="{ danger: eligible(item) }" :disabled="!eligible(item) || submitting"
              :aria-label="t(eligible(item) ? 'v.wh.delete' : 'v.cleanup.locked') + ' ' + item.filename"
              @click="review(item)">
              <Icon :name="eligible(item) ? 'trash' : 'lock'" :size="14" />
              {{ t(eligible(item) ? 'v.wh.delete' : 'v.cleanup.locked') }}
            </button>
          </li>
        </ul>
        <div v-if="pages > 1" class="actions pager">
          <button class="btn" :disabled="page <= 1" @click="load(page - 1)">{{ t('v.cleanup.prev') }}</button>
          <span>{{ page }} / {{ pages }}</span>
          <button class="btn" :disabled="page >= pages" @click="load(page + 1)">{{ t('v.cleanup.next') }}</button>
        </div>
      </template>
    </template>
  </template>
  <dialog ref="dialog" aria-labelledby="cleanup-title" @cancel.prevent="dismiss">
    <section v-if="target && account">
      <h2 id="cleanup-title">{{ t('v.cleanup.title') }}</h2>
      <b>{{ accountLabel(account, t) }} · {{ t(target.scope === 'shared_library' ? 'scope.sharedLibs' : 'scope.personal') }} · #{{ target.scan_id }}/{{ target.asset_id }}</b>
      <strong v-if="target.scope === 'shared_library'" class="ops-bad">{{ t('v.cleanup.shared') }}</strong>
      <p>{{ t('v.cleanup.effect') }}</p>
      <ul>
        <li v-for="(part, i) in target.components" :key="i">
          <bdi>{{ part.filename }}</bdi><strong class="size">{{ size(part.size_bytes) }}</strong>
        </li>
      </ul>
      <p>{{ t('v.cleanup.check') }}</p>
      <p v-if="problem" role="alert" class="ops-bad">{{ t('v.cleanup.' + problem) }}</p>
      <label v-else>
        {{ t('v.cleanup.type') }}
        <strong class="phrase">{{ inventory?.phrase }}</strong>
        <input v-model="confirmation" class="input" :disabled="submitting" autocomplete="off"
          autocorrect="off" autocapitalize="off" spellcheck="false" @paste.prevent @drop.prevent />
      </label>
      <div class="actions">
        <button class="btn" :disabled="submitting" @click="dismiss">{{ t('layout.cancel') }}</button>
        <button v-if="!problem" class="btn danger" :disabled="!confirmed" @click="remove">
          <Icon :name="submitting ? 'scan' : 'trash'" :class="{ spin: submitting }" :size="16" />
          {{ t(submitting ? 'v.cleanup.busy' : 'v.cleanup.confirm') }}
        </button>
      </div>
    </section>
  </dialog>
  <dialog ref="viewer" class="viewer" aria-labelledby="media-title" @cancel.prevent="closePreview">
    <section v-if="preview">
      <div class="summary">
        <h2 id="media-title"><bdi>{{ preview.name }}</bdi></h2>
        <button class="btn" @click="closePreview">{{ t('v.cleanup.close') }}</button>
      </div>
      <p v-if="previewFailed" role="alert" class="ops-bad">{{ t('v.cleanup.mediaError') }}</p>
      <video v-else-if="preview.video" :key="mediaUrl" :src="mediaUrl" controls playsinline preload="metadata"
        @error="nextVersion" />
      <img v-else :key="mediaUrl" :src="mediaUrl" :alt="preview.name" @error="nextVersion" />
    </section>
  </dialog>
</template>

<style scoped>
.files .preview-link {
  padding: 0; background: none; border: 0; color: var(--accent); font: inherit;
  cursor: pointer; text-align: start; overflow-wrap: anywhere;
}
.preview-link:hover { text-decoration: underline; }
.viewer { width: min(62rem, 94vw); }
.viewer .summary { margin: 0; align-items: center; }
.viewer button { flex-shrink: 0; }
.viewer video, .viewer img {
  width: 100%; max-height: 70dvh; object-fit: contain; border-radius: .75rem;
}
.viewer video { background: black; }
.page-sub { line-height: 1.65; }
.notice, .filters, .pager { margin: 1rem 0; }
.safety { display: flex; gap: .65rem; align-items: center; color: var(--text); }
.safety svg { color: var(--accent); flex-shrink: 0; }
.filters input { flex: 1 1 13rem; min-width: 0; }
.filters select { width: auto; appearance: auto; padding-right: .6rem; }
.summary, dialog li { display: flex; justify-content: space-between; gap: .75rem; }
.summary { margin: 1rem .3rem .7rem; font-size: .8rem; }
ul { padding: 0; list-style: none; }
.files li {
  display: grid; grid-template-columns: minmax(0, 1fr) 7rem 10rem 9rem;
  gap: 1rem; align-items: center; padding: .8rem 1.2rem; font-size: .83rem;
}
li + li { border-top: 1px solid var(--track); }
.name, dialog, .notice { overflow-wrap: anywhere; }
.meta { color: var(--text-dim); font-size: .76rem; margin-top: .15rem; }
.success { color: var(--ok); }
.size, .pager { font-variant-numeric: tabular-nums; white-space: nowrap; }
.files button, .files .size { justify-self: end; }
.files button { padding: .45rem .75rem; }
details { margin-top: .35rem; font-size: .76rem; }
summary { color: var(--accent); cursor: pointer; }
.pager { justify-content: center; align-items: center; font-size: .8rem; }
dialog {
  margin: auto; width: min(30rem, 94vw); max-height: 90dvh; padding: 1.4rem;
  background: var(--wallpaper); color: var(--text); border: 1px solid var(--glass-border);
  border-radius: 1.4rem; box-shadow: var(--shadow-lg);
}
dialog::backdrop { background: rgba(9, 16, 34, .5); backdrop-filter: blur(5px); }
dialog section { display: grid; gap: .8rem; font-size: .86rem; line-height: 1.55; }
dialog h2 { font-size: 1.15rem; }
dialog ul { background: var(--glass); border-radius: .8rem; }
dialog li { padding: .6rem .85rem; }
.phrase { display: block; margin: .25rem 0 .6rem; }
dialog .actions { justify-content: flex-end; }
@media (max-width: 720px) {
  .files li { grid-template-columns: minmax(0, 1fr) auto; gap: .55rem; padding: .9rem; }
  .filters input { flex-basis: 100%; }
  .filters .btn, .filters select { padding: .5rem .65rem; font-size: .8rem; }
}
</style>
