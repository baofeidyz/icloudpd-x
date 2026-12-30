<script setup lang="ts">
import LoadingRows from '../components/LoadingRows.vue'
import { computed, nextTick, onMounted, onUnmounted, ref } from 'vue'
import {
  webhookApi,
  type MtGalleriesResult,
  type WebhookEndpoint,
  type WebhookKind,
  type WebhookStageMeta,
  type WebhookStatus,
  type WebhookTestResult,
} from '../api'
import Icon from '../components/Icon.vue'
import { createThrottled, subscribeEvents } from '../events'
import { useI18n } from '../i18n'
import { useTheme } from '../theme'
import {
  MASK,
  deliveryErrorKey,
  emptyForm,
  formFromEndpoint,
  headerIsSecret,
  payloadFromForm,
  switchTemplate,
  validateForm,
  WEBHOOK_TEMPLATES,
  type FormIssue,
  type WebhookForm,
} from '../webhookForm'

const { t } = useI18n()
const { theme } = useTheme() // 已解析的 light/dark（auto 跟随系统）：对话框底色随之切换

// ---------- 列表状态 ----------
const endpoints = ref<WebhookEndpoint[]>([])
const status = ref<WebhookStatus | null>(null)
const loading = ref(true)
const loadError = ref('')
const error = ref('')
const info = ref('')
const busy = ref(false)

async function load() {
  try {
    const data = await webhookApi.list()
    endpoints.value = data.endpoints
    status.value = data.status
    loading.value = false
    loadError.value = ''
  } catch (e: any) {
    loading.value = false
    loadError.value = e.message
  }
}

// ---------- 编辑表单 ----------
const form = ref<WebhookForm | null>(null) // null = 未在编辑（显示列表 +「新增」入口）
const showSecret = ref<Record<string, boolean>>({}) // 按请求头名切换密钥显隐
const submitted = ref(false) // 首次提交后才展示字段级错误（不在输入过程中打扰）
const issues = computed<FormIssue[]>(() => (form.value && submitted.value ? validateForm(form.value) : []))

function issueFor(field: FormIssue['field']): string {
  return issues.value.find((i) => i.field === field)?.messageKey ?? ''
}

function startCreate() {
  form.value = emptyForm() // 默认「自定义请求」模板；MT Photos 等在表单里选
  showSecret.value = {}
  submitted.value = false
  error.value = ''
  info.value = ''
  testResult.value = null
}

// 新建时切换模板：目标模板的字段从空开始（已填的名称等通用项保留），之前的测试结果作废
function switchTpl(kind: WebhookKind) {
  if (!form.value || form.value.id) return // 已保存的端点类型固定，不可切换
  form.value = switchTemplate(form.value, kind)
  showSecret.value = {}
  submitted.value = false
  testResult.value = null
  galleries.value = []
  galleriesError.value = ''
  galleryQuery.value = ''
}

function startEdit(ep: WebhookEndpoint) {
  form.value = formFromEndpoint(ep)
  showSecret.value = {}
  submitted.value = false
  error.value = ''
  info.value = ''
  testResult.value = null
}

function cancelEdit() {
  form.value = null
  testResult.value = null
}

function addHeader() {
  form.value?.headers.push({ name: '', value: '', masked: false })
}

function removeHeader(index: number) {
  form.value?.headers.splice(index, 1)
}

const isEditing = computed(() => form.value?.id != null)
const templateTitle = (kind: WebhookKind) => t(`v.wh.tpl.${kind}`)

async function save() {
  if (!form.value) return
  submitted.value = true
  error.value = ''
  info.value = ''
  const found = validateForm(form.value)
  if (found.length) {
    // 焦点落到第一个有问题的字段（id 以 wh-f- 前缀 + 字段名）
    await nextTick()
    document.getElementById(`wh-f-${found[0].field}`)?.focus()
    return
  }
  busy.value = true
  try {
    const payload = payloadFromForm(form.value)
    const saved = form.value.id ? await webhookApi.update(form.value.id, payload) : await webhookApi.create(payload)
    info.value = t('v.wh.saved')
    form.value = formFromEndpoint(saved) // 回填后端形态（新密钥变为掩码、id 就位）
    submitted.value = false
    testResult.value = null
    await load()
  } catch (e: any) {
    error.value = e.message
  } finally {
    busy.value = false
  }
}

// ---------- 启停 ----------
const togglingId = ref<string | null>(null)

async function toggleEnabled(ep: WebhookEndpoint) {
  error.value = ''
  togglingId.value = ep.id
  try {
    await webhookApi.setEnabled(ep.id, !ep.enabled)
    await load()
  } catch (e: any) {
    error.value = e.message
  } finally {
    togglingId.value = null
  }
}

// ---------- 删除确认（原生 <dialog>：焦点管理 / Esc / 焦点归还由浏览器负责） ----------
const deleteDialog = ref<HTMLDialogElement | null>(null)
const deleteTarget = ref<WebhookEndpoint | null>(null)

function askDelete(ep: WebhookEndpoint) {
  deleteTarget.value = ep
  error.value = ''
  deleteDialog.value?.showModal()
}

