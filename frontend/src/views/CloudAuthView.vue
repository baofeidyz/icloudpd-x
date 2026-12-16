<script setup lang="ts">
import { ref, watch, onMounted, onUnmounted } from 'vue'
import { api } from '../api'
import Icon from '../components/Icon.vue'
import FolderBrowser from '../components/FolderBrowser.vue'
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
const state = ref<string>('NOT_CONFIGURED')
const message = ref('')
const error = ref('')
const timer = ref<number | null>(null)
// 第二步（2FA 输入区）只在后端真的要求验证码时才展开
const mfaActive = ref(false)
// 多账号体系：账号清单 + 当前登录流程针对的账号
interface AccountEntry {
  account_id: number
  display_name: string | null
  auth_state: string
  next?: string
}
const accounts = ref<AccountEntry[]>([])
const activeAccountId = ref<number | null>(null)
// SMS 2FA 备用通道：可信号码列表 + 当前选择的号码（push 不可用时）
const phones = ref<Array<{ id: number; obfuscated_number: string }>>([])
const selectedPhoneId = ref<number | null>(null)
const smsSent = ref(false)

// 后端 auth_next 的 MFA 引导信号（real.py:324-338）
const MFA_NEXT = new Set(['mfa_required', 'mfa_sms_available', '2sa_required'])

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
    return
  }
  const n = next ?? ''
  if (MFA_NEXT.has(n)) {
    if (!mfaActive.value) {
      mfaActive.value = true
      message.value = n === 'mfa_sms_available' ? 'auth.mfaSmsAvailable' : 'auth.mfaPushed'
      password.value = '' // 密码已被后端接受并落盘，明文不留内存
    }
    loadPhones(n)
  } else if (st === 'AUTHENTICATED' || n === 'authenticated') {
    message.value = 'auth.success'
    password.value = ''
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

async function refresh() {
  try {
    const s = await api.get<{
      state: string
      next?: string
      login_error?: string
      login_error_code?: string
    }>('/api/v1/auth/status')
    state.value = s.state
    applyStatus(s.state, s.next, s.login_error, s.login_error_code)
  } catch {
    /* 轮询错误忽略 */
  }
  try {
    const a = await api.get<{ accounts: AccountEntry[] }>('/api/v1/accounts')
    accounts.value = a.accounts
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
    activeAccountId.value = r.account_id
    smsSent.value = false
    selectedPhoneId.value = null
    // 真实适配器为异步登录：先提示连接中，后续由轮询按 next/login_error 推进
    message.value = r.next === 'connecting' ? 'auth.connecting' : ''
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
    state.value = s.status
    message.value = s.status === 'AUTHENTICATED' ? 'auth.success' : 'auth.mfaFailed'
    digits.value = Array(6).fill('')
    code.value = ''
  } catch (e: any) {
    error.value = e.message
  }
}

onMounted(() => {
  refresh()
  timer.value = window.setInterval(refresh, 3000)
})
onUnmounted(() => { if (timer.value) clearInterval(timer.value) })

// ---------- 备份范围（按库 / 相簿勾选） ----------
interface ScopeOption {
  route: string
  label: string
  scope: string
  supported: boolean
  count?: number
  detail?: string
  support_status?: string
}
interface ScopeConfig {
  personal_mode: 'all' | 'albums' | 'none'
  personal_albums: string[]
  shared_libraries: string[]
}
const scopeFor = ref<number | null>(null)  // 正在编辑范围的账号
const scopeOptions = ref<ScopeOption[]>([])
const scopeConfig = ref<ScopeConfig>({ personal_mode: 'all', personal_albums: [], shared_libraries: [] })
const scopeLoading = ref(false)
const scopeError = ref('')

function toggleScopeEditor(accountId: number) {
  if (scopeFor.value === accountId) {
    scopeFor.value = null
    return
  }
  void loadScope(accountId)
  void loadLayout(accountId)
}

async function loadScope(accountId: number) {
  scopeFor.value = accountId
  allSaved.value = false
  scopeError.value = ''
  scopeLoading.value = true
  try {
    const r = await api.get<{ options: ScopeOption[]; current: ScopeConfig }>(
      `/api/v1/scope/options?account_id=${accountId}`,
    )
    scopeOptions.value = r.options
    scopeConfig.value = r.current
    // 快照打开时的范围：保存后对比判断「范围是否变化」——
    // 目录改动对新下载立即生效，只有范围变化才需要重新扫描
    scopeSnapshot.value = JSON.stringify(r.current)
  } catch (e: any) {
    scopeError.value = e.message
  } finally {
    scopeLoading.value = false
  }
}

const scopeSnapshot = ref('')
const scopeChanged = () => JSON.stringify(scopeConfig.value) !== scopeSnapshot.value

const albumOptions = () => scopeOptions.value.filter((o) => o.route.startsWith('album:'))
const sharedLibOptions = () => scopeOptions.value.filter((o) => o.route.startsWith('shared-lib:'))
// 枚举状态条目（route 不带冒号，不会混进 sharedLibOptions）：empty=确认没有 / 其他=枚举失败
const sharedEnumEntry = () =>
  scopeOptions.value.find((o) => o.route === 'shared-libraries' && o.scope === 'shared_library')
const sharedEmptyMessage = () => {
  const entry = sharedEnumEntry()
  if (entry && entry.support_status !== 'empty') {
    return `${t('scope.sharedEnumFailed')}${entry.detail ? `（${entry.detail}）` : ''}`
  }
  return t('scope.noShared')
}

function albumChecked(path: string): boolean {
  return scopeConfig.value.personal_albums.includes(path)
}
function setAlbumChecked(path: string, checked: boolean) {
  const list = scopeConfig.value.personal_albums
  if (checked && !list.includes(path)) scopeConfig.value.personal_albums = [...list, path]
  if (!checked) scopeConfig.value.personal_albums = list.filter((p) => p !== path)
}
function sharedChecked(name: string): boolean {
  return scopeConfig.value.shared_libraries.includes(name)
}
function setSharedChecked(name: string, checked: boolean) {
  const list = scopeConfig.value.shared_libraries
  if (checked && !list.includes(name)) scopeConfig.value.shared_libraries = [...list, name]
  if (!checked) scopeConfig.value.shared_libraries = list.filter((p) => p !== name)
}

// ---------- 备份目录布局 ----------
interface LayoutConfig {
  personal_dir: string
  shared_dir: string
  dir_structure: 'flat' | 'year_month' | 'custom'
  dir_template: string
}
const layoutFor = ref<number | null>(null)
const layoutConfig = ref<LayoutConfig>({
  personal_dir: 'personal',
  shared_dir: 'shared',
  dir_structure: 'flat',
  dir_template: '',
})
const layoutRoot = ref('')
const layoutError = ref('')
const browserTarget = ref<'personal' | 'shared' | null>(null)

function onDirSelected(path: string) {
  if (browserTarget.value === 'personal') layoutConfig.value.personal_dir = path
  if (browserTarget.value === 'shared') layoutConfig.value.shared_dir = path
  browserTarget.value = null
}

async function loadLayout(accountId: number) {
  layoutFor.value = accountId
  layoutError.value = ''
  try {
    const r = await api.get<{
      personal_dir: string
      shared_dir: string
      dir_structure?: string
      dir_template?: string
      root_path: string
    }>(`/api/v1/storage-layout?account_id=${accountId}`)
    layoutConfig.value = {
      personal_dir: r.personal_dir,
      shared_dir: r.shared_dir,
      // 旧后端无该字段 → flat（诚实默认）
      dir_structure:
        r.dir_structure === 'year_month' || r.dir_structure === 'custom' ? r.dir_structure : 'flat',
      dir_template: r.dir_template ?? '',
    }
    layoutRoot.value = r.root_path
  } catch (e: any) {
    layoutError.value = e.message
  }
}

async function saveLayout(accountId: number) {
  layoutError.value = ''
  try {
    await api.put('/api/v1/storage-layout', { account_id: accountId, ...layoutConfig.value })
  } catch (e: any) {
    layoutError.value = e.message
  }
}

async function saveScope(accountId: number) {
  if (
    scopeConfig.value.personal_mode === 'none' &&
    sharedLibOptions().every((o) => !sharedChecked(o.route.split(':', 2)[1]))
  ) {
    scopeError.value = t('scope.emptyScope')
    return
  }
  scopeError.value = ''
  try {
    await api.put(`/api/v1/scope`, { account_id: accountId, ...scopeConfig.value })
  } catch (e: any) {
    scopeError.value = e.message
  }
}

// 合并保存：范围（PUT /scope）+ 目录（PUT /storage-layout）一次提交。
// 范围校验失败（emptyScope）时跳过目录保存；任一失败都展示各自错误框，均成功才亮「已保存」。
const saveAllBusy = ref(false)
const allSaved = ref(false)
async function saveAll(accountId: number) {
  saveAllBusy.value = true
  allSaved.value = false
  await saveScope(accountId)
  if (!scopeError.value) await saveLayout(accountId)
  saveAllBusy.value = false
  if (!scopeError.value && !layoutError.value) allSaved.value = true
}
</script>

<template>
  <h1>{{ t('auth.title') }}</h1>
  <div v-if="error" class="error-box" style="margin-top: 1rem">{{ error }}</div>

  <div class="notice" style="margin: 1rem 0">{{ t('auth.prerequisite') }}</div>

  <div class="glass panel" style="margin-top: 1rem">
      <h3>{{ t('auth.step1') }}</h3>
      <div style="display: flex; gap: 0.6rem">
        <input v-model="username" class="input" autocomplete="username" placeholder="user@icloud.com" />
        <button class="btn primary" style="white-space: nowrap" :disabled="!username || !password" @click="startLogin">
          <Icon name="key" :size="15" /> {{ t('auth.connect') }}
        </button>
      </div>

      <input
        v-model="password"
        class="input"
        type="password"
        autocomplete="current-password"
        :placeholder="t('auth.password')"
        style="margin-top: 0.6rem"
      />

      <label v-if="locale === 'zh-Hans'" class="option-row" style="margin-top: 0.6rem">
        <input v-model="isGuizhou" type="checkbox" />
        <span>{{ t('auth.guizhou') }}</span>
      </label>

      <template v-if="mfaActive">
        <h3 style="margin-top: 1.5rem">{{ t('auth.step2') }}</h3>
        <!-- SMS 备用通道：push 码不可用时可选号码发送短信验证码 -->
        <div v-if="phones.length > 0" style="display: flex; gap: 0.6rem; align-items: center; margin-top: 0.6rem">
          <select v-model="selectedPhoneId" class="input" style="width: auto">
            <option v-for="p in phones" :key="p.id" :value="p.id">{{ p.obfuscated_number }}</option>
          </select>
          <button class="btn" style="white-space: nowrap" @click="sendSmsCode">
            {{ smsSent ? t('auth.smsResend') : t('auth.smsSend') }}
          </button>
        </div>
        <div class="code-row" @paste="onPaste">
          <input
            v-for="i in 6"
            :key="i"
            :ref="(el) => { if (el) codeInputs[i - 1] = el as HTMLInputElement }"
            class="digit"
            inputmode="numeric"
            maxlength="1"
            :value="digits[i - 1]"
            @input="onDigit(i - 1, $event)"
            @keydown="onKeydown(i - 1, $event)"
          />
        </div>
        <!-- 底部右侧：与「连接」按钮右缘对齐 -->
        <div style="display: flex; justify-content: flex-end; margin-top: 0.6rem">
          <button class="btn primary" :disabled="code.length !== 6" @click="submitMfa">{{ t('auth.verifyLogin') }}</button>
        </div>
      </template>
  </div>

  <!-- 账号清单（多账号体系：每账号一条状态；单账号也统一渲染） -->
  <div v-if="accounts.length > 0" class="glass panel" style="margin-top: 1rem">
    <h3>{{ t('auth.accounts') }}</h3>
    <div v-for="acc in accounts" :key="acc.account_id" class="account-block">
      <div class="account-row">
        <span style="font-size: 0.9rem">{{ acc.display_name || t('auth.unnamedAccount') }}</span>
        <span class="state-badge" :class="acc.auth_state === 'AUTHENTICATED' ? 'ok' : 'warn'">
          {{ t(`auth.state.${acc.auth_state}`) }}
        </span>
        <span
          v-if="activeAccountId === acc.account_id && message"
          style="font-size: 0.78rem; color: var(--text-dim)"
        >{{ t(message) }}</span>
        <button
          class="btn"
          style="margin-left: auto; white-space: nowrap"
          @click="toggleScopeEditor(acc.account_id)"
        >
          {{ t('scope.title') }}
        </button>
      </div>

    <!-- 备份范围编辑器：独立成块；个人/共享左右分栏，目录行单行排布，降低视觉噪音 -->
    <div v-if="scopeFor === acc.account_id" class="scope-editor">
      <div v-if="scopeError" class="error-box">{{ scopeError }}</div>
      <div v-if="scopeLoading" class="notice" style="margin: 0.4rem 0">{{ t('scope.loading') }}</div>
      <template v-else>
        <div class="scope-cols">
          <section class="scope-col">
            <h4 class="sec-title">{{ t('scope.personal') }}</h4>
            <div class="mode-seg">
              <label class="seg-item"><input v-model="scopeConfig.personal_mode" type="radio" value="all" /><span>{{ t('scope.modeAll') }}</span></label>
              <label class="seg-item"><input v-model="scopeConfig.personal_mode" type="radio" value="albums" /><span>{{ t('scope.modeAlbums') }}</span></label>
              <label class="seg-item"><input v-model="scopeConfig.personal_mode" type="radio" value="none" /><span>{{ t('scope.modeNone') }}</span></label>
            </div>
            <div v-if="scopeConfig.personal_mode === 'albums'" class="scope-list">
              <label v-for="o in albumOptions()" :key="o.route" class="check-row" :class="{ dim: !o.supported }">
                <input
                  type="checkbox"
                  :checked="albumChecked(o.route.split(':', 2)[1])"
                  :disabled="!o.supported"
                  @change="setAlbumChecked(o.route.split(':', 2)[1], ($event.target as HTMLInputElement).checked)"
                />
                <span>{{ o.label }}<span v-if="o.count != null" class="count"> · {{ o.count }}</span></span>
              </label>
              <div v-if="albumOptions().length === 0" class="hint" style="margin: 0">{{ t('scope.noAlbums') }}</div>
            </div>
          </section>

          <section class="scope-col">
            <h4 class="sec-title">{{ t('scope.sharedLibs') }}</h4>
            <div class="scope-list">
              <label v-for="o in sharedLibOptions()" :key="o.route" class="check-row" :class="{ dim: !o.supported }">
                <input
                  type="checkbox"
                  :checked="sharedChecked(o.route.split(':', 2)[1])"
                  :disabled="!o.supported"
                  @change="setSharedChecked(o.route.split(':', 2)[1], ($event.target as HTMLInputElement).checked)"
                />
                <span>{{ o.label }}<span v-if="o.count != null" class="count"> · {{ o.count }}</span></span>
              </label>
              <div v-if="sharedLibOptions().length === 0" class="hint" style="margin: 0">{{ t('scope.noShared') }}</div>
            </div>
            <div class="hint">{{ t('scope.sharedAlbumsUnsupported') }}</div>
          </section>
        </div>

        <h4 class="sec-title">{{ t('layout.title') }}</h4>
        <div class="dir-rows">
          <div class="dir-row">
            <span class="dir-label">{{ t('layout.personal') }}</span>
            <code class="dir-path" :title="layoutConfig.personal_dir">{{ layoutConfig.personal_dir }}</code>
            <button class="btn" style="white-space: nowrap" @click="browserTarget = 'personal'">
              <Icon name="migrate" :size="14" /> {{ t('layout.browse') }}
            </button>
          </div>
          <div class="dir-row">
            <span class="dir-label">{{ t('layout.shared') }}</span>
            <code class="dir-path" :title="layoutConfig.shared_dir">{{ layoutConfig.shared_dir }}</code>
            <button class="btn" style="white-space: nowrap" @click="browserTarget = 'shared'">
              <Icon name="migrate" :size="14" /> {{ t('layout.browse') }}
            </button>
          </div>
        </div>

        <!-- 目录结构：平铺 / 按拍摄时间（年/月）/ 自定义模板 -->
        <div class="structure-row">
          <span class="dir-label">{{ t('layout.structure') }}</span>
          <div class="mode-seg">
            <label class="seg-item"><input v-model="layoutConfig.dir_structure" type="radio" value="flat" /><span>{{ t('layout.structureFlat') }}</span></label>
            <label class="seg-item"><input v-model="layoutConfig.dir_structure" type="radio" value="year_month" /><span>{{ t('layout.structureYearMonth') }}</span></label>
            <label class="seg-item"><input v-model="layoutConfig.dir_structure" type="radio" value="custom" /><span>{{ t('layout.structureCustom') }}</span></label>
          </div>
        </div>
        <div v-if="layoutConfig.dir_structure === 'custom'" class="dir-row template-row">
          <span class="dir-label">{{ t('layout.templateLabel') }}</span>
          <input
            v-model="layoutConfig.dir_template"
            class="input template-input"
            :placeholder="t('layout.templatePlaceholder')"
          />
        </div>
        <div class="hint">{{ t('layout.structureHint') }}</div>

        <FolderBrowser
          v-if="browserTarget"
          @selected="onDirSelected"
          @close="browserTarget = null"
        />

        <div class="scope-actions">
          <span v-if="allSaved" class="saved-tip">{{ scopeChanged() ? t('scope.savedAllRescan') : t('scope.savedAllLayoutOnly') }}</span>
          <span v-else class="hint">{{ scopeChanged() ? t('scope.saveAllHintRescan') : t('scope.saveAllHintLayoutOnly') }}</span>
          <button class="btn primary" :disabled="saveAllBusy" @click="saveAll(acc.account_id)">
            {{ t('scope.save') }}
          </button>
        </div>
        <div v-if="layoutError" class="error-box" style="margin-top: 0.4rem">{{ layoutError }}</div>
      </template>
    </div>
  </div>
  </div>
</template>

<style scoped>
.account-block { padding: 0.45rem 0; }
.account-row {
  display: flex; align-items: center; gap: 0.6rem; flex-wrap: wrap;
}
.scope-editor {
  border-top: 1px solid var(--glass-border);
  margin-top: 0.5rem;
  padding: 0.8rem 0.2rem 0.4rem;
  font-size: 0.84rem;
}
/* 左右分栏：个人图库 | 共享图库，窄屏回落单列 */
.scope-cols {
  display: grid; grid-template-columns: 1fr 1fr; gap: 0.4rem 1.6rem;
}
@media (max-width: 860px) { .scope-cols { grid-template-columns: 1fr; } }
.scope-col { min-width: 0; }
.sec-title {
  font-size: 0.76rem; font-weight: 600; color: var(--text-dim);
  margin: 0 0 0.45rem;
}
/* 模式选择：行内 pill（不套 .option-row 的卡片框），选中态轻量高亮 */
.mode-seg {
  display: flex; flex-wrap: wrap; gap: 0.35rem; margin-bottom: 0.5rem;
}
.seg-item {
  display: inline-flex; align-items: center; gap: 0.35rem;
  padding: 0.28rem 0.7rem; border-radius: 999px;
  background: transparent; border: 1px solid var(--glass-border);
  font-size: 0.78rem; color: var(--text); cursor: pointer; user-select: none;
  transition: background 0.15s, border-color 0.15s;
}
.seg-item:hover { border-color: color-mix(in oklab, var(--accent) 40%, transparent); }
.seg-item:has(input:checked) {
  background: var(--run-bg); border-color: color-mix(in oklab, var(--accent) 55%, transparent);
}
.seg-item input[type='radio'] {
  width: 13px; height: 13px; margin: 0;
  accent-color: var(--accent); cursor: pointer; flex: none;
}
/* 勾选列表：紧凑无框行，缩进体现从属 */
.scope-list {
  display: flex; flex-direction: column; gap: 0.15rem;
  margin: 0 0 0.3rem 0.4rem; min-width: 0;
}
.check-row {
  display: flex; align-items: center; gap: 0.45rem;
  padding: 0.22rem 0.4rem; border-radius: 0.5rem;
  cursor: pointer; min-width: 0;
}
.check-row:hover { background: var(--track); }
.check-row.dim { opacity: 0.5; cursor: not-allowed; }
.check-row input[type='checkbox'] {
  width: 15px; height: 15px; margin: 0;
  accent-color: var(--accent); cursor: pointer; flex: none;
}
.check-row span {
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.check-row .count { color: var(--text-dim); flex: none; }
.hint { font-size: 0.74rem; color: var(--text-dim); line-height: 1.5; margin: 0.25rem 0.4rem 0; }
.saved-tip { font-size: 0.78rem; color: var(--ok); }
/* 备份目录：label + 路径 + 按钮同一行，长路径截断（悬停看全） */
.dir-rows { display: flex; flex-direction: column; gap: 0.35rem; }
.dir-row {
  display: flex; align-items: center; gap: 0.7rem;
  padding: 0.3rem 0.4rem 0.3rem 0.6rem; border-radius: 0.7rem;
}
.dir-row:hover { background: var(--track); }
.dir-label { flex: none; min-width: 6.5rem; font-size: 0.8rem; }
.dir-path {
  flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  font-family: ui-monospace, 'SF Mono', Menlo, monospace;
  font-size: 0.74rem; color: var(--text-dim);
}
/* 目录结构行：label 与 pill 单行排布（复用 mode-seg 样式） */
.structure-row {
  display: flex; align-items: center; gap: 0.7rem;
  padding: 0.5rem 0.4rem 0.3rem 0.6rem;
}
.structure-row .mode-seg { margin-bottom: 0; }
/* 自定义模板输入：与目录行同款排布，等宽字体呼应路径展示 */
.template-input {
  flex: 1; min-width: 0; max-width: 24rem;
  font-family: ui-monospace, 'SF Mono', Menlo, monospace;
  font-size: 0.78rem; padding: 0.35rem 0.6rem;
}
/* 底部操作条：保存动作靠右下角 + 就近提示 */
.scope-actions {
  display: flex; flex-wrap: wrap; align-items: center; justify-content: flex-end; gap: 0.6rem;
  margin-top: 0.7rem; padding-top: 0.6rem; border-top: 1px solid var(--glass-border);
}
.scope-actions .hint { margin: 0; }
</style>
