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

// 只要 {account_id, display_name} 形状的载荷（进度/表格行）都可用
export function accountLabel(
  a: { account_id: number; display_name: string | null },
  t: (k: string, params?: Record<string, string | number>) => string,
): string {
  // 无账号信息（未输入过 Apple ID）时以「账号 #id」兜底，绝不展示「未命名账号」
  return a.display_name || t('auth.accountNo', { id: a.account_id })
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

export async function refreshAccounts(): Promise<void> {
  try {
    const r = await api.get<{ accounts: AccountInfo[] }>('/api/v1/accounts')
    accounts.value = r.accounts
    // 选中的账号已被删除 → 回落全部账号
    if (
      selectedAccountId.value != null &&
      !r.accounts.some((a) => a.account_id === selectedAccountId.value)
    ) {
      selectAccount(null)
    }
  } catch {
    // 未登录（401）等场景静默：顶部选择器在账号列表为空时不渲染
  }
}
