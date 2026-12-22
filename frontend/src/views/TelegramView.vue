<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { telegramApi, type PendingChat, type TelegramStatus } from '../api'
import Icon from '../components/Icon.vue'
import { createThrottled, SSE_FALLBACK_POLL_MS, subscribeEvents } from '../events'
import { useI18n } from '../i18n'
import { isConnectivityKind, pollErrorKey } from '../telegramPoll'
import { parseChatId, sanitizeChatIdInput } from '../validation'

const { t } = useI18n()

// 后端 telegram 事件 payload（事件到达 = 触发刷新，本地不做增量状态合并，pending 增删除外）
type TelegramEvent =
  | { kind: 'pending_chat'; chat: PendingChat }
  | { kind: 'pending_chat_removed'; chat_id: number }
  | { kind: 'status_changed' }

const status = ref<TelegramStatus | null>(null)
const busy = ref(false)
const error = ref('')
const info = ref('') // 成功提示（保存/迁移/测试）
const statusError = ref('') // 连续失败达到上限后的错误信息（非空即展示错误面板）
let statusTimer: number | null = null
let pendingTimer: number | null = null // 兜底轮询 setTimeout 句柄
let pendingActive = false // 兜底轮询是否处于活跃（configured && visible）
let statusFailCount = 0
const STATUS_MAX_FAILS = 3

// 配置表单（working copy；保存 = PUT 整体替换 token + chat_ids）
const tokenInput = ref('')
const chatIds = ref<number[]>([])
const newChatId = ref('')
const formDirty = ref(false) // 用户已编辑 chat 列表后，状态轮询不再覆盖 working copy

const pendingChats = ref<PendingChat[]>([])
const pendingBusyId = ref<number | null>(null)

// 视图状态：loading / error / main
const view = computed(() => {
  if (statusError.value) return 'error'
  if (status.value === null) return 'loading'
  return 'main'
})

// 状态徽标三态：运行中 / 未配置 / 轮询异常（已停止为兜底）
const badge = computed(() => {
  const s = status.value
  if (!s || !s.configured) return { key: 'v.tg.state.unconfigured', cls: 'warn' }
  if (s.last_poll_error) return { key: 'v.tg.state.pollError', cls: 'bad' }
  if (s.running) return { key: 'v.tg.state.running', cls: 'ok' }
  return { key: 'v.tg.state.stopped', cls: 'warn' }
})

// 轮询错误：后端只回传稳定原因码 kind（+ 类名 type 作技术细节），页面按当前语种本地化；
// 原始异常消息可能含 /bot<token>/ 路径，后端从不回传，这里也从不展示。
const pollError = computed(() => status.value?.last_poll_error ?? null)
const pollErrorText = computed(() =>
  t(pollErrorKey(pollError.value?.kind), { code: pollError.value?.error_code ?? '' }),
)
// 代理提示只对连接层原因有意义：未配置代理 → 建议配置；已配置仍失败 → 排查代理本身
const pollHintKey = computed(() => {
  const e = pollError.value
  if (!e || !isConnectivityKind(e.kind)) return ''
  if (status.value?.proxy_configured === true) return 'v.tg.pollErrorViaProxy'
  if (status.value?.proxy_configured === false) return 'v.tg.pollErrorNoProxy'
  return ''
})

// 契约修订：已配置时 token 留空 = 保持现有 token（仅更新 chat_ids），保存不禁用；
// 仅未配置（首次配置）且未填 token 时禁用
const canSave = computed(() => {
  if (busy.value) return false
  return status.value?.configured ? true : tokenInput.value.trim().length > 0
})
const canTest = computed(
  () => !!status.value?.configured && status.value.allowed_chats.length > 0 && !busy.value,
)

function syncFormFromStatus() {
  chatIds.value = [...(status.value?.allowed_chats ?? [])]
  formDirty.value = false
}

