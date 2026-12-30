<script setup lang="ts">
import { ref, watch, onMounted, onUnmounted } from 'vue'
import { onBeforeRouteLeave } from 'vue-router'
import { api } from '../api'
import { accountLabel, accounts as storeAccounts } from '../accountStore'
import { createThrottled, SSE_FALLBACK_POLL_MS, subscribeEvents } from '../events'
import { loginAccount, loginMessage, type AuthAccount } from '../cloudAuthStatus'
import Icon from '../components/Icon.vue'
import ScopeEditor from '../components/ScopeEditor.vue'
import LayoutEditor from '../components/LayoutEditor.vue'
import PhotoSizeEditor from '../components/PhotoSizeEditor.vue'
import { useI18n } from '../i18n'

const { t, locale } = useI18n()

const username = ref('')
const password = ref('')
// 中文界面默认勾选云上贵州（cn 域登录）；用户可手动取消，切回中文时恢复默认勾选
const isGuizhou = ref(locale.value === 'zh-Hans')
watch(locale, (l) => {
  if (l === 'zh-Hans') isGuizhou.value = true
})
const digits = ref<string[]>(Array(6).fill(''))
const codeInputs = ref<HTMLInputElement[]>([])
let revision = 0
const message = ref('')
const error = ref('')
// 轮询治理：不再 3s 盲轮询。SSE snapshot（建连/重连）事件驱动节流刷新 + 30s 兜底；
// 仅登录流程 pending（提交后到终态前）保持 3s 短轮询（后端暂无 auth 专属事件）。
const loginPending = ref(false)
let fallbackTimer: number | null = null
let shortTimer: number | null = null
let unsubSnapshot: (() => void) | null = null
const throttledRefresh = createThrottled(refresh, 1000)

function setShortPolling(on: boolean) {
  if (on && shortTimer === null) shortTimer = window.setInterval(refresh, 3000)
  if (!on && shortTimer !== null) {
    clearInterval(shortTimer)
    shortTimer = null
  }
}
watch(loginPending, setShortPolling)
// 第二步（2FA 输入区）只在后端真的要求验证码时才展开
const mfaActive = ref(false)
// 多账号体系：账号清单来自全局 accountStore（与顶栏/守卫共享同一请求）+ 当前登录流程针对的账号
const accounts = ref<AuthAccount[]>(storeAccounts.value)
const activeAccountId = ref<number | null>(null)
// SMS 2FA 备用通道：可信号码列表 + 当前选择的号码（push 不可用时）
const phones = ref<Array<{ id: number; obfuscated_number: string }>>([])
const selectedPhoneId = ref<number | null>(null)
const smsSent = ref(false)

// 后端可解析的登录失败错误码（real.py login_error_code）→ 本地语言文案；
// 未识别的码回退显示后端详情（login_error，已脱敏）
const LOGIN_ERR_KEYS = new Set(['INVALID_CREDENTIALS', 'SRP_INIT_REFUSED', 'SERVICE_UNAVAILABLE'])

function applyStatus(st: string, next?: string, loginError?: string, loginErrorCode?: string) {
  // 登录失败（如密码错误）：优先按错误码显示本地化原因，收回 2FA 区
  if (st === 'ERROR' || (loginError && st !== 'AUTHENTICATED')) {
    error.value =
      loginErrorCode && LOGIN_ERR_KEYS.has(loginErrorCode)
        ? t(`auth.err.${loginErrorCode}`)
        : loginError || t('auth.loginFailed')
    message.value = ''
    mfaActive.value = false
    loginPending.value = false // 终态：撤短轮询
    return
  }
  const n = next ?? ''
  if (st === 'PENDING_MFA') {
    if (!mfaActive.value) {
      mfaActive.value = true
      message.value = n === 'mfa_sms_available' ? 'auth.mfaSmsAvailable' : 'auth.mfaPushed'
      password.value = '' // 密码已被后端接受并落盘，明文不留内存
      loginPending.value = false // 等用户输入验证码，无需短轮询
    }
    loadPhones(n)
  } else if (st === 'AUTHENTICATED') {
    message.value = ''
    error.value = ''
    password.value = ''
    mfaActive.value = false // 登录成功：收回 2FA 输入区
    loginPending.value = false // 终态：撤短轮询
  } else {
    mfaActive.value = false
    loginPending.value = st === 'CONNECTING'
    message.value = ''
  }
}

const code = ref('')