async function onDeleteClose() {
  const dialog = deleteDialog.value
  if (!dialog) return
  const choice = dialog.returnValue
  dialog.returnValue = '' // Esc 关闭不设值；重置以免下次读到陈旧的选择
  const target = deleteTarget.value
  deleteTarget.value = null
  if (choice !== 'delete' || !target) return
  busy.value = true
  try {
    await webhookApi.remove(target.id)
    info.value = t('v.wh.deleted')
    if (form.value?.id === target.id) cancelEdit()
    await load()
  } catch (e: any) {
    error.value = e.message
  } finally {
    busy.value = false
  }
}

// ---------- 测试发送（调试：仅手动发送） ----------
const testing = ref(false)
const testResult = ref<WebhookTestResult | null>(null)

// 已保存端点：按 id 测（留空/掩码的密钥由后端沿用）
async function testSaved(ep: WebhookEndpoint) {
  error.value = ''
  testResult.value = null
  testing.value = true
  try {
    testResult.value = await webhookApi.testSaved(ep.id)
  } catch (e: any) {
    error.value = e.message
  } finally {
    testing.value = false
  }
}

// 未保存的表单：直接按当前内容测（不落库）
async function testForm() {
  if (!form.value) return
  submitted.value = true
  error.value = ''
  testResult.value = null
  if (validateForm(form.value).length) return
  testing.value = true
  try {
    testResult.value = await webhookApi.testUnsaved(payloadFromForm(form.value))
  } catch (e: any) {
    error.value = e.message
  } finally {
    testing.value = false
  }
}

const testErrorText = computed(() => {
  const r = testResult.value
  if (!r || r.success) return ''
  return `${t(deliveryErrorKey(r.error?.kind))}${r.error?.detail ? ` (${r.error.detail})` : ''}`
})

// ---------- MT Photos：加载图库列表 ----------

type MtErrorKind = 'unauthorized' | 'unreachable' | 'unknown'

/** 后端错误码 → 本地化提示。与后端 mtphotos.py 抛出的 code 一一对应。 */
function mtErrorText(code: string | undefined, fallback: string): string {
  const kind: MtErrorKind =
    code === 'MTPHOTOS_UNAUTHORIZED' ? 'unauthorized'
    : code === 'MTPHOTOS_UNREACHABLE' ? 'unreachable'
    : 'unknown'
  const text = t(`v.wh.mt.err.${kind}`)
  // 不可达有多种子原因（超时 / TLS / 404 / 非 JSON），后端消息里有区分：作为技术细节附在后面
  return kind === 'unreachable' && fallback ? `${text}（${fallback}）` : text
}
const galleries = ref<MtGalleriesResult['galleries']>([])
const galleriesLoading = ref(false)
const galleriesError = ref('')
const galleryQuery = ref('') // 加载成功时的 (base_url, gallery_id 输入) —— 用于判断下拉是否过期
const galleriesStale = computed(() => {
  const f = form.value
  return !!f && galleryQuery.value !== '' && galleryQuery.value !== `${f.mtBaseUrl.trim()}|${f.mtApiKey.trim()}`
})

async function loadGalleries() {
  const f = form.value
  if (!f) return
  submitted.value = true
  if (!f.mtBaseUrl.trim() || !f.mtApiKey.trim()) return
  galleriesLoading.value = true
  galleriesError.value = ''
  galleries.value = []
  try {
    const data = await webhookApi.mtGalleries({
      base_url: f.mtBaseUrl.trim(),
      api_key: f.mtApiKey.trim(),
      id: f.id ?? undefined,
    })
    galleries.value = data.galleries
    galleryQuery.value = `${f.mtBaseUrl.trim()}|${f.mtApiKey.trim()}`
    if (!data.galleries.length) galleriesError.value = t('v.wh.mt.noGalleries')
  } catch (e: any) {
    // 后端只给稳定的错误码（消息是英文且面向运维）：按码本地化成用户可行动的提示。
    // 未知的码才回退显示原始消息。两种消息都已保证不含密钥。
    galleriesError.value = mtErrorText(e.code, e.message)
  } finally {
    galleriesLoading.value = false
  }
}

// 阶段与可用变量：后端 meta 是单一事实源（新增阶段/变量无需改前端）
const stageMeta = ref<WebhookStageMeta[]>([])
async function loadMeta() {
  try {
    stageMeta.value = (await webhookApi.meta()).stages
  } catch {
    /* 仅影响变量速查的展示，不阻断页面 */
  }
}
const variableDocs = computed<Record<string, string>>(() => {
  const stage = stageMeta.value.find((s) => s.id === 'backup_completed')
  return stage?.variables ?? {}
})
const stageLabel = computed(() => stageMeta.value.find((s) => s.id === 'backup_completed')?.label ?? '')

// 下拉当前选中的图库（用于展示其文件夹路径）
const selectedGallery = computed(() => galleries.value.find((g) => g.id === form.value?.mtGalleryId) ?? null)

const galleryOptions = computed(() => {
  // 当前 ID 不在已加载的列表里（或列表尚未加载）也保留为选项，避免 <select> 显示成空白
  const current = form.value?.mtGalleryId.trim() ?? ''
  const list = [...galleries.value]
  if (current && !list.some((g) => g.id === current)) list.unshift({ id: current, name: '', folders: [] })
  return list
})
// 列表还没加载过时，下拉里唯一的选项就是当前已保存的值——文案说「当前值」，
// 而不是「手动填写」（那是用户自己敲了一个列表外 ID 的情况）
const galleriesLoaded = computed(() => galleries.value.length > 0)

// ---------- 生命周期 ----------
let stopEvents: (() => void) | null = null

