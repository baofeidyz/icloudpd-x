<script setup lang="ts">
import LoadingRows from '../components/LoadingRows.vue'
// 管理站安全：TOTP 2FA 绑定/关闭 + 通行密钥（passkey）注册/删除（2026-12）。
// 策略：全部可选启用；注册 ≥1 把通行密钥后密码登录整体禁用（删最后一把自动恢复）；
// 本页不提供任何「重置/恢复」入口——因素全丢 = 清空 config_dir 重建（诚实披露）。
import { ref, computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import QRCode from 'qrcode'
import { api, setCsrfToken } from '../api'
import { useI18n } from '../i18n'
import { registerPasskey, webauthnAvailable } from '../webauthn'
import { passwordChangeValid, validatePasswordChange } from '../validation'

const { t } = useI18n()
const router = useRouter()

const totpEnabled = ref(false)
const passkeys = ref<Array<{ id: string; label: string; created_at?: string | null }>>([])
const passwordDisabled = ref(false)
const loading = ref(true)
const notice = ref('')
const error = ref('')

// 管理员密码修改（后端会作废全部会话，改后需用新密码重新登录）
const pwOld = ref('')
const pwNew = ref('')
const pwConfirm = ref('')
const pwChanging = ref(false)
// 行内校验：离开输入框后才显示提示（避免边输入边报错）；提交按钮在无效期间禁用。
// 后端规则只有「新密码非空」+ 两次一致，不另造长度/复杂度策略。
const pwTouched = ref({ next: false, confirm: false })
const pwIssues = computed(() => validatePasswordChange(pwNew.value, pwConfirm.value))
const pwNewError = computed(() =>
  pwTouched.value.next && pwIssues.value.newIssue
    ? t(pwIssues.value.newIssue === 'empty' ? 'v.sec.pwNewEmpty' : 'v.sec.pwMismatch')
    : '',
)
const pwConfirmError = computed(() => {
  if (!pwTouched.value.confirm) return ''
  const issue = pwIssues.value.confirmIssue
  if (issue === 'empty') return t('v.sec.pwConfirmEmpty')
  if (issue === 'mismatch') return t('v.sec.pwMismatch')
  return ''
})

// TOTP 绑定流程状态
const setupSecret = ref('')
const setupUri = ref('')
const setupQr = ref('') // 二维码 data URL（本地生成，不走网络）
const confirmCode = ref('')
const disableCode = ref('')

// 通行密钥注册状态（自动命名，注册后可重命名）
const wa = webauthnAvailable()
const registering = ref(false)
const renamingId = ref('')
const renameValue = ref('')

async function refresh() {
  loading.value = true
  try {
    const s = await api.get<{
      totp_enabled: boolean
      passkeys: Array<{ id: string; label: string; created_at?: string | null }>
      password_login_disabled: boolean
    }>('/api/v1/auth/mfa')
    totpEnabled.value = s.totp_enabled
    passkeys.value = s.passkeys
    passwordDisabled.value = s.password_login_disabled
    error.value = ''
  } catch (e: any) {
    error.value = e.message ?? String(e)
  } finally {
    loading.value = false
  }
}

function flash(msg: string) {
  notice.value = msg
  window.setTimeout(() => (notice.value = ''), 4000)
}

// ---------- TOTP ----------

async function totpSetup() {
  error.value = ''
  try {
    const r = await api.post<{ secret: string; otpauth_uri: string }>('/api/v1/auth/totp/setup')
    setupSecret.value = r.secret
    setupUri.value = r.otpauth_uri
    setupQr.value = await QRCode.toDataURL(r.otpauth_uri, { width: 180, margin: 1 })
  } catch (e: any) {
    error.value = e.message ?? String(e)
  }
}

async function totpConfirm() {
  error.value = ''
  try {
    await api.post('/api/v1/auth/totp/confirm', { code: confirmCode.value })
    setupSecret.value = ''
    setupUri.value = ''
    setupQr.value = ''
    confirmCode.value = ''
    flash(t('v.sec.totpEnabled'))
    await refresh()
  } catch (e: any) {
    error.value = e.code === 'TOTP_INVALID' ? t('v.sec.totpInvalid') : e.message ?? String(e)
  }
}

async function totpDisable() {
  error.value = ''
  try {
    await api.post('/api/v1/auth/totp/disable', { code: disableCode.value })
    disableCode.value = ''
    flash(t('v.sec.totpDisabled'))
    await refresh()
  } catch (e: any) {
    error.value = e.code === 'TOTP_INVALID' ? t('v.sec.totpInvalid') : e.message ?? String(e)
  }
}

// ---------- 管理员密码 ----------

async function changePassword() {
  error.value = ''
  if (pwNew.value !== pwConfirm.value) {
    error.value = t('v.sec.pwMismatch')
    return
  }
  pwChanging.value = true
  try {
    await api.post('/api/v1/auth/change-password', {
      old_password: pwOld.value,
      new_password: pwNew.value,
    })
    // 后端已作废全部会话：清本地 CSRF，稍候回登录页用新密码登录
    setCsrfToken(null)
    pwOld.value = ''
    pwNew.value = ''
    pwConfirm.value = ''
    flash(t('v.sec.passwordChanged'))
    window.setTimeout(() => router.push('/login'), 1200)
  } catch (e: any) {
    error.value = e.code === 'BAD_CREDENTIALS' ? t('v.sec.pwOldWrong') : e.message ?? String(e)
  } finally {
    pwChanging.value = false
  }
}

// ---------- 通行密钥 ----------

async function passkeyRegister() {
  error.value = ''
  registering.value = true
  try {
    const o = await api.post<{ options: any; state_key: string }>(
      '/api/v1/auth/passkeys/register/options',
    )
    const response = await registerPasskey(o.options)
    const r = await api.post<{ password_login_disabled: boolean }>(
      '/api/v1/auth/passkeys/register',
      { state_key: o.state_key, response },
    )
    flash(t('v.sec.passkeyRegistered'))
    if (r.password_login_disabled) flash(t('v.sec.passwordDisabled'))
    await refresh()
  } catch (e: any) {
    // 用户取消（NotAllowed）不当作错误展示
    if (e.name === 'NotAllowedError') return
    // 浏览器 WebAuthn 原生报错（如 Safari "This is an invalid domain."）不透传英文原文，
    // 按类型映射为本地化的环境说明（需 localhost / HTTPS 且域名匹配）
    if (e instanceof DOMException || /domain|insecure|allowed/i.test(e.message ?? '')) {
      error.value = t('v.sec.passkeyEnvError')
    } else {
      error.value = e.message ?? String(e)
    }
  } finally {
    registering.value = false
  }
}

async function passkeyRenameSave() {
  error.value = ''
  const id = renamingId.value
  const label = renameValue.value.trim()
  if (!id || !label) return
  try {
    await api.post('/api/v1/auth/passkeys/rename', { id, label })
    renamingId.value = ''
    renameValue.value = ''
    flash(t('v.sec.passkeyRenamed'))
    await refresh()
  } catch (e: any) {
    error.value = e.message ?? String(e)
  }
}

async function passkeyDelete(id: string) {
  error.value = ''
  try {
    const r = await api.post<{ password_login_disabled: boolean }>('/api/v1/auth/passkeys/delete', { id })
    flash(r.password_login_disabled ? t('v.sec.passkeyDeleted') : t('v.sec.passwordRestored'))
    await refresh()
  } catch (e: any) {
    error.value = e.message ?? String(e)
  }
}

onMounted(refresh)
const hasPasskeys = computed(() => passkeys.value.length > 0)
</script>

<template>
  <h1>{{ t('v.sec.title') }}</h1>
  <div class="page-sub">{{ t('v.sec.subtitle') }}</div>
  <div v-if="error" class="error-box" style="margin-top: 1rem">{{ error }}</div>
  <div v-if="notice" class="toast-ok" style="margin-top: 0.8rem">{{ notice }}</div>

  <LoadingRows v-if="loading" />
  <div v-else class="glass panel" style="margin-top: 1.2rem">
    <!-- 当前登录方式画像 -->
    <div class="sec-mode" :class="passwordDisabled ? 'ok' : 'warn'">
      <b>{{ passwordDisabled ? t('v.sec.modePasskey') : t('v.sec.modePassword') }}</b>
      <span>{{ passwordDisabled ? t('v.sec.modePasskeyHint') : t('v.sec.modePasswordHint') }}</span>
    </div>

    <!-- 管理员密码：密码登录被禁用（纯通行密钥模式）时密码不再是登录因素，隐藏本节 -->
    <template v-if="!passwordDisabled">
      <h2 class="section" style="margin-top: 1.2rem">{{ t('v.sec.pwTitle') }}</h2>
      <p class="sec-note">{{ t('v.sec.pwIntro') }}</p>
      <!-- form + submit：密码管理器只有在真实 <form> 提交结构下才可靠弹出保存提示；
           id/name 稳定且完整（LoginView 同款修复） -->
      <form
        style="display: flex; flex-direction: column; gap: 0.6rem; max-width: 22rem"
        @submit.prevent="changePassword"
      >
        <label class="field-label" for="pw-old">{{ t('v.sec.pwOld') }}</label>
        <input
          v-model="pwOld"
          class="input"
          type="password"
          id="pw-old"
          name="pw-old"
          autocomplete="current-password"
          :placeholder="t('v.sec.pwOld')"
          required
        />
        <label class="field-label" for="pw-new">{{ t('v.sec.pwNew') }}</label>
        <input
          v-model="pwNew"
          class="input"
          type="password"
          id="pw-new"
          name="pw-new"
          autocomplete="new-password"
          :placeholder="t('v.sec.pwNew')"
          :aria-invalid="pwTouched.next && !!pwIssues.newIssue"
          :aria-describedby="pwNewError ? 'pw-new-error' : undefined"
          required
          @blur="pwTouched.next = true"
        />
        <div v-if="pwNewError" id="pw-new-error" class="field-error" style="margin-top: -0.35rem">{{ pwNewError }}</div>
        <label class="field-label" for="pw-confirm">{{ t('v.sec.pwConfirm') }}</label>
        <input
          v-model="pwConfirm"
          class="input"
          type="password"
          id="pw-confirm"
          name="pw-confirm"
          autocomplete="new-password"
          :placeholder="t('v.sec.pwConfirm')"
          :aria-invalid="pwTouched.confirm && !!pwIssues.confirmIssue"
          :aria-describedby="pwConfirmError ? 'pw-confirm-error' : undefined"
          required
          @blur="pwTouched.confirm = true"
        />
        <div v-if="pwConfirmError" id="pw-confirm-error" class="field-error" style="margin-top: -0.35rem">{{ pwConfirmError }}</div>
        <button
          class="btn primary"
          type="submit"
          :disabled="pwChanging || !pwOld || !passwordChangeValid(pwNew, pwConfirm)"
        >
          {{ pwChanging ? '…' : t('v.sec.pwChange') }}
        </button>
      </form>
    </template>

    <!-- TOTP 2FA -->
    <h2 class="section" style="margin-top: 1.2rem">{{ t('v.sec.totpTitle') }}</h2>
    <div v-if="!totpEnabled">
      <p class="sec-note">{{ t('v.sec.totpIntro') }}</p>
      <button v-if="!setupSecret" class="btn" @click="totpSetup">{{ t('v.sec.totpSetup') }}</button>
      <template v-else>
        <div class="totp-setup">
          <img v-if="setupQr" :src="setupQr" alt="TOTP QR code" class="totp-qr" />
          <div class="totp-links">
            <p class="sec-note">{{ t('v.sec.totpScan') }}</p>
            <code class="sec-secret">{{ setupUri }}</code>
            <p class="sec-note">{{ t('v.sec.totpManual') }} <code class="sec-secret">{{ setupSecret }}</code></p>
          </div>
        </div>
        <div style="display: flex; gap: 0.6rem; margin-top: 0.6rem">
          <input v-model="confirmCode" class="input" type="text" inputmode="numeric" autocomplete="one-time-code" maxlength="6" :aria-label="t('v.sec.totpCodePlaceholder')" :placeholder="t('v.sec.totpCodePlaceholder')" style="max-width: 10rem; letter-spacing: 0.3em; text-align: center" />
          <button type="button" class="btn primary" :disabled="confirmCode.length !== 6" @click="totpConfirm">{{ t('v.sec.totpConfirm') }}</button>
        </div>
      </template>
    </div>
    <div v-else>
      <p class="sec-note">{{ t('v.sec.totpOn') }}</p>
      <div style="display: flex; gap: 0.6rem">
        <input v-model="disableCode" class="input" type="text" inputmode="numeric" autocomplete="one-time-code" maxlength="6" :aria-label="t('v.sec.totpCodePlaceholder')" :placeholder="t('v.sec.totpCodePlaceholder')" style="max-width: 10rem; letter-spacing: 0.3em; text-align: center" />
        <button type="button" class="btn" :disabled="disableCode.length !== 6" @click="totpDisable">{{ t('v.sec.totpDisable') }}</button>
      </div>
    </div>

    <!-- 通行密钥 -->
    <h2 class="section" style="margin-top: 1.2rem">{{ t('v.sec.passkeyTitle') }}</h2>
    <p class="sec-note">{{ t('v.sec.passkeyIntro') }}</p>
    <div v-for="p in passkeys" :key="p.id" class="sec-passkey-row">
      <template v-if="renamingId === p.id">
        <input v-model="renameValue" class="input" type="text" maxlength="60" :aria-label="t('v.sec.passkeyRename')" style="max-width: 16rem" @keyup.enter="passkeyRenameSave" />
        <span style="display: flex; gap: 0.4rem">
          <button class="btn" style="padding: 0.2rem 0.6rem; font-size: 0.76rem" :disabled="!renameValue.trim()" @click="passkeyRenameSave">
            {{ t('v.sec.renameSave') }}
          </button>
          <button class="btn" style="padding: 0.2rem 0.6rem; font-size: 0.76rem" @click="renamingId = ''">
            {{ t('v.sec.renameCancel') }}
          </button>
        </span>
      </template>
      <template v-else>
        <span>{{ p.label }}<span class="sec-created" v-if="p.created_at"> · {{ p.created_at }}</span></span>
        <span style="display: flex; gap: 0.4rem">
          <button class="btn" style="padding: 0.2rem 0.6rem; font-size: 0.76rem" @click="renamingId = p.id; renameValue = p.label">
            {{ t('v.sec.passkeyRename') }}
          </button>
          <button class="btn" style="padding: 0.2rem 0.6rem; font-size: 0.76rem" @click="passkeyDelete(p.id)">
            {{ t('v.sec.passkeyDelete') }}
          </button>
        </span>
      </template>
    </div>
    <div v-if="wa" style="margin-top: 0.6rem">
      <button class="btn primary" :disabled="registering" @click="passkeyRegister">
        {{ registering ? '…' : t('v.sec.passkeyRegister') }}
      </button>
    </div>
    <p v-else class="sec-note" style="color: var(--warn)">{{ t('v.sec.passkeyUnavailable') }}</p>

    <!-- 无重置路径的诚实披露 -->
    <h2 class="section" style="margin-top: 1.2rem">{{ t('v.sec.recoveryTitle') }}</h2>
    <p class="sec-note">{{ t('v.sec.recoveryNote') }}</p>
  </div>
</template>

<style scoped>
.sec-mode {
  display: flex; flex-direction: column; gap: 0.2rem;
  padding: 0.8rem 1rem; border-radius: 14px;
  font-size: 0.86rem;
  border: 1px solid var(--glass-border);
}
.sec-mode.ok { border-color: color-mix(in srgb, var(--ok) 45%, transparent); }
.sec-mode.warn { border-color: color-mix(in srgb, var(--warn) 45%, transparent); }
.sec-mode span { color: var(--text-dim); font-size: 0.76rem; }
.sec-note { color: var(--text-dim); font-size: 0.8rem; margin: 0.4rem 0 0.8rem; }
.sec-secret {
  display: inline-block; font-size: 0.72rem; word-break: break-all;
  background: var(--track); border-radius: 8px; padding: 0.15rem 0.5rem;
}
.sec-passkey-row {
  display: flex; align-items: center; justify-content: space-between;
  min-height: var(--row-height); padding: 3px 0; font-size: 0.86rem; gap: .5rem; flex-wrap: wrap; overflow-wrap: anywhere;
  border-bottom: 1px solid var(--glass-border);
}
.sec-created { color: var(--text-dim); font-size: 0.72rem; }
.totp-setup {
  display: flex; align-items: flex-start; gap: 1.2rem; flex-wrap: wrap;
}
.totp-qr {
  width: 180px; height: 180px; border-radius: 12px;
  background: #fff; padding: 8px; flex-shrink: 0;
}
.totp-links { min-width: 0; }
</style>