// next 信号变化时加载可信号码（mfa_sms_available = SMS 备用通道可用）
async function loadPhones(next?: string) {
  if (next !== 'mfa_sms_available') {
    phones.value = []
    return
  }
  try {
    const r = await api.get<{ phones: Array<{ id: number; obfuscated_number: string }>; supported: boolean }>(
      `/api/v1/auth/phones${activeAccountId.value ? `?account_id=${activeAccountId.value}` : ''}`,
    )
    phones.value = r.phones
    if (r.phones.length && selectedPhoneId.value === null) {
      selectedPhoneId.value = r.phones[0].id
    }
  } catch {
    phones.value = []
  }
}

async function sendSmsCode() {
  error.value = ''
  if (selectedPhoneId.value === null) return
  try {
    await api.post('/api/v1/auth/sms', {
      device_id: selectedPhoneId.value,
      account_id: activeAccountId.value,
    })
    smsSent.value = true
    message.value = 'auth.smsSent'
  } catch (e: any) {
    error.value = e.message
  }
}

function onDigit(i: number, e: Event) {
  const el = e.target as HTMLInputElement
  const v = el.value.replace(/\D/g, '')
  digits.value[i] = v.slice(-1)
  el.value = digits.value[i]
  code.value = digits.value.join('')
  if (digits.value[i] && i < 5) codeInputs.value[i + 1]?.focus()
}

function onKeydown(i: number, e: KeyboardEvent) {
  if (e.key === 'Backspace' && !digits.value[i] && i > 0) {
    codeInputs.value[i - 1]?.focus()
  }
}

function onPaste(e: ClipboardEvent) {
  const text = (e.clipboardData?.getData('text') ?? '').replace(/\D/g, '').slice(0, 6)
  if (!text) return
  e.preventDefault()
  for (let i = 0; i < 6; i++) digits.value[i] = text[i] ?? ''
  code.value = digits.value.join('')
  codeInputs.value[Math.min(text.length, 5)]?.focus()
}

// 徽标、提示和验证码输入区共用逐账号快照，忽略提交之前发出的旧轮询。
async function refresh() {
  const request = ++revision
  try {
    const s = await api.get<{ accounts: AuthAccount[]; login_error?: string }>('/api/v1/auth/status')
    if (request !== revision) return
    accounts.value = s.accounts
    storeAccounts.value = s.accounts
    const account = loginAccount(s.accounts, activeAccountId.value)
    if (!account) {
      mfaActive.value = false
      loginPending.value = false
      return
    }
    activeAccountId.value = account.account_id
    const detail = account === s.accounts[0] && account.auth_state === 'ERROR' ? s.login_error : undefined
    applyStatus(account.auth_state, account.next, detail, account.login_error_code)
  } catch {
    /* 轮询错误忽略 */
  }
}

async function startLogin() {
  error.value = ''
  if (!username.value) {
    error.value = t('auth.usernameRequired')
    return
  }
  if (!password.value) {
    error.value = t('auth.passwordRequired')
    return
  }
  try {
    const domain = locale.value === 'zh-Hans' && isGuizhou.value ? 'cn' : 'com'
    // 多账号统一入口：新账号注册并登录；已有账号（同 Apple ID）重新登录；
    // 首个账号原地绑定（保留既有会话）
    const r = await api.post<{ status: string; next: string; account_id: number }>(
      '/api/v1/accounts',
      {
        username: username.value,
        password: password.value,
        domain,
      },
    )
    mfaActive.value = false
    digits.value = Array(6).fill('')
    code.value = ''
    activeAccountId.value = r.account_id
    smsSent.value = false
    selectedPhoneId.value = null
    // 真实适配器为异步登录：先提示连接中，后续由轮询按 next/login_error 推进
    message.value = r.next === 'connecting' ? 'auth.connecting' : ''
    // connecting = 异步登录进行中 → 保持 3s 短轮询；applyStatus 命中终态时撤除
    loginPending.value = r.next === 'connecting'
    applyStatus(r.status, r.next)
    await refresh()
  } catch (e: any) {
    error.value = e.code === 'PASSWORD_REQUIRED' ? t('auth.passwordRequired') : e.message
  }
}

async function submitMfa() {
  error.value = ''
  try {
    const s = await api.post<{ status: string }>('/api/v1/auth/mfa', {
      code: code.value,
      account_id: activeAccountId.value,
      // SMS 通道：携带所选号码 device_id（后端走 validate_2fa_code_sms）
      device_id: smsSent.value ? selectedPhoneId.value : null,
    })
    if (s.status === 'AUTHENTICATED') {
      const account = loginAccount(accounts.value, activeAccountId.value)
      if (account) account.auth_state = s.status
      applyStatus(s.status)
    } else {
      message.value = 'auth.mfaFailed'
    }
    digits.value = Array(6).fill('')
    code.value = ''
    await refresh()
  } catch (e: any) {
    error.value = e.message
  }
}