onMounted(() => {
  void load()
  void loadMeta()
  // 配置变更信号：本页操作后已有 load；多标签页等其它入口的改动经此刷新（节流防事件风暴）
  const throttled = createThrottled(load, 1000)
  stopEvents = subscribeEvents('webhook', () => throttled.call())
})

onUnmounted(() => {
  stopEvents?.()
})
</script>

<template>
  <h1><Icon name="webhook" :size="20" style="vertical-align: -3px" /> {{ t('v.wh.title') }}</h1>
  <div class="notice" style="margin: 0.4rem 0 1rem">{{ t('v.wh.subtitle') }}</div>

  <div v-if="error" class="error-box" style="margin-bottom: 1rem" role="alert">{{ error }}</div>
  <div v-if="info" class="notice" style="margin-bottom: 1rem" role="status">{{ info }}</div>

  <LoadingRows v-if="loading" />
  <div v-else-if="loadError" class="glass panel">
    <div class="error-box">{{ loadError }}</div>
    <button class="btn" @click="load">{{ t('v.wh.retry') }}</button>
  </div>

  <template v-else>
    <!-- 端点列表 -->
    <section class="glass panel" :aria-label="t('v.wh.listTitle')">
      <div class="wh-list-head">
        <h2>{{ t('v.wh.listTitle') }}</h2>
        <span v-if="status" class="mono">{{ t('v.wh.count', { total: status.total, enabled: status.enabled }) }}</span>
      </div>

      <p v-if="endpoints.length === 0" class="wh-empty">{{ t('v.wh.empty') }}</p>

      <ul v-else class="wh-list">
        <li v-for="ep in endpoints" :key="ep.id" class="wh-item">
          <div class="wh-item-main">
            <div class="wh-item-title">
              <span class="wh-kind">{{ ep.kind === 'mtphotos' ? t('v.wh.kind.mtphotos') : t('v.wh.kind.generic') }}</span>
              <span class="wh-name">{{ ep.name }}</span>
              <span class="state-badge" :class="ep.enabled ? 'ok' : 'warn'">
                {{ ep.enabled ? t('v.wh.enabled') : t('v.wh.disabled') }}
              </span>
            </div>
            <div class="wh-item-meta mono">
              <span>{{ ep.method }}</span>
              <span>{{ ep.url }}</span>
            </div>
            <div class="wh-item-meta">
              <span>{{ stageLabel || t('v.wh.stage.backup_completed') }}</span>
            </div>
          </div>
          <div class="wh-item-actions">
            <button
              class="btn"
              type="button"
              :disabled="togglingId !== null || busy"
              :aria-pressed="ep.enabled"
              @click="toggleEnabled(ep)"
            >
              {{ ep.enabled ? t('v.wh.disable') : t('v.wh.enable') }}
            </button>
            <button class="btn" type="button" :disabled="busy" @click="startEdit(ep)">{{ t('v.wh.edit') }}</button>
            <button class="btn" type="button" :disabled="testing || busy" @click="testSaved(ep)">
              <Icon name="send" :size="14" /> {{ t('v.wh.test') }}
            </button>
            <button class="btn danger" type="button" :disabled="busy" @click="askDelete(ep)">
              <Icon name="trash" :size="14" /> {{ t('v.wh.delete') }}
            </button>
          </div>
        </li>
      </ul>

      <div v-if="!form" class="wh-add">
        <button class="btn primary" type="button" @click="startCreate()">
          <Icon name="plus" :size="15" /> {{ t('v.wh.add') }}
        </button>
      </div>
    </section>

    <!-- 新增 / 编辑表单：真实 <form>（label/for + name），保存为 submit -->
    <form
      v-if="form"
      class="glass panel wh-form"
      aria-labelledby="wh-form-title"
      novalidate
      @submit.prevent="save"
      @reset.prevent="cancelEdit"
    >
      <h2 id="wh-form-title">{{ isEditing ? t('v.wh.editTitle') : t('v.wh.createTitle') }}</h2>

      <!-- 模板：新建时二选一，决定下面显示哪套字段；已保存的端点类型固定，只作说明 -->
      <fieldset v-if="!isEditing" class="wh-tpl">
        <legend class="field-label">{{ t('v.wh.f.template') }}</legend>
        <div class="wh-tpl-list">
          <label
            v-for="kind in WEBHOOK_TEMPLATES"
            :key="kind"
            class="wh-tpl-card"
            :class="{ selected: form.kind === kind }"
          >
            <input
              type="radio"
              name="template"
              :value="kind"
              :checked="form.kind === kind"
              @change="switchTpl(kind)"
            />
            <span class="wh-tpl-title">{{ t(`v.wh.tpl.${kind}`) }}</span>
            <span class="wh-tpl-desc">{{ t(`v.wh.tplDesc.${kind}`) }}</span>
          </label>
        </div>
      </fieldset>
      <p v-else class="wh-tpl-fixed">
        <span class="field-label">{{ t('v.wh.f.template') }}</span>
        <span class="wh-kind">{{ templateTitle(form.kind) }}</span>
        <span class="field-hint">{{ t('v.wh.tplFixed') }}</span>
      </p>

      <label class="field-label" for="wh-f-name">{{ t('v.wh.f.name') }}</label>
      <input
        id="wh-f-name"
        v-model="form.name"
        class="input"
        type="text"
        name="name"
        autocomplete="off"
        required
        maxlength="80"
        :aria-invalid="issueFor('name') ? 'true' : undefined"
        :aria-describedby="issueFor('name') ? 'wh-f-name-err' : undefined"
      />
      <div v-if="issueFor('name')" id="wh-f-name-err" class="field-error">{{ t(issueFor('name')) }}</div>

      <fieldset class="wh-stages">
        <legend class="field-label">{{ t('v.wh.f.stages') }}</legend>
        <label class="wh-check">
          <input v-model="form.stages" type="checkbox" name="stages" value="backup_completed" />
          <span>{{ t('v.wh.stage.backup_completed') }}</span>
        </label>
      </fieldset>

      <!-- ============ 通用 webhook ============ -->
      <template v-if="form.kind === 'generic'">
        <div class="wh-row">
          <div class="wh-grow">
            <label class="field-label" for="wh-f-url">{{ t('v.wh.f.url') }}</label>
            <input
              id="wh-f-url"
              v-model="form.url"
              class="input"
              type="url"
              name="url"
              autocomplete="off"
              autocorrect="off"
              autocapitalize="none"
              spellcheck="false"
              required
              placeholder="https://example.com/hook"
              :aria-invalid="issueFor('url') ? 'true' : undefined"
              :aria-describedby="issueFor('url') ? 'wh-f-url-err wh-f-url-hint' : 'wh-f-url-hint'"
            />
            <div id="wh-f-url-hint" class="field-hint">{{ t('v.wh.f.urlHint') }}</div>
            <div v-if="issueFor('url')" id="wh-f-url-err" class="field-error">{{ t(issueFor('url')) }}</div>
          </div>
          <div class="wh-method">
            <label class="field-label" for="wh-f-method">{{ t('v.wh.f.method') }}</label>
            <select id="wh-f-method" v-model="form.method" class="input" name="method">
              <option value="GET">GET</option>
              <option value="POST">POST</option>
            </select>
          </div>
        </div>

        <span class="field-label" id="wh-headers-label">{{ t('v.wh.f.headers') }}</span>
        <div class="wh-headers" role="group" aria-labelledby="wh-headers-label">
          <p class="field-hint" style="margin: 0.15rem 0 0.5rem">{{ t('v.wh.f.headersHint') }}</p>
          <div v-for="(h, i) in form.headers" :key="i" class="wh-header-row">
            <input
              :id="`wh-h-name-${i}`"
              v-model="h.name"
              class="input"
              type="text"
              :aria-label="`${t('v.wh.f.headerName')} ${i + 1}`"
              :name="`header-name-${i}`"
              autocomplete="off"
              autocorrect="off"
              autocapitalize="none"
              spellcheck="false"
              placeholder="Header-Name"
            />
            <input
              :id="`wh-h-value-${i}`"
              v-model="h.value"
              class="input"
              :type="headerIsSecret(h.name) && !showSecret[i] ? 'password' : 'text'"
              :aria-label="`${t('v.wh.f.headerValue')} ${i + 1}`"
              :name="`header-value-${i}`"
              autocomplete="off"
              autocorrect="off"
              autocapitalize="none"
              spellcheck="false"
              placeholder="value"
            />
            <button
              v-if="headerIsSecret(h.name)"
              class="btn wh-icon-btn"
              type="button"
              :aria-pressed="!!showSecret[i]"
              :aria-label="showSecret[i] ? t('v.wh.f.hideValue') : t('v.wh.f.showValue')"
              @click="showSecret[i] = !showSecret[i]"
            >
              <Icon :name="showSecret[i] ? 'eye-off' : 'eye'" :size="14" />
            </button>
            <span v-if="h.masked" class="wh-mask-tag" :title="t('v.wh.f.maskedHint')">{{ t('v.wh.f.masked') }}</span>
            <button
              class="btn wh-icon-btn"
              type="button"
              :aria-label="t('v.wh.f.removeHeader')"
              @click="removeHeader(i)"
            >
              <Icon name="x" :size="14" />
            </button>
          </div>
          <div v-if="issueFor('headers')" id="wh-f-headers-err" class="field-error">{{ t(issueFor('headers')) }}</div>
          <button class="btn" type="button" @click="addHeader">
            <Icon name="plus" :size="14" /> {{ t('v.wh.f.addHeader') }}
          </button>
        </div>

        <template v-if="form.method === 'POST'">
          <label class="field-label" for="wh-f-body">{{ t('v.wh.f.body') }}</label>
          <textarea
            id="wh-f-body"
            v-model="form.body"
            class="input wh-body"
            name="body"
            rows="6"
            spellcheck="false"
            autocomplete="off"
            autocorrect="off"
            autocapitalize="none"
            placeholder='{"text": "备份完成 {{verified}} 项"}'
            :aria-invalid="issueFor('body') ? 'true' : undefined"
            :aria-describedby="issueFor('body') ? 'wh-f-body-err wh-f-body-hint' : 'wh-f-body-hint'"
          ></textarea>
          <div id="wh-f-body-hint" class="field-hint">{{ t('v.wh.f.bodyHint') }}</div>
          <div v-if="issueFor('body')" id="wh-f-body-err" class="field-error">{{ t(issueFor('body')) }}</div>
        </template>
      </template>

      <!-- ============ MT Photos 预设 ============ -->
      <template v-else>
        <p class="notice wh-mt-intro">{{ t('v.wh.mt.intro') }}</p>

        <label class="field-label" for="wh-f-mtBaseUrl">{{ t('v.wh.mt.baseUrl') }}</label>
        <input
          id="wh-f-mtBaseUrl"
          v-model="form.mtBaseUrl"
          class="input"
          type="url"
          name="mt-base-url"
          autocomplete="off"
          autocorrect="off"
          autocapitalize="none"
          spellcheck="false"
          required
          placeholder="http://192.168.1.10:8023"
          :aria-invalid="issueFor('mtBaseUrl') ? 'true' : undefined"
          :aria-describedby="issueFor('mtBaseUrl') ? 'wh-f-mtBaseUrl-err' : undefined"
        />
        <div v-if="issueFor('mtBaseUrl')" id="wh-f-mtBaseUrl-err" class="field-error">{{ t(issueFor('mtBaseUrl')) }}</div>

        <label class="field-label" for="wh-f-mtApiKey">{{ t('v.wh.mt.apiKey') }}</label>
        <div class="wh-inline">
          <input
            id="wh-f-mtApiKey"
            v-model="form.mtApiKey"
            class="input"
            :type="showSecret['mt'] ? 'text' : 'password'"
            name="mt-api-key"
            autocomplete="off"
            autocorrect="off"
            autocapitalize="none"
            spellcheck="false"
            required
            placeholder="sk_live_…"
            :aria-invalid="issueFor('mtApiKey') ? 'true' : undefined"
            :aria-describedby="issueFor('mtApiKey') ? 'wh-f-mtApiKey-err wh-f-mtApiKey-hint' : 'wh-f-mtApiKey-hint'"
          />
          <button
            class="btn wh-icon-btn"
            type="button"
            :aria-pressed="!!showSecret['mt']"
            :aria-label="showSecret['mt'] ? t('v.wh.f.hideValue') : t('v.wh.f.showValue')"
            @click="showSecret['mt'] = !showSecret['mt']"
          >
            <Icon :name="showSecret['mt'] ? 'eye-off' : 'eye'" :size="14" />
          </button>
          <button class="btn" type="button" :disabled="galleriesLoading" @click="loadGalleries">
            {{ galleriesLoading ? t('v.wh.mt.loadingGalleries') : t('v.wh.mt.loadGalleries') }}
          </button>
        </div>
        <div id="wh-f-mtApiKey-hint" class="field-hint">{{ t('v.wh.mt.apiKeyHint') }}</div>
        <div v-if="issueFor('mtApiKey')" id="wh-f-mtApiKey-err" class="field-error">{{ t(issueFor('mtApiKey')) }}</div>
        <div v-if="galleriesError" class="field-error" role="status">{{ galleriesError }}</div>
        <div v-if="galleriesStale" class="field-hint">{{ t('v.wh.mt.stale') }}</div>

        <label class="field-label" for="wh-f-mtGalleryId">{{ t('v.wh.mt.gallery') }}</label>
        <div class="wh-inline">
          <select
            v-if="galleryOptions.length > 0"
            id="wh-f-mtGalleryId"
            v-model="form.mtGalleryId"
            class="input"
            name="mt-gallery-id"
            :aria-describedby="issueFor('mtGalleryId') ? 'wh-f-mtGalleryId-err wh-f-mtGalleryId-hint' : 'wh-f-mtGalleryId-hint'"
          >
            <option v-for="g in galleryOptions" :key="g.id" :value="g.id">
              {{ g.name || t(galleriesLoaded ? 'v.wh.mt.galleryManual' : 'v.wh.mt.galleryCurrent') }} · #{{ g.id }}
            </option>
          </select>
          <input
            v-else
            id="wh-f-mtGalleryId"
            v-model="form.mtGalleryId"
            class="input"
            type="text"
            name="mt-gallery-id"
            autocomplete="off"
            inputmode="numeric"
            required
            placeholder="7"
            :aria-invalid="issueFor('mtGalleryId') ? 'true' : undefined"
            :aria-describedby="issueFor('mtGalleryId') ? 'wh-f-mtGalleryId-err wh-f-mtGalleryId-hint' : 'wh-f-mtGalleryId-hint'"
          />
        </div>
        <div id="wh-f-mtGalleryId-hint" class="field-hint">{{ t('v.wh.mt.galleryHint') }}</div>
        <div v-if="issueFor('mtGalleryId')" id="wh-f-mtGalleryId-err" class="field-error">{{ t(issueFor('mtGalleryId')) }}</div>

        <!-- 已加载图库时：把所选图库的文件夹路径显示出来，帮助确认选对了（备份目录应在其列） -->
        <ul v-if="selectedGallery && selectedGallery.folders.length" class="wh-mt-folders mono">
          <li v-for="p in selectedGallery.folders" :key="p">{{ p }}</li>
        </ul>

        <label class="field-label" for="wh-f-mtScanType">{{ t('v.wh.mt.scanType') }}</label>
        <input
          id="wh-f-mtScanType"
          v-model="form.mtScanType"
          class="input"
          type="text"
          name="mt-scan-type"
          autocomplete="off"
          autocorrect="off"
          autocapitalize="none"
          spellcheck="false"
          maxlength="64"
          :aria-invalid="issueFor('mtScanType') ? 'true' : undefined"
          :aria-describedby="issueFor('mtScanType') ? 'wh-f-mtScanType-err wh-f-mtScanType-hint' : 'wh-f-mtScanType-hint'"
        />
        <div id="wh-f-mtScanType-hint" class="field-hint">{{ t('v.wh.mt.scanTypeHint') }}</div>
        <div v-if="issueFor('mtScanType')" id="wh-f-mtScanType-err" class="field-error">{{ t(issueFor('mtScanType')) }}</div>
      </template>

      <label class="field-label" for="wh-f-timeout">{{ t('v.wh.f.timeout') }}</label>
      <input
        id="wh-f-timeout"
        v-model.number="form.timeoutSeconds"
        class="input wh-timeout"
        type="range"
        name="timeout"
        min="1"
        max="60"
        step="1"
        aria-describedby="wh-f-timeout-val"
      />
      <div id="wh-f-timeout-val" class="field-hint">{{ t('v.wh.f.timeoutValue', { s: form.timeoutSeconds }) }}</div>

      <label class="wh-check" style="margin-top: 0.6rem">
        <input v-model="form.enabled" type="checkbox" name="enabled" />
        <span>{{ t('v.wh.f.enabled') }}</span>
      </label>

      <div class="wh-form-actions">
        <button type="submit" class="btn primary" :disabled="busy">
          <Icon name="check" :size="15" /> {{ isEditing ? t('v.wh.save') : t('v.wh.create') }}
        </button>
        <button type="button" class="btn" :disabled="testing || busy" :title="t('v.wh.testSideEffect')" @click="testForm">
          <Icon name="send" :size="14" /> {{ testing ? t('v.wh.testing') : t('v.wh.testForm') }}
        </button>
        <button type="reset" class="btn" :disabled="busy">{{ t('v.wh.cancel') }}</button>
      </div>
      <p class="field-hint">{{ form.kind === 'mtphotos' ? t('v.wh.mt.testSideEffect') : t('v.wh.testSideEffect') }}</p>
    </form>

    <!-- 变量速查（纯静态说明） -->
    <details v-if="form?.kind === 'generic'" class="glass panel wh-vars">
      <summary>{{ t('v.wh.varsTitle') }}</summary>
      <dl class="wh-vars-list">
        <template v-for="(desc, name) in variableDocs" :key="name">
          <dt><code>{{ name }}</code></dt>
          <dd>{{ desc }}</dd>
        </template>
      </dl>
    </details>

    <!-- 测试发送结果：回显掩码后的实际请求 + 响应/错误 -->
    <section
      v-if="testResult"
      class="glass panel wh-test"
      :class="testResult.success ? 'wh-test-ok' : 'wh-test-bad'"
      :aria-label="t('v.wh.testResultTitle')"
      role="region"
      aria-live="polite"
    >
      <h2>
        <span class="state-badge" :class="testResult.success ? 'ok' : 'bad'">
          {{ testResult.success ? t('v.wh.testOk') : t('v.wh.testFailed') }}
        </span>
        <span class="mono" style="margin-left: 0.6rem">
          {{ testResult.status != null ? `HTTP ${testResult.status}` : '—' }} · {{ testResult.duration_ms }} ms
        </span>
      </h2>
      <p v-if="testErrorText" class="wh-test-note">{{ testErrorText }}</p>
      <p v-if="testResult.note" class="wh-test-note">{{ testResult.note }}</p>

      <h3>{{ t('v.wh.testRequest') }}</h3>
      <pre class="wh-pre">{{ testResult.request.method }} {{ testResult.request.url }}</pre>
      <pre class="wh-pre">{{ Object.entries(testResult.request.headers).map(([k, v]) => `${k}: ${v}`).join('\n') }}</pre>
      <pre v-if="testResult.request.body" class="wh-pre">{{ testResult.request.body }}</pre>

      <template v-if="testResult.response">
        <h3>{{ t('v.wh.testResponse') }}</h3>
        <pre class="wh-pre">{{ testResult.response.body || t('v.wh.emptyBody') }}</pre>
        <p v-if="testResult.response.truncated" class="field-hint">{{ t('v.wh.truncated') }}</p>
      </template>
    </section>

    <!-- 删除确认：原生模态对话框。不写 role="dialog"/aria-modal/焦点陷阱（浏览器已提供）；
         autofocus 落在「取消」这一安全操作上。
         Teleport 到 body：页面祖先带 backdrop-filter（毛玻璃），会创建层叠上下文，
         把对话框和它的 ::backdrop 困在页面容器里、遮罩盖不住整个视口。 -->
    <Teleport to="body">
      <dialog
        ref="deleteDialog"
        class="wh-dialog"
        :class="{ 'theme-dark': theme === 'dark' }"
        aria-labelledby="wh-del-title"
        aria-describedby="wh-del-desc"
        @close="onDeleteClose"
      >
        <h2 id="wh-del-title">{{ t('v.wh.deleteTitle') }}</h2>
        <p id="wh-del-desc">{{ t('v.wh.deleteDesc', { name: deleteTarget?.name ?? '' }) }}</p>
        <p class="field-hint">{{ t('v.wh.deleteHint') }}</p>
        <form method="dialog" class="wh-form-actions">
          <button value="cancel" autofocus type="submit">{{ t('v.wh.cancel') }}</button>
          <button value="delete" type="submit" class="wh-dialog-danger">{{ t('v.wh.delete') }}</button>
        </form>
      </dialog>
    </Teleport>
  </template>
