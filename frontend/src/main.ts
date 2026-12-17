import { createApp } from 'vue'
import { createRouter, createWebHistory } from 'vue-router'
import App from './App.vue'
import './style.css'

import DashboardView from './views/DashboardView.vue'
import ScansView from './views/ScansView.vue'
import CloudAuthView from './views/CloudAuthView.vue'
import VerifyView from './views/VerifyView.vue'
import TailscaleView from './views/TailscaleView.vue'
import TelegramView from './views/TelegramView.vue'
import SecurityView from './views/SecurityView.vue'
import LoginView from './views/LoginView.vue'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/login', component: LoginView },
    { path: '/', component: DashboardView },
    { path: '/scans', component: ScansView },
    { path: '/icloud-auth', component: CloudAuthView },
    { path: '/verify', component: VerifyView },
    { path: '/tailscale', component: TailscaleView },
    { path: '/telegram', component: TelegramView },
    { path: '/security', component: SecurityView },
  ],
})

// 会话探针：/api/v1/auth/csrf 带 require_admin，无会话即 401。
// 用裸 fetch 绕开 api.ts 拦截器，避免其 401 → location.href 的副作用。
// 不做结果缓存：避免登出/改密后缓存失效问题，每次导航多一次本地小请求可接受。
async function probeSession(): Promise<boolean> {
  try {
    const resp = await globalThis.fetch('/api/v1/auth/csrf', { credentials: 'same-origin' })
    return resp.ok
  } catch {
    return false
  }
}

// 账号探针：尚未添加任何 Apple ID 时尚无备份可言，仪表盘全是空态指标。
// 仅在目标为 / 时调用（其他页面允许自由访问，不做强制引导）。
async function probeNoAccounts(): Promise<boolean> {
  try {
    const resp = await globalThis.fetch('/api/v1/accounts', { credentials: 'same-origin' })
    if (!resp.ok) return false
    const data = (await resp.json()) as { accounts?: unknown[] }
    return !Array.isArray(data.accounts) || data.accounts.length === 0
  } catch {
    return false
  }
}

// 路由守卫：未配置管理员密码引导至 /login（setup 流程）；已配置密码后，
// 未登录访问任何页面跳 /login（不再先闪一屏仪表盘再被 api.ts 弹走），
// 已登录访问 /login 则直接回仪表盘。
// 已登录但一个 Apple ID 都没有时，进入 / 重定向到认证页引导添加账号。
router.beforeEach(async (to) => {
  try {
    const resp = await fetch('/api/v1/auth/setup-required')
    const data = await resp.json()
    if (data.setup_required) return to.path === '/login' ? true : '/login'
    const authed = await probeSession()
    if (!authed) return to.path === '/login' ? true : '/login'
    if (to.path === '/login') return '/'
    if (to.path === '/' && (await probeNoAccounts())) return '/icloud-auth'
  } catch {
    // 探测接口不可达（服务重启中）：维持原目标，由页面自身的 API 错误提示兜底
    return true
  }
  return true
})

createApp(App).use(router).mount('#app')