onBeforeRouteLeave(() => confirmDiscard())

onMounted(() => {
  refresh()
  window.addEventListener('beforeunload', onBeforeUnload)
  fallbackTimer = window.setInterval(refresh, SSE_FALLBACK_POLL_MS)
  // SSE 建连/断线重连都会推 snapshot → 节流刷新（覆盖前台回归等场景）
  unsubSnapshot = subscribeEvents('snapshot', () => throttledRefresh.call())
})
onUnmounted(() => {
  window.removeEventListener('beforeunload', onBeforeUnload)
  if (fallbackTimer !== null) clearInterval(fallbackTimer)
  setShortPolling(false)
  unsubSnapshot?.()
  throttledRefresh.cancel()
})

// ---------- 逐账号编辑器（备份范围 + 目录布局）：细节下沉到 ScopeEditor / LayoutEditor ----------
const scopeFor = ref<number | null>(null)  // 正在编辑的账号
const editorLoading = ref(false)           // 范围加载中（期间隐藏布局区 + 操作条，行为与拆分前一致）
const scopeEd = ref<InstanceType<typeof ScopeEditor> | null>(null)
const layoutEd = ref<InstanceType<typeof LayoutEditor> | null>(null)
const photoSizeEd = ref<InstanceType<typeof PhotoSizeEditor> | null>(null)

// 未保存修改守卫：收起面板 / 站内离开 / 关闭页面前确认（没有改动时不打扰）
function isDirty(): boolean {
  return !!(scopeEd.value?.changed() || layoutEd.value?.changed() || photoSizeEd.value?.changed())
}
const discardDialog = ref<HTMLDialogElement | null>(null)
let saving: Promise<void> | null = null
async function confirmDiscard(): Promise<boolean> {
  if (saving) await saving
  if (!isDirty()) return true
  const dialog = discardDialog.value
  if (!dialog || dialog.open) return false
  dialog.returnValue = ''
  return new Promise(resolve => {
    dialog.addEventListener('close', () => resolve(dialog.returnValue === 'discard'), { once: true })
    dialog.showModal()
  })
}
function onBeforeUnload(e: BeforeUnloadEvent): void {
  if (!isDirty()) return
  e.preventDefault()
  e.returnValue = ''
}

async function toggleScopeEditor(accountId: number) {
  if (scopeFor.value !== null && !(await confirmDiscard())) return
  if (scopeFor.value === accountId) {
    scopeFor.value = null
    return
  }
  allSaved.value = false
  editorLoading.value = true
  scopeFor.value = accountId
}

// 合并保存：范围（PUT /scope）+ 目录（PUT /storage-layout）+ 照片版本（PUT /photo-size）一次提交。
// 范围校验失败（emptyScope）时跳过目录保存；任一失败都展示各自错误框，均成功才亮「已保存」。
// 配置真实变更时后端会自动暂停同步（sync_paused），保存后提示用户显式恢复。
const saveAllBusy = ref(false)
const allSaved = ref(false)
const syncAutoPaused = ref(false)
const savedNeedsRescan = ref(false)
watch(isDirty, dirty => {
  if (dirty) allSaved.value = false
})
function saveAll() {
  if (saving) return
  saving = persistSettings().finally(() => {
    saveAllBusy.value = false
    saving = null
  })
}
async function persistSettings() {
  savedNeedsRescan.value = !!(scopeEd.value?.changed() || photoSizeEd.value?.changed())
  saveAllBusy.value = true
  allSaved.value = false
  syncAutoPaused.value = false
  const r1 = await scopeEd.value?.save()
  let r2: { sync_paused?: boolean } | undefined
  if (!scopeEd.value?.error) r2 = await layoutEd.value?.save()
  // 照片版本保存独立于范围/目录校验结果（互不依赖），失败由组件内错误框展示
  await photoSizeEd.value?.save()
  if (!isDirty() && !scopeEd.value?.error && !layoutEd.value?.error && !photoSizeEd.value?.error) {
    allSaved.value = true
    syncAutoPaused.value = !!(r1?.sync_paused || r2?.sync_paused)
  }
}
</script>