</template>
<style scoped>
.wh-list-head { display: flex; align-items: baseline; justify-content: space-between; gap: 1rem; flex-wrap: wrap; }
.wh-list-head h2, .wh-form h2 { margin: 0; font-size: 1rem; }
.wh-empty { margin: 0.8rem 0 0; font-size: 0.85rem; color: var(--text-dim); }
.wh-list { list-style: none; margin: 0.8rem 0 0; padding: 0; display: flex; flex-direction: column; gap: 0.7rem; }
.wh-item {
  display: flex; justify-content: space-between; gap: 1rem; flex-wrap: wrap;
  min-height: var(--row-height); padding: 4px var(--row-inset); border-radius: 16px; align-items: center; row-gap: .35rem;
  background: var(--input-bg); border: 1px solid var(--glass-border);
}
.wh-item-main { display: flex; flex-wrap: wrap; align-items: center; gap: .25rem .8rem; min-width: 0; flex: 1 1 16rem; }
.wh-item-title { display: flex; align-items: center; gap: 0.5rem; flex-wrap: wrap; font-size: 0.9rem; }
.wh-kind {
  font-size: 0.7rem; padding: 0.1rem 0.5rem; border-radius: 999px;
  border: 1px solid var(--glass-border); color: var(--text-dim);
}
.wh-name { font-weight: 600; }
.wh-item-meta { display: flex; gap: 0.7rem; flex-wrap: wrap; font-size: 0.78rem; }
.wh-item-meta.mono, .wh-name { overflow-wrap: anywhere; }
.wh-item-actions { display: flex; gap: 0.45rem; flex-wrap: wrap; align-items: center; }
.wh-item-actions .btn { padding: 0.35rem 0.75rem; font-size: 0.76rem; }
.wh-add { display: flex; gap: 0.6rem; flex-wrap: wrap; margin-top: 1rem; }

