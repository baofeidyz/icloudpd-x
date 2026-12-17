<script setup lang="ts">
import { computed, ref, onMounted, onUnmounted } from 'vue'
import { useRouter } from 'vue-router'
import { api } from '../api'
import Icon from '../components/Icon.vue'
import { useI18n } from '../i18n'

const { t } = useI18n()
const router = useRouter()

interface TsStatus {
  available: boolean
  reason?: 'disabled' | 'permission' | 'no-socket' | 'unsupported-host'
  detail?: string
  mode: string
  running?: boolean
  backend_state?: string
  ipv4?: string | null
  dns_name?: string | null
  tailnet?: string | null
  serve?: { enabled: boolean | null; url?: string | null }
}

interface LoginSnap {
  session_id: string
  state: 'pending' | 'waiting-url' | 'url-ready' | 'running' | 'failed'
  url?: string
  error?: string
  elapsed?: number
}

const status = ref<TsStatus | null>(null)
const loginSnap = ref<LoginSnap | null>(null)
const busy = ref(false)
const copied = ref(false)
const error = ref('')
const statusError = ref('') // 连续失败达到上限后的错误信息（非空即展示错误面板）
let statusTimer: number | null = null
let pollTimer: number | null = null
let statusFailCount = 0
const STATUS_MAX_FAILS = 3

// 视图状态：loading / error / unavailable / login / running
const view = computed(() => {
  if (statusError.value) return 'error'
  if (status.value === null) return 'loading'
  if (!status.value.available) return 'unavailable'
  if (loginSnap.value && loginSnap.value.state !== 'running' && loginSnap.value.state !== 'failed')
    return 'login'
  if (status.value.running) return 'running'
  return 'login' // 未登录（含上次登录失败的展示态）
})

const unavailText = computed(() => {
  const reason = status.value?.reason
  if (reason === 'disabled') return t('v.ts.disabled')
  if (reason === 'permission') return t('v.ts.permission')
  return t('v.ts.noSocket')
})

async function refreshStatus() {
  try {
    status.value = await api.get<TsStatus>('/api/v1/tailscale/status')
    statusFailCount = 0
    statusError.value = ''
    // 非 Docker 部署：整个模块不应出现，回仪表盘
    if (status.value.reason === 'unsupported-host') {
      router.replace('/')
    }
  } catch (e: any) {
    // 401 时 api 层已统一跳转 /login，这里只需处理非 401 的持续失败
    statusFailCount++
    if (statusFailCount >= STATUS_MAX_FAILS) {
      stopStatusPolling()
      statusError.value = e?.message || ''
    }
  }
}

function stopStatusPolling() {
  if (statusTimer !== null) {
    clearInterval(statusTimer)
    statusTimer = null
  }
}

async function retryStatus() {
  statusError.value = ''
  statusFailCount = 0
  await refreshStatus()
  // 成功与否 refreshStatus 内部已记录；恢复轮询（若再次连续失败会自动停）
  stopStatusPolling()
  statusTimer = window.setInterval(refreshStatus, 3000)
}