<template>
  <h1>{{ t('auth.title') }}</h1>
  <div v-if="error" class="error-box" style="margin-top: 1rem">{{ error }}</div>

  <div class="notice" style="margin: 1rem 0">{{ t('auth.prerequisite') }}</div>

  <div class="glass panel" style="margin-top: 1rem">
      <!-- 真实 <form> + 可见 label + autocomplete：密码管理器能正确识别 Apple ID（username）
           与其密码（current-password），不再把管理站密码误填进来 -->
      <form aria-labelledby="apple-form-title" @submit.prevent="startLogin">
        <h3 id="apple-form-title">{{ t('auth.step1') }}</h3>
        <label class="field-label" for="apple-id">{{ t('auth.appleId') }}</label>
        <input
          id="apple-id"
          v-model="username"
          class="input"
          type="text"
          name="apple-id"
          autocomplete="username"
          autocorrect="off"
          autocapitalize="none"
          spellcheck="false"
          placeholder="user@icloud.com"
          required
        />

        <label class="field-label" for="apple-id-password" style="margin-top: 0.6rem">{{ t('auth.password') }}</label>
        <input
          id="apple-id-password"
          v-model="password"
          class="input"
          type="password"
          name="password"
          autocomplete="current-password"
          placeholder="Apple ID 密码"
          required
        />

        <!-- 云上贵州勾选只占文本宽度；「连接」按钮靠右与其同行 -->
        <div style="display: flex; align-items: center; gap: 0.6rem; margin-top: 0.6rem">
          <label v-if="locale === 'zh-Hans'" class="option-row" style="flex: none">
            <input v-model="isGuizhou" type="checkbox" />
            <span>{{ t('auth.guizhou') }}</span>
          </label>
          <button class="btn primary" type="submit" style="margin-left: auto; white-space: nowrap" :disabled="!username || !password">
            <Icon name="key" :size="15" /> {{ t('auth.connect') }}
          </button>
        </div>
      </form>

      <form v-if="mfaActive" aria-labelledby="mfa-form-title" @submit.prevent="submitMfa">
        <h3 id="mfa-form-title" style="margin-top: 1.5rem">{{ t('auth.step2') }}</h3>
        <!-- SMS 备用通道：push 码不可用时可选号码发送短信验证码 -->
        <div v-if="phones.length > 0" style="display: flex; gap: 0.6rem; align-items: center; margin-top: 0.6rem">
          <select v-model="selectedPhoneId" class="input" style="width: auto" :aria-label="t('auth.smsPhone')">
            <option v-for="p in phones" :key="p.id" :value="p.id">{{ p.obfuscated_number }}</option>
          </select>
          <button type="button" class="btn" style="white-space: nowrap" @click="sendSmsCode">
            {{ smsSent ? t('auth.smsResend') : t('auth.smsSend') }}
          </button>
        </div>
        <div class="code-row" role="group" :aria-label="t('auth.step2')" @paste="onPaste">
          <input
            v-for="i in 6"
            :key="i"
            :ref="(el) => { if (el) codeInputs[i - 1] = el as HTMLInputElement }"
            class="digit"
            type="text"
            inputmode="numeric"
            autocomplete="one-time-code"
            maxlength="1"
            :aria-label="t('auth.codeDigit', { n: i })"
            :value="digits[i - 1]"
            @input="onDigit(i - 1, $event)"
            @keydown="onKeydown(i - 1, $event)"
          />
        </div>
        <!-- 底部右侧：与「连接」按钮右缘对齐 -->
        <div style="display: flex; justify-content: flex-end; margin-top: 0.6rem">
          <button class="btn primary" type="submit" :disabled="code.length !== 6">{{ t('auth.verifyLogin') }}</button>
        </div>
      </form>
  </div>

  <!-- 账号清单（多账号体系：每账号一条状态；单账号也统一渲染） -->
  <div v-if="accounts.length > 0" class="glass panel" style="margin-top: 1rem">
    <h3>{{ t('auth.accounts') }}</h3>
    <div v-for="acc in accounts" :key="acc.account_id" class="account-block">
      <div class="account-row">
        <span v-if="acc.display_name" style="font-size: 0.9rem" :title="acc.display_name">{{ accountLabel(acc, t) }}</span>
        <span class="state-badge" :class="acc.auth_state === 'AUTHENTICATED' ? 'ok' : 'warn'">
          {{ t(`auth.state.${acc.auth_state}`) }}
        </span>
        <span
          v-if="activeAccountId === acc.account_id && loginMessage(acc.auth_state, message)"
          style="font-size: 0.78rem; color: var(--text-dim)"
        >{{ t(loginMessage(acc.auth_state, message)) }}</span>
        <button
          class="btn"
          style="margin-left: auto; white-space: nowrap"
          :disabled="acc.auth_state !== 'AUTHENTICATED'"
          :title="acc.auth_state !== 'AUTHENTICATED' ? t('auth.scopeNeedsAuth') : undefined"
          @click="toggleScopeEditor(acc.account_id)"
        >
          {{ t('scope.title') }}
        </button>
      </div>

    <!-- 编辑器独立成块：范围/布局细节在子组件内，父级只负责开关 + 合并保存 -->
    <div v-if="scopeFor === acc.account_id" class="scope-editor" :inert="saveAllBusy">
      <ScopeEditor
        :ref="(el) => (scopeEd = el as any)"
        :account-id="acc.account_id"
        @loading-change="editorLoading = $event"
      />
      <template v-if="!editorLoading">
        <LayoutEditor :ref="(el) => (layoutEd = el as any)" :account-id="acc.account_id" />
        <!-- 备份照片版本（photo_size，按账号）：变更后需重新扫描；保存走底部合并保存 -->
        <PhotoSizeEditor
          :ref="(el) => (photoSizeEd = el as any)"
          :account-id="acc.account_id"
          style="margin-top: 0.7rem"
        />

        <div class="scope-actions">
          <span v-if="allSaved" class="saved-tip">{{ savedNeedsRescan ? t('scope.savedAllRescan') : t('scope.savedAllLayoutOnly') }}</span>
          <span v-else class="hint">{{ (scopeEd?.changed() || photoSizeEd?.changed()) ? t('scope.saveAllHintRescan') : t('scope.saveAllHintLayoutOnly') }}</span>
          <span v-if="allSaved && syncAutoPaused" class="paused-tip">{{ t('scope.savedPaused') }}</span>
          <button
            class="btn primary"
            type="button"
            :disabled="saveAllBusy || layoutEd?.invalid"
            :title="layoutEd?.invalid ? t('layout.saveBlocked') : undefined"
            @click="saveAll()"
          >
            {{ t('scope.save') }}
          </button>
        </div>
        <div v-if="layoutEd?.error" class="error-box" style="margin-top: 0.4rem">{{ layoutEd?.error }}</div>
      </template>
    </div>
  </div>
  </div>
  <dialog ref="discardDialog" class="discard-dialog" aria-labelledby="discard-title" aria-describedby="discard-detail">
    <h3 id="discard-title">{{ t('scope.title') }}</h3>
    <p id="discard-detail">{{ t('scope.unsavedConfirm') }}</p>
    <form method="dialog">
      <button class="btn" value="stay" autofocus>{{ t('scope.keepEditing') }}</button>
      <button class="btn primary" value="discard">{{ t('scope.discard') }}</button>
    </form>
  </dialog>
