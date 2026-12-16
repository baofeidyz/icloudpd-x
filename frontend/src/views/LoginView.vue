<script setup lang="ts">
import { ref, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { api, setCsrfToken } from '../api'
import { LOCALES, useI18n, type Locale } from '../i18n'
import { authenticatePasskey, webauthnAvailable } from '../webauthn'

const router = useRouter()
const { t, locale, setLocale } = useI18n()
const password = ref('')
const totpCode = ref('')
const error = ref('')
const loading = ref(false)
// MFA 状态（2026-12）：通行密钥注册后密码登录整体禁用；TOTP 启用后需二次输入动态码
const passwordDisabled = ref(false)
const totpRequired = ref(false)
const passkeyReady = ref(false)
const passkeyStateKey = ref('')
const passkeyOptions = ref<any>(null)
const passkeyBusy = ref(false)

const wa = webauthnAvailable()

onMounted(async () => {
  try {
    const s = await api.get<{ setup_required: boolean; password_login_disabled?: boolean }>(
      '/api/v1/auth/setup-required',
    )
    passwordDisabled.value = s.password_login_disabled === true
  } catch {
    /* 保持默认 */
  }
  // 通行密钥挑战：404（未注册）时隐藏入口
  if (wa && !passwordDisabled.value) {
    try {
      const r = await api.get<{ options: unknown; state_key: string }>(
        '/api/v1/auth/passkey/login-options',
      )
      passkeyOptions.value = r.options
      passkeyStateKey.value = r.state_key
      passkeyReady.value = true
    } catch {
      passkeyReady.value = false
    }
  } else if (passwordDisabled.value && wa) {
    await loadPasskeyOptions()
  }
})

async function loadPasskeyOptions() {
  try {
    const r = await api.get<{ options: unknown; state_key: string }>(
      '/api/v1/auth/passkey/login-options',
    )
    passkeyOptions.value = r.options
    passkeyStateKey.value = r.state_key
    passkeyReady.value = true
  } catch {
    passkeyReady.value = false
  }
}

async function submit() {
  error.value = ''
  loading.value = true
  try {
    const setupRequired = await api.get<{ setup_required: boolean }>('/api/v1/auth/setup-required')
    const body: Record<string, string> = { password: password.value }
    if (totpRequired.value && totpCode.value) body.code = totpCode.value
    const resp = setupRequired.setup_required
      ? await api.post<{ csrf_token: string }>('/api/v1/auth/setup', { password: password.value })
      : await api.post<{ csrf_token: string }>('/api/v1/auth/login', body)
    setCsrfToken(resp.csrf_token)
    router.push('/')
  } catch (e: any) {
    if (e.code === 'PASSWORD_DISABLED') {
      passwordDisabled.value = true
      await loadPasskeyOptions()
      error.value = t('login.passwordDisabled')
    } else if (e.code === 'TOTP_REQUIRED') {
      totpRequired.value = true
      error.value = t('login.totpRequired')
    } else if (e.code === 'TOTP_INVALID') {
      error.value = t('login.totpInvalid')
    } else {
      error.value = e.message ?? t('login.failed')
    }
  } finally {
    loading.value = false
  }
}

async function passkeyLogin() {
  error.value = ''
  passkeyBusy.value = true
  try {
    if (!passkeyOptions.value) await loadPasskeyOptions()
    const response = await authenticatePasskey(passkeyOptions.value)
    const resp = await api.post<{ csrf_token: string }>('/api/v1/auth/passkey/login', {
      state_key: passkeyStateKey.value,
      response,
    })
    setCsrfToken(resp.csrf_token)
    router.push('/')
  } catch (e: any) {
    error.value = e.message ?? t('login.passkeyFailed')
    // 挑战一次性：失败后取新挑战
    await loadPasskeyOptions()
  } finally {
    passkeyBusy.value = false
  }
}
</script>

<template>
  <div class="login-wrap">
    <div class="login-lang">
      <select
        class="input lang-select"
        :aria-label="t('action.language')"
        :value="locale"
        @change="setLocale(($event.target as HTMLSelectElement).value as Locale)"
      >
        <option v-for="l in LOCALES" :key="l.value" :value="l.value">{{ l.label }}</option>
      </select>
    </div>
    <div class="login-card">
      <div class="login-logo"><img src="/icon-512.png" alt="iCloudPD X" /></div>
      <h2>{{ t('login.title') }}</h2>
      <div v-if="error" class="error-box">{{ error }}</div>

      <!-- 密码登录：通行密钥注册后整体禁用（服务端也拒绝），此处同步隐藏 -->
      <form v-if="!passwordDisabled" @submit.prevent="submit">
        <input
          v-model="password"
          class="input"
          type="password"
          :placeholder="t('login.placeholder')"
          style="width: 100%; margin-bottom: 0.9rem"
          autofocus
        />
        <input
          v-if="totpRequired"
          v-model="totpCode"
          class="input"
          type="text"
          inputmode="numeric"
          maxlength="6"
          :placeholder="t('login.totpPlaceholder')"
          style="width: 100%; margin-bottom: 0.9rem; letter-spacing: 0.3em; text-align: center"
          autofocus
        />
        <button class="btn primary" type="submit" :disabled="loading || !password" style="width: 100%; justify-content: center">
          {{ loading ? '…' : t('login.submit') }}
        </button>
      </form>

      <!-- 通行密钥登录（HTTPS / localhost 才可用） -->
      <template v-if="passkeyReady">
        <div v-if="!passwordDisabled" class="login-divider">{{ t('login.or') }}</div>
        <button class="btn primary" :disabled="passkeyBusy" style="width: 100%; justify-content: center" @click="passkeyLogin">
          {{ passkeyBusy ? '…' : t('login.passkey') }}
        </button>
      </template>
      <p v-if="passwordDisabled && !passkeyReady" class="login-warn">{{ t('login.passkeyUnavailable') }}</p>
    </div>
  </div>
</template>

<style scoped>
.login-wrap {
  position: relative;
  min-height: 100vh;
  display: grid;
  place-items: center;
  padding: 1.5rem;
}
.login-lang {
  position: absolute;
  top: 1.2rem;
  right: 1.5rem;
}
.lang-select {
  width: auto;
  padding: 0.35rem 1.6rem 0.35rem 0.75rem;
  font-size: 0.8rem;
  border-radius: 999px;
}
.login-card {
  width: 350px;
  padding: 2.2rem 2rem;
  border-radius: 30px;
}
.login-logo {
  width: 52px; height: 52px; border-radius: 17px; margin: 0 auto 1.1rem;
  overflow: hidden;
}
.login-logo img {
  width: 100%; height: 100%; object-fit: cover; display: block;
}
h2 { font-size: 1.15rem; text-align: center; font-weight: 700; margin-bottom: 1.4rem; }
.login-divider {
  display: flex; align-items: center; gap: 0.6rem;
  color: var(--text-dim); font-size: 0.72rem;
  margin: 1.1rem 0;
}
.login-divider::before, .login-divider::after {
  content: ''; flex: 1; height: 1px; background: var(--glass-border);
}
.login-warn {
  color: var(--text-dim); font-size: 0.76rem; text-align: center; margin-top: 0.8rem;
}
</style>