.wh-form { margin-top: 1rem; display: flex; flex-direction: column; container: wh-form / inline-size; }
/* 模板选择：原生 radio + 可点整卡的 label（2 个选项用可见的单选按钮，不用下拉） */
.wh-tpl { border: none; margin: 0.9rem 0 0; padding: 0; min-width: 0; }
.wh-tpl legend { margin-bottom: 0.3rem; }
.wh-tpl-list { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 13rem), 1fr)); gap: 0.6rem; }
.wh-tpl-card {
  display: grid; grid-template-columns: auto 1fr; grid-template-areas: "radio title" ". desc";
  column-gap: 0.55rem; row-gap: 0.15rem; align-items: center;
  padding: 0.75rem 0.9rem; border-radius: 16px; cursor: pointer;
  background: var(--input-bg); border: 1px solid var(--glass-border);
  transition: border-color 0.2s;
}
.wh-tpl-card:has(input:checked) { border-color: color-mix(in oklab, var(--accent) 70%, transparent); }
.wh-tpl-card:has(input:focus-visible) { outline: 3px solid var(--accent); outline-offset: 2px; }
.wh-tpl-card input { grid-area: radio; accent-color: var(--accent); width: 1.05rem; height: 1.05rem; margin: 0; }
.wh-tpl-title { grid-area: title; font-size: 0.86rem; font-weight: 600; }
.wh-tpl-desc { grid-area: desc; font-size: 0.76rem; line-height: 1.55; color: var(--text-dim); }
/* 编辑态：模板只作说明 */
.wh-tpl-fixed { display: flex; align-items: center; gap: 0.5rem; flex-wrap: wrap; margin: 0.9rem 0 0; }
.wh-tpl-fixed .field-label { margin: 0; }
.wh-form > .field-label, .wh-stages legend { margin-top: 0.9rem; margin-bottom: 0.3rem; }
.wh-form > .input, .wh-form > textarea, .wh-inline, .wh-headers { margin-top: 0.15rem; }
.wh-form .field-hint { margin-top: 0.3rem; }
.wh-row { display: flex; gap: 0.8rem; align-items: flex-end; flex-wrap: wrap; }
.wh-grow { flex: 1 1 18rem; min-width: 0; }
.wh-method { flex: 0 0 8rem; }
.wh-method .input { width: 100%; }
.wh-inline { display: flex; gap: 0.45rem; align-items: center; }
.wh-inline .input { flex: 1 1 auto; min-width: 0; }
/* 行内按钮不换行：空间不够时由输入框收缩让位（否则「加载图库列表」会被挤成两行） */
.wh-inline .btn { flex: 0 0 auto; white-space: nowrap; }
.wh-icon-btn { padding: 0.5rem 0.6rem; }
.wh-headers { display: flex; flex-direction: column; gap: 0.45rem; align-items: flex-start; }
/* 请求头行：名称框 | 值框 | [显隐] [删除]。Grid + 命名区域，两个明确模板，不用 auto-fit/auto-flow。
   宽屏（表单容器 > 34rem）          窄屏（容器 <= 34rem）
     ┌────────┬──────────────┬───┬───┐    ┌──────────────┐
     │  name  │    value     │ s │ x │    │     name     │
     └────────┴──────────────┴───┴───┘    ├──────┬───┬───┤
                                            │value │ s │ x │
   密钥头才有「显隐」按钮；没有时该列为 0 宽，值框照常占满 └──────┴───┴───┘ */