function stopPolling() {
  if (pollTimer !== null) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

async function pollLogin() {
  if (!loginSnap.value) return
  try {
    const snap = await api.get<LoginSnap>('/api/v1/tailscale/login/poll')
    loginSnap.value = snap
    if (snap.state === 'running') {
      stopPolling()
      loginSnap.value = null
      await refreshStatus()
    } else if (snap.state === 'failed') {
      stopPolling()
    }
  } catch {
    /* 单次轮询失败忽略 */
  }
}

async function startLogin() {
  error.value = ''
  busy.value = true
  try {
    loginSnap.value = await api.post<LoginSnap>('/api/v1/tailscale/login')
    stopPolling()
    pollTimer = window.setInterval(pollLogin, 2000)
    await pollLogin()
  } catch (e: any) {
    error.value = e.message
  } finally {
    busy.value = false
  }
}

function cancelLogin() {
  stopPolling()
  loginSnap.value = null
}

async function doLogout() {
  if (!window.confirm(t('v.ts.logoutConfirm'))) return
  error.value = ''
  busy.value = true
  try {
    await api.post('/api/v1/tailscale/logout')
    await refreshStatus()
  } catch (e: any) {
    error.value = e.message
  } finally {
    busy.value = false
  }
}

async function setServe(enabled: boolean) {
  error.value = ''
  busy.value = true
  try {
    await api.post('/api/v1/tailscale/serve', { enabled })
    await refreshStatus()
  } catch (e: any) {
    error.value = e.message
  } finally {
    busy.value = false
  }
}

async function copyUrl() {
  const url = loginSnap.value?.url
  if (!url) return
  try {
    await navigator.clipboard.writeText(url)
    copied.value = true
    window.setTimeout(() => (copied.value = false), 1500)
  } catch {
    /* 剪贴板不可用：用户可手动选择链接文本 */
  }
}

onMounted(() => {
  refreshStatus()
  statusTimer = window.setInterval(refreshStatus, 3000)
})
onUnmounted(() => {
  stopPolling()
  stopStatusPolling()
})
</script>

<template>
  <h1><Icon name="tailscale" :size="20" style="vertical-align: -3px" /> {{ t('v.ts.title') }}</h1>
  <div class="notice" style="margin: 0.4rem 0 1rem">{{ t('v.ts.subtitle') }}</div>

  <div v-if="error" class="error-box" style="margin-bottom: 1rem">{{ error }}</div>

  <!-- 查询失败（连续失败已停止轮询） -->
  <div v-if="view === 'error'" class="glass panel">
    <span class="state-badge bad">{{ t('v.ts.statusError') }}</span>
    <p v-if="statusError" style="margin: 0.7rem 0; font-size: 0.8rem; color: var(--text-dim)">
      {{ statusError }}
    </p>
    <div style="margin-top: 0.9rem">
      <button class="btn primary" @click="retryStatus">{{ t('v.ts.retryStatus') }}</button>
    </div>
  </div>

  <!-- 加载中 -->
  <div v-else-if="view === 'loading'" class="glass panel">{{ t('v.ts.loading') }}</div>

  <!-- 不可用：模式化修复指引 -->
  <div v-else-if="view === 'unavailable'" class="glass panel">
    <span class="state-badge warn">unavailable</span>
    <p style="margin: 0.8rem 0 0; line-height: 1.7">{{ unavailText }}</p>
  </div>

  <!-- 登录流程：等待 URL / 展示 URL / 失败重试 -->
  <div v-else-if="view === 'login' && loginSnap && loginSnap.state !== 'failed'" class="glass panel">
    <template v-if="loginSnap.state === 'url-ready' && loginSnap.url">
      <p style="line-height: 1.7">{{ t('v.ts.loginUrlHint') }}</p>
      <div class="code-block">{{ loginSnap.url }}</div>
      <div style="display: flex; gap: 0.6rem; margin-top: 0.8rem; flex-wrap: wrap">
        <a class="btn primary" :href="loginSnap.url" target="_blank" rel="noopener">
          {{ t('v.ts.openUrl') }}
        </a>
        <button class="btn" @click="copyUrl">
          {{ copied ? t('v.ts.copied') : t('v.ts.copyUrl') }}
        </button>
        <button class="btn" @click="cancelLogin">{{ t('v.ts.cancel') }}</button>
      </div>
      <span class="state-badge warn" style="margin-top: 0.9rem">{{ t('v.ts.loginPending') }}</span>
    </template>
    <template v-else>
      <span class="state-badge warn">{{ t('v.ts.loginPending') }}</span>
      <button class="btn" style="margin-left: 0.6rem" @click="cancelLogin">
        {{ t('v.ts.cancel') }}
      </button>
    </template>
  </div>

  <!-- 登录失败 -->
  <div v-else-if="view === 'login' && loginSnap && loginSnap.state === 'failed'" class="glass panel">
    <span class="state-badge bad">{{ t('v.ts.loginFailed') }}</span>
    <p v-if="loginSnap.error" style="margin: 0.7rem 0; font-size: 0.8rem; color: var(--text-dim)">
      {{ loginSnap.error }}
    </p>
    <button class="btn primary" @click="startLogin">{{ t('v.ts.retry') }}</button>
  </div>

  <!-- 未登录初始态 -->
  <div v-else-if="view === 'login'" class="glass panel">
    <span class="state-badge warn">{{ t('v.ts.notLoggedIn') }}</span>
    <div style="margin-top: 0.9rem">
      <button class="btn primary" :disabled="busy" @click="startLogin">
        <Icon name="key" :size="15" /> {{ t('v.ts.login') }}
      </button>
    </div>
  </div>

  <!-- 已登录 -->
  <div v-else-if="view === 'running' && status" class="row2">
    <div class="glass panel">
      <h3>{{ t('v.ts.title') }}</h3>
      <table style="width: 100%; font-size: 0.82rem">
        <tbody>
          <tr>
            <td style="color: var(--text-dim)">{{ t('v.ts.mode') }}</td>
            <td>
              <span class="state-badge ok">
                {{ status.mode === 'external' ? t('v.ts.mode.external') : t('v.ts.mode.builtin') }}
              </span>
            </td>
          </tr>
          <tr>
            <td style="color: var(--text-dim)">{{ t('v.ts.ip') }}</td>
            <td>{{ status.ipv4 || t('v.ts.unknown') }}</td>
          </tr>
          <tr>
            <td style="color: var(--text-dim)">{{ t('v.ts.dns') }}</td>
            <td>{{ status.dns_name || t('v.ts.unknown') }}</td>
          </tr>
          <tr v-if="status.tailnet">
            <td style="color: var(--text-dim)">{{ t('v.ts.tailnet') }}</td>
            <td>{{ status.tailnet }}</td>
          </tr>
        </tbody>
      </table>
      <div style="margin-top: 1rem">
        <button class="btn" :disabled="busy" @click="doLogout">{{ t('v.ts.logout') }}</button>
      </div>
    </div>

    <div class="glass panel">
      <h3>{{ t('v.ts.serve') }}</h3>
      <template v-if="status.mode === 'external'">
        <p style="font-size: 0.8rem; color: var(--text-dim); line-height: 1.7">
          {{ t('v.ts.serve.externalUnsupported') }}
        </p>
      </template>
      <template v-else>
        <span class="state-badge" :class="status.serve?.enabled ? 'ok' : 'warn'">
          {{ status.serve?.enabled ? t('v.ts.serve.on') : t('v.ts.serve.off') }}
        </span>
        <code v-if="status.serve?.url" class="serve-url">{{ status.serve.url }}</code>
        <div style="display: flex; gap: 0.6rem; margin-top: 1rem">
          <button
            v-if="!status.serve?.enabled"
            class="btn primary"
            :disabled="busy"
            @click="setServe(true)"
          >
            {{ t('v.ts.serve.enable') }}
          </button>
          <button v-else class="btn" :disabled="busy" @click="setServe(false)">
            {{ t('v.ts.serve.disable') }}
          </button>
        </div>
      </template>
    </div>
  </div>
</template>

<style scoped>
.code-block {
  padding: 0.55rem 0.75rem;
  border-radius: 8px;
  background: rgba(128, 128, 128, 0.12);
  font-size: 0.78rem;
  word-break: break-all;
  user-select: all;
}
.serve-url {
  display: block;
  margin-top: 0.7rem;
  font-size: 0.75rem;
  color: var(--text-dim);
  word-break: break-all;
  user-select: all;
}
</style>