</template>

<style scoped>
.discard-dialog {
  margin: auto; width: min(92vw, 26rem); padding: 1.4rem;
  border: 1px solid var(--glass-border); border-radius: 1.25rem;
  color: var(--text); background: #fafafd; box-shadow: 0 18px 50px #0004;
}
:global([data-theme='dark'] .discard-dialog) { background: #191c30; }
.discard-dialog::backdrop { background: #080b1c88; backdrop-filter: blur(4px); }
.discard-dialog h3 { margin: 0; font-size: 1rem; }
.discard-dialog p { margin: .7rem 0 1.3rem; font-size: .9rem; line-height: 1.6; }
.discard-dialog form { display: flex; justify-content: flex-end; gap: .6rem; }
.account-block + .account-block { border-top: 1px solid var(--track); }
.account-row .btn { padding-block: .35rem; }
.account-row {
  min-height: var(--row-height); padding: 3px 0; overflow-wrap: anywhere;
  display: flex; align-items: center; gap: 0.6rem; flex-wrap: wrap;
}
.scope-editor {
  border-top: 1px solid var(--glass-border);
  margin-top: 0.5rem;
  padding: 0.8rem 0.2rem 0.4rem;
  font-size: 0.84rem;
}
.hint { font-size: 0.74rem; color: var(--text-dim); line-height: 1.5; margin: 0.25rem 0.4rem 0; }
.saved-tip { font-size: 0.78rem; color: var(--ok); }
.paused-tip { font-size: 0.78rem; color: var(--warn, #e0a94c); }
/* 底部操作条：保存动作靠右下角 + 就近提示 */
.scope-actions {
  display: flex; flex-wrap: wrap; align-items: center; justify-content: flex-end; gap: 0.6rem;
  margin-top: 0.7rem; padding-top: 0.6rem; border-top: 1px solid var(--glass-border);
}
.scope-actions .hint { margin: 0; }
</style>