.wh-header-row {
  display: grid;
  grid-template-columns: 13rem minmax(0, 1fr) auto auto;
  grid-template-areas: "name value show remove";
  gap: 0.45rem;
  align-items: center;
  width: 100%;
  min-width: 0;
}
.wh-header-row .input:first-of-type { grid-area: name; }
.wh-header-row .input:nth-of-type(2) { grid-area: value; }
.wh-header-row .input { min-width: 0; box-sizing: border-box; }
.wh-header-row .btn { width: 2.2rem; justify-content: center; padding: 0.5rem 0; }
/* 按钮数量可变：密钥头 = [显隐][删除]，普通头 = [删除]。只有一个按钮时它就是删除，
   放进 show 列会让它紧贴值框、远离行尾——所以唯一的按钮放 remove，show 列收为 0 宽 */
.wh-header-row .btn { grid-area: remove; }
.wh-header-row .btn:nth-of-type(1):not(:last-of-type) { grid-area: show; }
@container wh-form (max-width: 33.99rem) {
  .wh-header-row {
    grid-template-columns: minmax(0, 1fr) auto auto;
    grid-template-areas:
      "name name name"
      "value show remove";
    row-gap: 0.4rem;
  }
  .wh-header-row .input:first-of-type { max-width: 13rem; }
}
.wh-mask-tag {
  font-size: 0.68rem; color: var(--text-dim); white-space: nowrap;
  padding: 0.1rem 0.45rem; border-radius: 999px; border: 1px dashed var(--glass-border);
}
.wh-body, .wh-pre { font-family: ui-monospace, 'SF Mono', Menlo, monospace; font-size: 0.78rem; }
textarea.wh-body { resize: vertical; line-height: 1.55; }
.wh-timeout { width: min(100%, 18rem); padding: 0.4rem 0; accent-color: var(--accent); }
.wh-check { display: inline-flex; align-items: center; gap: 0.5rem; font-size: 0.85rem; cursor: pointer; }
.wh-check input { accent-color: var(--accent); width: 1.05rem; height: 1.05rem; }
.wh-stages { border: none; margin: 0; padding: 0; }
.wh-form-actions { display: flex; gap: 0.6rem; flex-wrap: wrap; margin-top: 1.1rem; }
.wh-mt-intro { margin-top: 0.6rem; }
.wh-mt-folders { margin: 0.4rem 0 0; padding-left: 1.1rem; font-size: 0.76rem; line-height: 1.7; }