async function refreshStatus() {
  try {
    status.value = await telegramApi.getStatus()
    statusFailCount = 0
    statusError.value = ''
    if (!formDirty.value) syncFormFromStatus()
    updatePendingPolling()
  } catch (e: any) {
    // 401 时 api 层已统一跳转 /login，这里只需处理非 401 的持续失败
    statusFailCount++
    if (statusFailCount >= STATUS_MAX_FAILS) stopStatusPolling()
    if (statusFailCount >= STATUS_MAX_FAILS && !statusError.value) {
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
  stopStatusPolling()
  statusTimer = window.setInterval(refreshStatus, 3000)
}

// ---------- pending chat 自动发现：SSE 实时事件为主，30s 兜底轮询为辅 ----------
// 兜底轮询仅在 token 已配置且页面可见时排程；SSE 事件到达即重置计时器——
// 因此实际拉取只发生在"距最后一次事件/刷新超过 SSE_FALLBACK_POLL_MS"或 SSE 断线期间。

async function refreshPending() {
  if (!status.value?.configured) return
  try {
    pendingChats.value = await telegramApi.listPendingChats()
  } catch {
    /* 单次轮询失败忽略 */
  }
}

function schedulePendingPoll() {
  if (pendingTimer !== null) clearTimeout(pendingTimer)
  pendingTimer = window.setTimeout(() => {
    pendingTimer = null
    void refreshPending()
    if (pendingActive) schedulePendingPoll()
  }, SSE_FALLBACK_POLL_MS)
}

function updatePendingPolling() {
  const need = !!status.value?.configured && document.visibilityState === 'visible'
  if (need && !pendingActive) {
    pendingActive = true
    void refreshPending() // 进入活跃态先拉一次，兜底计时器随后排程
    schedulePendingPoll()
  } else if (!need && pendingActive) {
    pendingActive = false
    if (pendingTimer !== null) {
      clearTimeout(pendingTimer)
      pendingTimer = null
    }
  }
}

// status_changed 用节流包装触发 GET 刷新，避免事件风暴；其余操作后刷新仍走各自现有 GET 逻辑
const throttledStatusRefresh = createThrottled(refreshStatus, 1000)

function onTelegramEvent(data: unknown) {
  const ev = data as TelegramEvent
  if (ev?.kind === 'pending_chat' && ev.chat) {
    if (!pendingChats.value.some((p) => p.chat_id === ev.chat.chat_id)) {
      pendingChats.value = [...pendingChats.value, ev.chat]
    }
    schedulePendingPoll() // 事件到达即重置兜底计时器
  } else if (ev?.kind === 'pending_chat_removed') {
    pendingChats.value = pendingChats.value.filter((p) => p.chat_id !== ev.chat_id)
    schedulePendingPoll()
  } else if (ev?.kind === 'status_changed') {
    throttledStatusRefresh.call()
  }
}

function onVisibilityChange() {
  updatePendingPolling()
}

// ---------- 操作 ----------

async function saveConfig() {
  error.value = ''
  info.value = ''
  if (!status.value?.configured && !tokenInput.value.trim()) {
    error.value = t('v.tg.tokenRequired')
    return
  }
  busy.value = true
  try {
    // token 留空时传 undefined（JSON 序列化即省略该字段）= 后端保持现有 token
    await telegramApi.saveConfig(tokenInput.value.trim() || undefined, chatIds.value)
    tokenInput.value = ''
    info.value = t('v.tg.saved')
    await refreshStatus()
    syncFormFromStatus()
  } catch (e: any) {
    error.value = e.message
  } finally {
    busy.value = false
  }
}

async function migrate() {
  error.value = ''
  info.value = ''
  busy.value = true
  try {
    await telegramApi.migrateLegacyFile()
    info.value = t('v.tg.migrated')
    await refreshStatus()
  } catch (e: any) {
    error.value = e.message
  } finally {
    busy.value = false
  }
}

async function sendTest() {
  error.value = ''
  info.value = ''
  busy.value = true
  try {
    // 后端 200 但 status=failed：部分/全部 chat 发送失败（网络不通等），不能报成功
    const result = await telegramApi.sendTest()
    if (result.status === 'failed') {
      error.value = t('v.tg.testFailed', { chats: result.failed.join(', ') })
    } else {
      info.value = t('v.tg.testOk')
    }
  } catch (e: any) {
    error.value = e.message
  } finally {
    busy.value = false
  }
}

// chat_id 只接受数字（可带前导 -）：输入即过滤非法字符，解析不出来时「添加」禁用
const parsedChatId = computed(() => parseChatId(newChatId.value))
const chatIdInvalid = computed(() => newChatId.value.length > 0 && parsedChatId.value === null)
function onChatIdInput(e: Event): void {
  const el = e.target as HTMLInputElement
  const clean = sanitizeChatIdInput(el.value)
  if (clean !== el.value) el.value = clean
  newChatId.value = clean
}
function addChat() {
  error.value = ''
  const id = parsedChatId.value
  if (id === null) {
    if (newChatId.value) error.value = t('v.tg.invalidChatId')
    return
  }
  if (!chatIds.value.includes(id)) chatIds.value.push(id)
  newChatId.value = ''
  formDirty.value = true
}

function removeChat(id: number) {
  chatIds.value = chatIds.value.filter((c) => c !== id)
  formDirty.value = true
}

async function resolvePending(chatId: number, action: 'allow' | 'deny') {
  error.value = ''
  pendingBusyId.value = chatId
  try {
    await telegramApi.resolvePendingChat(chatId, action)
    pendingChats.value = pendingChats.value.filter((p) => p.chat_id !== chatId)
    await refreshStatus()
    if (action === 'allow') syncFormFromStatus() // allow 已改 allowed 列表，刷新表单 working copy
  } catch (e: any) {
    error.value = e.message
  } finally {
    pendingBusyId.value = null
  }
}

function formatTime(iso: string | null): string {
  if (!iso) return ''
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString()
}

let unsubTelegram: (() => void) | null = null

onMounted(() => {
  refreshStatus()
  statusTimer = window.setInterval(refreshStatus, 3000)
  document.addEventListener('visibilitychange', onVisibilityChange)
  unsubTelegram = subscribeEvents('telegram', onTelegramEvent)
})
onUnmounted(() => {
  stopStatusPolling()
  throttledStatusRefresh.cancel()
  unsubTelegram?.()
  if (pendingTimer !== null) clearTimeout(pendingTimer)
  document.removeEventListener('visibilitychange', onVisibilityChange)
})
</script>

<template>
  <h1><Icon name="telegram" :size="20" style="vertical-align: -3px" /> {{ t('v.tg.title') }}</h1>
  <div class="notice" style="margin: 0.4rem 0 1rem">{{ t('v.tg.subtitle') }}</div>

  <div v-if="error" class="error-box" style="margin-bottom: 1rem">{{ error }}</div>
  <div v-if="info" class="notice" style="margin-bottom: 1rem">{{ info }}</div>

  <!-- 查询失败（连续失败已停止轮询） -->
  <div v-if="view === 'error'" class="glass panel">
    <span class="state-badge bad">{{ t('v.tg.statusError') }}</span>
    <p v-if="statusError" style="margin: 0.7rem 0; font-size: 0.8rem; color: var(--text-dim)">
      {{ statusError }}
    </p>
    <div style="margin-top: 0.9rem">
      <button class="btn primary" @click="retryStatus">{{ t('v.tg.retryStatus') }}</button>
    </div>
  </div>

  <!-- 加载中 -->
  <div v-else-if="view === 'loading'" class="glass panel">{{ t('v.tg.loading') }}</div>

  <template v-else-if="status">
    <!-- 未配置：BotFather 引导 -->
    <div v-if="!status.configured" class="glass panel" style="margin-bottom: 1rem">
      <span class="state-badge warn">{{ t('v.tg.state.unconfigured') }}</span>
      <h3 style="margin: 0.8rem 0 0.4rem">{{ t('v.tg.setupTitle') }}</h3>
      <ol style="margin: 0; padding-left: 1.2rem; line-height: 1.9; font-size: 0.85rem">
        <li>{{ t('v.tg.setup1') }}</li>
        <li>{{ t('v.tg.setup2') }}</li>
        <li>{{ t('v.tg.setup3') }}</li>
      </ol>
    </div>

    <div class="row2" style="align-items: stretch">
      <!-- 状态卡 -->
      <div class="glass panel">
        <h3>
          <span class="state-badge" :class="badge.cls">{{ t(badge.key) }}</span>
        </h3>
        <table style="width: 100%; font-size: 0.82rem">
          <tbody>
            <tr>
              <td style="color: var(--text-dim)">{{ t('v.tg.source') }}</td>
              <td>{{ t('v.tg.source.' + status.config_source) }}</td>
            </tr>
            <tr v-if="status.configured">
              <td style="color: var(--text-dim)">{{ t('v.tg.tokenLabel') }}</td>
              <td><code>{{ status.token_masked }}</code></td>
            </tr>
            <tr v-if="status.last_inbound_at">
              <td style="color: var(--text-dim)">{{ t('v.tg.lastInbound') }}</td>
              <td>{{ formatTime(status.last_inbound_at) }}</td>
            </tr>
            <tr v-if="status.last_poll_error">
              <td style="color: var(--text-dim)">{{ t('v.tg.lastPollError') }}</td>
              <td>
                {{ pollErrorText }}
                <span
                  style="color: var(--text-dim)"
                  :title="status.last_poll_error.type"
                >
                  · {{ formatTime(status.last_poll_error.at) }}
                </span>
                <div style="font-size: 0.75rem; color: var(--text-dim); margin-top: 0.2rem">
                  {{
                    t('v.tg.pollErrorRetrying', {
                      failures: status.last_poll_error.failures,
                      seconds: Math.ceil(status.last_poll_error.retry_in),
                    })
                  }}
                </div>
                <div v-if="pollHintKey" style="font-size: 0.75rem; margin-top: 0.2rem">
                  {{ t(pollHintKey) }}
                </div>
              </td>
            </tr>
          </tbody>
        </table>

        <!-- 旧文件迁移提示 -->
        <template v-if="status.config_source === 'file'">
          <p style="font-size: 0.8rem; color: var(--text-dim); line-height: 1.7">
            {{ t('v.tg.fileNotice') }}
          </p>
          <button class="btn primary" :disabled="busy" @click="migrate">
            <Icon name="migrate" :size="15" /> {{ t('v.tg.migrate') }}
          </button>
        </template>

        <!-- 测试消息 -->
        <div style="margin-top: 1rem; display: flex; align-items: center; gap: 0.6rem; flex-wrap: wrap">
          <button class="btn" :disabled="!canTest" @click="sendTest">
            {{ busy ? t('v.tg.testing') : t('v.tg.test') }}
          </button>
          <span v-if="!canTest" style="font-size: 0.75rem; color: var(--text-dim)">
            {{ t('v.tg.testDisabledHint') }}
          </span>
        </div>
      </div>

      <!-- 配置表单：token 整体替换 + chat 列表管理（真实 <form>：label/for + autocomplete，
           保存为 submit；chat_id 添加为 type=button，输入框内 Enter 只添加不提交） -->
      <form class="glass panel" aria-labelledby="tg-config-title" @submit.prevent="saveConfig">
        <h3 id="tg-config-title">{{ t('v.tg.configTitle') }}</h3>
        <label class="field-label" for="tg-token" style="margin-top: 0.25rem">{{ t('v.tg.tokenLabel') }}</label>
        <input
          id="tg-token"
          v-model="tokenInput"
          class="input"
          type="password"
          name="token"
          autocomplete="off"
          :placeholder="
            status.configured && status.token_masked
              ? status.token_masked
              : t('v.tg.tokenPlaceholderNew')
          "
          style="width: 100%"
        />
        <p style="font-size: 0.75rem; color: var(--text-dim); line-height: 1.6; margin: 0.4rem 0 0.9rem">
          {{ status.configured ? t('v.tg.tokenKeepHint') : t('v.tg.tokenReplaceHint') }}
        </p>

        <div class="field-label" style="margin-top: 0.25rem">{{ t('v.tg.chatsLabel') }}</div>
        <div
          v-if="chatIds.length > 0"
          style="display: flex; flex-wrap: wrap; gap: 0.4rem; margin-top: 0.4rem"
        >
          <span v-for="id in chatIds" :key="id" class="chat-chip">
            <code>{{ id }}</code>
            <button type="button" class="chip-x" :title="t('v.tg.chatRemove')" :aria-label="`${t('v.tg.chatRemove')} ${id}`" @click="removeChat(id)">
              <Icon name="x" :size="12" />
            </button>
          </span>
        </div>
        <p v-else style="font-size: 0.78rem; color: var(--text-dim); margin: 0.4rem 0">
          {{ t('v.tg.chatsEmpty') }}
        </p>
        <label class="field-label" for="tg-chat-id" style="margin-top: 0.4rem">{{ t('v.tg.chatIdLabel') }}</label>
        <div style="display: flex; gap: 0.5rem; margin-top: 0.15rem">
          <input
            id="tg-chat-id"
            v-model="newChatId"
            class="input"
            type="text"
            name="chat-id"
            inputmode="numeric"
            autocomplete="off"
            :placeholder="t('v.tg.chatAddPlaceholder')"
            :aria-invalid="chatIdInvalid"
            :aria-describedby="chatIdInvalid ? 'tg-chat-id-hint tg-chat-id-error' : 'tg-chat-id-hint'"
            style="flex: 1"
            @input="onChatIdInput"
            @keydown.enter.prevent.stop="addChat"
          />
          <button type="button" class="btn" :disabled="parsedChatId === null" @click="addChat">{{ t('v.tg.chatAdd') }}</button>
        </div>
        <div id="tg-chat-id-hint" class="field-hint">{{ t('v.tg.chatIdHint') }}</div>
        <div v-if="chatIdInvalid" id="tg-chat-id-error" class="field-error">{{ t('v.tg.invalidChatId') }}</div>

        <div style="margin-top: 1rem">
          <button type="submit" class="btn primary" :disabled="!canSave" :title="canSave ? '' : t('v.tg.tokenRequired')">
            <Icon name="check" :size="15" /> {{ t('v.tg.save') }}
          </button>
        </div>
      </form>
    </div>

    <!-- chat_id 自动发现面板（token 已配置时显示并轮询） -->
    <div v-if="status.configured" class="glass panel" style="margin-top: 1rem">
      <h3>{{ t('v.tg.pendingTitle') }}</h3>
      <!-- 发现依赖 getUpdates 轮询：连不上 Telegram 时消息永远到不了 bot，必须说清楚 -->
      <p v-if="pollError" class="notice" style="margin: 0.4rem 0 0.8rem">
        {{ t('v.tg.pendingBlocked') }}
      </p>
      <p v-if="status.allowed_chats.length === 0" class="notice" style="margin: 0.4rem 0 0.8rem">
        {{ t('v.tg.pendingGuide') }}
      </p>
      <div
        v-if="pendingChats.length > 0"
        style="display: flex; flex-direction: column; gap: 0.5rem; margin-top: 0.6rem"
      >
        <div
          v-for="p in pendingChats"
          :key="p.chat_id"
          style="display: flex; align-items: center; gap: 0.6rem; flex-wrap: wrap"
        >
          <code>{{ p.chat_id }}</code>
          <span style="font-size: 0.85rem">{{ p.name }}</span>
          <span style="font-size: 0.75rem; color: var(--text-dim)">{{ formatTime(p.first_seen_at) }}</span>
          <span style="flex: 1"></span>
          <button
            class="btn primary"
            :disabled="pendingBusyId !== null"
            @click="resolvePending(p.chat_id, 'allow')"
          >
            {{ t('v.tg.pendingAllow') }}
          </button>
          <button class="btn" :disabled="pendingBusyId !== null" @click="resolvePending(p.chat_id, 'deny')">
            {{ t('v.tg.pendingDeny') }}
          </button>
        </div>
      </div>
      <p v-else-if="status.allowed_chats.length > 0" style="font-size: 0.8rem; color: var(--text-dim)">
        {{ t('v.tg.pendingEmpty') }}
      </p>
    </div>
  </template>
</template>

<style scoped>
.chat-chip {
  display: inline-flex;
  align-items: center;
  gap: 0.3rem;
  padding: 0.2rem 0.3rem 0.2rem 0.6rem;
  border-radius: 999px;
  background: rgba(128, 128, 128, 0.14);
  font-size: 0.78rem;
}
.chip-x {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 18px;
  height: 18px;
  border: none;
  border-radius: 999px;
  background: transparent;
  color: var(--text-dim);
  cursor: pointer;
  padding: 0;
}
.chip-x:hover {
  color: var(--text);
  background: rgba(128, 128, 128, 0.2);
}
</style>
