// 全局账号选择：顶部胶囊切换器与各视图（任务/资源/扫描）共享。
// null = 全部账号；选择持久化到 localStorage，账号被删除或部署退化为单账号时自动回落。
import { ref } from 'vue'
import { api } from './api'

export interface AccountInfo {
  account_id: number
  display_name: string | null
  auth_state: string
}

const STORAGE_KEY = 'icloudx-account'

// 共享图库在后端以 "SharedSync-<标识>" 命名；界面上用友好名称 + 短标识展示，
// 完整标识仍可通过 title 获得。标识通常形如 20250612-ABCDEF12，取前 8 位足以区分。
const SHARED_LIBRARY_RE = /^SharedSync-(.+)$/i
const SHORT_ID_LEN = 8

export function sharedLibraryId(name: string | null | undefined): string | null {
  const m = name ? SHARED_LIBRARY_RE.exec(name) : null
  return m ? m[1] : null
}

/** 共享图库名称 → 本地化标签（非共享图库原名返回）。 */
export function sharedLibraryLabel(
  name: string,
  t: (key: string, params?: Record<string, string | number>) => string,
): string {
  const id = sharedLibraryId(name)
  if (!id) return name
  const short = id.length > SHORT_ID_LEN ? `${id.slice(0, SHORT_ID_LEN)}…` : id
  return t('auth.sharedLibraryLabel', { id: short })
}

// 只要 {account_id, display_name} 形状的载荷（进度/表格行）都可用
export function accountLabel(
  a: { account_id: number; display_name: string | null },
  t: (key: string, params?: Record<string, string | number>) => string,
): string {
  // 无账号信息（未输入过 Apple ID）时以「账号 #id」兜底，绝不展示「未命名账号」
  if (!a.display_name) return t('auth.accountNo', { id: a.account_id })
  return sharedLibraryLabel(a.display_name, t)
}

export const accounts = ref<AccountInfo[]>([])
// null = 全部账号（聚合口径）
export const selectedAccountId = ref<number | null>(restore())

function restore(): number | null {
  const raw = localStorage.getItem(STORAGE_KEY)
  if (raw == null) return null
  const n = Number(raw)
  return Number.isFinite(n) && n > 0 ? n : null
}

export function selectAccount(id: number | null): void {
  selectedAccountId.value = id
  if (id == null) localStorage.removeItem(STORAGE_KEY)
  else localStorage.setItem(STORAGE_KEY, String(id))
}

// 并发调用共享同一个在途请求：路由守卫、App 引导、认证页同时刷新时只发一次。
let inflight: Promise<AccountInfo[] | null> | null = null
let lastResult: AccountInfo[] | null = null
let lastFetchedAt = 0

/**
 * 刷新账号清单；返回清单，请求失败（未登录等）返回 null——路由守卫据此区分「没有账号」与「读取失败」
 * （失败时不重定向，维持原目标，与拆分前 probeNoAccounts 的语义一致）。
 * maxAgeMs：允许复用多久以内的上一次结果（默认 0 = 总是重新请求）。整页加载时
 * App 挂载与路由守卫先后（而非并发）各拉一次，给这两处一个短复用窗口即可合并为一次；
 * 变更账号后的显式刷新不传该参数，保证读到最新状态。
 */
export function refreshAccounts(opts: { maxAgeMs?: number } = {}): Promise<AccountInfo[] | null> {
  const maxAge = opts.maxAgeMs ?? 0
  if (inflight) return inflight
  if (maxAge > 0 && lastResult !== null && Date.now() - lastFetchedAt < maxAge) {
    return Promise.resolve(lastResult)
  }
  inflight = (async () => {
    try {
      const r = await api.get<{ accounts: AccountInfo[] }>('/api/v1/accounts')
      accounts.value = r.accounts
      lastResult = r.accounts
      lastFetchedAt = Date.now()
      // 选中的账号已被删除 → 回落全部账号
      if (
        selectedAccountId.value != null &&
        !r.accounts.some((a) => a.account_id === selectedAccountId.value)
      ) {
        selectAccount(null)
      }
      return r.accounts
    } catch {
      // 未登录（401）等场景静默：顶部选择器在账号列表为空时不渲染；返回 null 让守卫维持原目标
      return null
    }
  })().finally(() => {
    inflight = null
  })
  return inflight
}