.wh-vars { margin-top: 1rem; }
.wh-vars summary { cursor: pointer; font-size: 0.85rem; }
.wh-vars-list { display: grid; grid-template-columns: max-content 1fr; gap: 0.3rem 1rem; margin: 0.7rem 0 0; font-size: 0.8rem; }
.wh-vars-list dt { margin: 0; }
.wh-vars-list dd { margin: 0; color: var(--text-dim); }

.wh-test-ok { border-color: var(--ok-border); }
.wh-test-bad { border-color: var(--bad-border); }
.wh-test-note { margin: 0.5rem 0 0; font-size: 0.85rem; }
.wh-pre {
  margin: 0.35rem 0; padding: 0.6rem 0.8rem; border-radius: 12px;
  background: var(--input-bg); border: 1px solid var(--glass-border);
  white-space: pre-wrap; overflow-wrap: anywhere; max-height: 18rem; overflow: auto;
}
.wh-form h3, .wh-test h3 { margin: 1rem 0 0.2rem; font-size: 0.85rem; }

/* ---------- 删除确认对话框（原生 <dialog>，约定与 FolderBrowser 的 browser-modal 一致） ----------
   仅在 [open] 时布局：无条件设置 display 会覆盖「关闭」态，让对话框一直可见。
   全局 `* { margin: 0 }` 会抹掉 UA 的 margin:auto 居中（弹窗会贴到左上角）——这里显式恢复。
   Teleport 到 body 后 scoped 样式仍生效（Vue 给模板内的元素打 data-v 属性，与挂载位置无关）。 */
