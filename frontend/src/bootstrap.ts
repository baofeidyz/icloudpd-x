// 页面引导态：/api/v1/auth/setup-required 是公开接口，路由守卫每次导航都要读
// （setup_required 决定是否放行 /login），App 顶栏也要读其中的 tailscale_supported。
// 之前两处各自 fetch，首次加载同一接口发两次；这里统一入口：并发调用共享在途请求，
// 最近一次结果以 ref 形式供 App 直接消费（守卫总在任何路由渲染前完成）。
import { ref } from 'vue'

export interface SetupInfo {
  setup_required: boolean
  tailscale_supported?: boolean
  password_login_disabled?: boolean
}

export const setupInfo = ref<SetupInfo | null>(null)

let inflight: Promise<SetupInfo> | null = null

export function fetchSetupRequired(): Promise<SetupInfo> {
  if (inflight) return inflight
  inflight = fetch('/api/v1/auth/setup-required', { credentials: 'same-origin' })
    .then((resp) => resp.json() as Promise<SetupInfo>)
    .then((data) => {
      setupInfo.value = data
      return data
    })
    .finally(() => {
      inflight = null
    })
  return inflight
}
