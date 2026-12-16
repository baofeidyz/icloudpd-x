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

// 未配置管理员密码时引导至 /login（setup 流程）
router.beforeEach(async (to) => {
  if (to.path === '/login') return true
  try {
    const resp = await fetch('/api/v1/auth/setup-required')
    const data = await resp.json()
    if (data.setup_required) return '/login'
    return true
  } catch {
    return true
  }
})

createApp(App).use(router).mount('#app')
