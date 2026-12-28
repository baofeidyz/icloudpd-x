import { createApp } from 'vue'
import { createRouter, createWebHistory } from 'vue-router'
import App from './App.vue'
import './style.css'
import { refreshCsrf } from './api'
import { fetchSetupRequired } from './bootstrap'
import { refreshAccounts } from './accountStore'

import DashboardView from './views/DashboardView.vue'
import BackupsView from './views/BackupsView.vue'
import ScansView from './views/ScansView.vue'
import CloudAuthView from './views/CloudAuthView.vue'
import CleanupView from './views/CleanupView.vue'
import VerifyView from './views/VerifyView.vue'
import TailscaleView from './views/TailscaleView.vue'
import TelegramView from './views/TelegramView.vue'
import WebhookView from './views/WebhookView.vue'
import SecurityView from './views/SecurityView.vue'
import LoginView from './views/LoginView.vue'
import NotFoundView from './views/NotFoundView.vue'

// meta.titleKey：文档标题用的页面名（App.vue 据此设置「<页面名> · iCloudPD X」）
const router = createRouter({
  history: createWebHistory(),
  scrollBehavior(to, from, saved) {
    if (saved) return saved
    if (to.path !== from.path) return { top: 0 }
  },
  routes: [
    { path: '/login', component: LoginView, meta: { titleKey: 'nav.login' } },
    { path: '/', component: DashboardView, meta: { titleKey: 'nav.dashboard' } },
    { path: '/scans', component: ScansView, meta: { titleKey: 'nav.scans' } },
    { path: '/icloud-auth', component: CloudAuthView, meta: { titleKey: 'nav.auth' } },
    { path: '/backups', component: BackupsView, meta: { titleKey: 'nav.backups' } },
    { path: '/verify', component: VerifyView, meta: { titleKey: 'nav.verify' } },
    { path: '/cleanup', component: CleanupView, meta: { titleKey: 'nav.cleanup' } },
    { path: '/tailscale', component: TailscaleView, meta: { titleKey: 'nav.tailscale' } },
    { path: '/telegram', component: TelegramView, meta: { titleKey: 'nav.telegram' } },
    { path: '/webhooks', component: WebhookView, meta: { titleKey: 'nav.webhooks' } },
    { path: '/security', component: SecurityView, meta: { titleKey: 'nav.security' } },
    // 兜底：未知深链接渲染「页面不存在」而不是空白页
    { path: '/:pathMatch(.*)*', name: 'not-found', component: NotFoundView, meta: { titleKey: 'nav.notFound' } },
  ],
})

// 路由守卫：未配置管理员密码引导至 /login（setup 流程）；已配置密码后，
// 未登录访问任何页面跳 /login（不再先闪一屏仪表盘再被 api.ts 弹走），
// 已登录访问 /login 则直接回仪表盘。
// 已登录但一个 Apple ID 都没有时，进入 / 重定向到认证页引导添加账号。
// 三个探测都走共享入口（bootstrap.ts / api.ts / accountStore.ts）：与 App 挂载时的
// 引导请求并发共享同一个在途请求，每次页面加载每个接口只发一次。
router.beforeEach(async (to) => {
  try {
    const data = await fetchSetupRequired()
    if (data.setup_required) return to.path === '/login' ? true : '/login'
    // /api/v1/auth/csrf 带 require_admin，无会话即 401（裸 fetch，无 401 跳转副作用）
    const authed = await refreshCsrf()
    if (!authed) return to.path === '/login' ? true : '/login'
    if (to.path === '/login') return '/'
    if (to.path === '/') {
      const list = await refreshAccounts({ maxAgeMs: 3000 })
      if (list !== null && list.length === 0) return '/icloud-auth'
    }
  } catch {
    // 探测接口不可达（服务重启中）：维持原目标，由页面自身的 API 错误提示兜底
    return true
  }
  return true
})

createApp(App).use(router).mount('#app')
