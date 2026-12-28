<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import Icon from './components/Icon.vue'
import { useTheme, type ThemeMode } from './theme'
import { LOCALES, pageTitle, useI18n, type Locale } from './i18n'
import { setupInfo } from './bootstrap'
import { accountLabel, accounts, refreshAccounts, selectAccount, selectedAccountId } from './accountStore'
import { SSE_FALLBACK_POLL_MS, subscribeEvents } from './events'

const route = useRoute()
const router = useRouter()
const { mode, cycle } = useTheme()
const { t, locale, setLocale } = useI18n()

const isAuthPage = computed(() => route.path === '/login')

// 非 Docker 部署时隐藏「远程访问」模块：读路由守卫已经拉到的 setup-required 结果
// （bootstrap.ts 共享在途请求；守卫总在任何路由渲染前完成，这里不再单独请求）
const tsSupported = computed(() => setupInfo.value?.tailscale_supported !== false)
const themeIcon = computed(() => (mode.value === 'auto' ? 'contrast' : mode.value === 'light' ? 'sun' : 'moon'))
const themeTitle = computed(() => {
  const label = mode.value === 'auto' ? 'auto' : mode.value
  return `${t('action.theme')} · ${label}`
})

const links = computed(() => {
  const base = [
    { path: '/', key: 'nav.dashboard', icon: 'dashboard' },
    { path: '/icloud-auth', key: 'nav.auth', icon: 'key' },
    { path: '/scans', key: 'nav.scans', icon: 'scan' },
    { path: '/verify', key: 'nav.verify', icon: 'verify' },
    { path: '/backups', key: 'nav.backups', icon: 'download' },
    { path: '/cleanup', key: 'nav.cleanup', icon: 'trash' },
    { path: '/security', key: 'nav.security', icon: 'lock' },
  ]
  if (tsSupported.value) {
    base.push({ path: '/tailscale', key: 'nav.tailscale', icon: 'tailscale' })
  }
  // Telegram 是功能渠道而非环境依赖：dock 常驻（不做条件显隐）
  base.push({ path: '/telegram', key: 'nav.telegram', icon: 'telegram' })
  base.push({ path: '/webhooks', key: 'nav.webhooks', icon: 'webhook' })
  return base
})

// iCloud 会话状态保鲜：SSE snapshot（建连/重连）+ 30s 兜底轮询（会话过期无事件）
const unauthAccounts = computed(() =>
  accounts.value.filter((a) => a.auth_state !== 'AUTHENTICATED'),
)
const authAlertTitle = computed(() => {
  const names = unauthAccounts.value
    .filter((a) => a.display_name)
    .map((a) => a.display_name as string)
    .join('、')
  // 无账号信息时不展示「未命名账号」前缀，只给提示语
  return names ? `${names} · ${t('auth.sessionHint')}` : t('auth.sessionHint')
})
// 无账号信息（未输入过 Apple ID）时按钮语义是「登录」而非「重新登录」
const unauthNeedsFirstLogin = computed(
  () => unauthAccounts.value.length > 0 && unauthAccounts.value.every((a) => !a.display_name),
)
let stopAccountPoll: (() => void) | null = null
let accountTimer: number | null = null

async function logout(): Promise<void> {
  await globalThis.fetch('/api/v1/auth/logout', { method: 'POST' })
  router.push('/login')
}

// 整页刷新后的 CSRF 引导与账号清单：路由守卫已在首次导航时探测过会话（csrf 走
// cookie/内存共享），这里只负责后续的周期刷新；并发中的账号请求与守卫共享。
// 文档标题跟随路由与语言：「<页面名> · iCloudPD X」。
watch(
  [() => route.meta.titleKey as string | undefined, locale],
  ([key]) => {
    document.title = pageTitle(t(key ?? 'nav.notFound'))
  },
  { immediate: true },
)

onMounted(() => {
  // 与路由守卫的首次拉取合并（3s 复用窗口；两者只相隔数毫秒）
  void refreshAccounts({ maxAgeMs: 3000 })
  // SSE 建连即到达的 snapshot 与挂载时的拉取只相隔毫秒：短复用窗口内合并
  const unsub = subscribeEvents('snapshot', () => void refreshAccounts({ maxAgeMs: 3000 }))
  accountTimer = window.setInterval(() => void refreshAccounts(), SSE_FALLBACK_POLL_MS)
  stopAccountPoll = () => {
    unsub()
    if (accountTimer != null) clearInterval(accountTimer)
  }
})

onUnmounted(() => stopAccountPoll?.())

// 登录成功（离开登录页）后重新拉取账号清单，驱动顶部选择器
watch(isAuthPage, (authPage, wasAuthPage) => {
  if (wasAuthPage && !authPage) void refreshAccounts()
})