dialog.wh-dialog {
  margin: auto;
  width: min(92vw, 26rem); max-height: min(86vh, 40rem); overflow: auto;
  padding: 1.3rem 1.5rem;
  border: 1px solid var(--glass-border); border-radius: 1.25rem;
  color: var(--text);
  /* 近实体的表面色：半透明玻璃浮在遮罩上会跟背景糊在一起 */
  background: rgba(250, 250, 253, 0.96);
  box-shadow: 0 18px 50px rgba(0, 0, 0, 0.28);
}
dialog.wh-dialog.theme-dark { background: rgba(24, 27, 40, 0.96); }
/* 滚动不链到对话框后面的页面（渐进增强；Safari 不支持时仍由 showModal 阻止交互） */
dialog.wh-dialog:modal { overscroll-behavior: contain; }
/* 遮罩：删除是不可撤销操作，用比浏览弹窗更深的遮罩把注意力收拢到对话框 */
dialog.wh-dialog::backdrop {
  background: rgba(15, 20, 35, 0.45);
  overflow: hidden;
  overscroll-behavior: contain;
}
.wh-dialog h2 { margin: 0 0 0.5rem; font-size: 1rem; }
.wh-dialog p { margin: 0; font-size: 0.85rem; line-height: 1.65; }
.wh-dialog .wh-form-actions { margin-top: 1.2rem; justify-content: flex-end; }
.wh-dialog button {
  font: inherit; font-size: 0.82rem;
  border: 1px solid var(--glass-border); border-radius: 14px; padding: 0.55rem 1.05rem;
  cursor: pointer; color: var(--text); background: var(--glass);
}
.wh-dialog button:hover { background: var(--glass-press); }
.wh-dialog-danger { color: var(--bad) !important; border-color: var(--bad-border) !important; }
</style>