function onAccountChange(e: Event): void {
  const v = (e.target as HTMLSelectElement).value
  selectAccount(v === '' ? null : Number(v))
}
</script>

<template>
  <!-- 登录/设置页：全屏独立布局，无 Dock 无顶栏 -->
  <router-view v-if="isAuthPage" />

  <template v-else>
    <!-- 顶部悬浮行：品牌胶囊 + 账号胶囊并排居中（账号紧邻主胶囊右侧） -->
    <div class="top-row">
      <div class="top-capsule">
        <div class="logo"><img src="/favicon.png" alt="iCloudPD X" class="logo-img" /></div>
        <b>iCloudPD X</b>
        <div class="sep"></div>
        <select
          class="input lang-select"
          :aria-label="t('action.language')"
          :value="locale"
          @change="setLocale(($event.target as HTMLSelectElement).value as Locale)"
        >
          <option v-for="l in LOCALES" :key="l.value" :value="l.value">{{ l.label }}</option>
        </select>
        <button class="icon-btn" :title="themeTitle" :aria-label="themeTitle" @click="cycle()">
          <Icon :name="themeIcon" :size="17" />
        </button>
        <button class="icon-btn" :title="t('action.logout')" :aria-label="t('action.logout')" @click="logout">
          <Icon name="logout" :size="17" />
        </button>
      </div>

      <!-- 账号胶囊：单账号只读展示（知道当前是谁在用）；
           多账号变为切换器，选择全局生效（任务/资源过滤、扫描目标） -->
      <div v-if="accounts.length > 0" class="account-capsule">
        <Icon v-if="accounts.length > 1" name="user" :size="15" style="flex-shrink: 0; color: var(--text-dim)" />
        <span
          v-if="accounts.length === 1 && accounts[0]!.display_name"
          class="account-name"
          :title="accounts[0]!.display_name"
        >
          {{ accountLabel(accounts[0]!, t) }}
        </span>
        <select
          v-else-if="accounts.length > 1"
          class="input lang-select"
          :aria-label="t('auth.accounts')"
          :value="selectedAccountId ?? ''"
          @change="onAccountChange"
        >
          <option value="">{{ t('auth.allAccounts') }}</option>
          <option v-for="a in accounts" :key="a.account_id" :value="a.account_id">
            {{ accountLabel(a, t) }}
          </option>
        </select>
        <!-- iCloud 会话失效：警示按钮引导前往认证页（登录成功后自动消失） -->
        <button
          v-if="unauthAccounts.length > 0"
          class="auth-alert"
          :title="authAlertTitle"
          @click="router.push('/icloud-auth')"
        >
          <Icon name="key" :size="13" /> {{ unauthNeedsFirstLogin ? t('auth.loginIcloud') : t('auth.relogin') }}
        </button>
      </div>
    </div>

    <main class="page">
      <router-view />
    </main>

    <!-- 数据安全与免责声明：全站页脚常驻（数据无价，备份责任归属用户的诚实披露） -->
    <p class="site-disclaimer">{{ t('app.disclaimer') }}</p>

    <!-- 底部悬浮 Dock -->
    <div class="dock-wrap">
      <nav class="dock">
        <!-- 图标-only 链接：aria-label 提供无障碍名称；.tip 为鼠标悬停/键盘焦点共用的可视提示 -->
        <router-link
          v-for="l in links"
          :key="l.path"
          :to="l.path"
          :class="{ active: route.path === l.path }"
          :aria-label="t(l.key)"
          :aria-current="route.path === l.path ? 'page' : undefined"
        >
          <Icon :name="l.icon" :size="20" />
          <span class="tip" aria-hidden="true">{{ t(l.key) }}</span>
        </router-link>
      </nav>
    </div>
  </template>
</template>

<style scoped>
.lang-select {
  width: auto;
  padding: 0.28rem 0.7rem;
  font-size: 0.78rem;
  border-radius: 999px;
  /* 文字水平居中：text-align-last 兜底 select 渲染（Chrome 对 select 的 text-align 需要它） */
  text-align: center;
  text-align-last: center;
}
.logo-img {
  width: 18px;
  height: 18px;
  border-radius: 5px;
  display: block;
}
/* 免责声明页脚：低调常驻，不与 Dock 争夺注意力（Dock 是 fixed 悬浮） */
.site-disclaimer {
  max-width: 46rem;
  margin: 0.6rem auto 6.2rem;
  padding: 0 1.5rem;
  color: var(--text-dim);
  font-size: 0.68rem;
  line-height: 1.6;
  text-align: center;
  opacity: 0.75;
}
</style>
