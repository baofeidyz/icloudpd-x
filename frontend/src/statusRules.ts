// 仪表盘 / 校验页操作按钮的"有无事可做"判定（纯函数；输入是 /api/v1/status 的子集）。
// 从状态响应里提取，避免各页面各自解读字段。

export interface StatusLike {
  failed_tasks?: number
  completion?: {
    resource_complete?: number
    resource_on_disk?: number
    denominators?: { assets?: number; resources?: number }
  } | null
}

/** 有失败任务才允许「重试全部失败」。 */
export function canRetryFailed(s: StatusLike | null | undefined): boolean {
  return (s?.failed_tasks ?? 0) > 0
}

/**
 * 有本机文件才允许「重新校验」：校验是对已下载文件重新哈希，
 * 一个文件都没有（从未同步）时没有任何可校验对象。
 * 旧后端缺 resource_on_disk 时回退 resource_complete。
 */
export function hasVerifiableFiles(s: StatusLike | null | undefined): boolean {
  const c = s?.completion
  if (!c) return false
  const local = c.resource_on_disk ?? c.resource_complete ?? 0
  return local > 0
}

/** 云端什么都没观察到（从未成功扫描）：此时尚不构成"覆盖不完整"告警。 */
export function nothingTracked(s: StatusLike | null | undefined): boolean {
  const d = s?.completion?.denominators
  if (!d) return false
  return (d.assets ?? 0) === 0 && (d.resources ?? 0) === 0
}

// 备份目录占用快照（/api/v1/status 的 disk_usage：每个存储根一条，上次扫描本地索引时量出）
export interface DiskUsageRoot {
  storage_root_id: number
  account_ids?: number[]
  files: number
  bytes: number
  in_scope_files: number
  in_scope_bytes: number
  outside_files: number
  outside_bytes: number
  scanned_at?: string
}

export interface DiskUsageTotals {
  files: number
  bytes: number
  in_scope_files: number
  in_scope_bytes: number
  outside_files: number
  outside_bytes: number
  scanned_at: string | null
}

/** 把各存储根的占用快照加总（仪表盘整体口径）；没有有效快照（旧后端 / 从未扫描）→ null。 */
export function aggregateDiskUsage(roots: DiskUsageRoot[] | null | undefined): DiskUsageTotals | null {
  if (!roots || roots.length === 0) return null
  const total: DiskUsageTotals = {
    files: 0,
    bytes: 0,
    in_scope_files: 0,
    in_scope_bytes: 0,
    outside_files: 0,
    outside_bytes: 0,
    scanned_at: null,
  }
  for (const r of roots) {
    total.files += r.files
    total.bytes += r.bytes
    total.in_scope_files += r.in_scope_files
    total.in_scope_bytes += r.in_scope_bytes
    total.outside_files += r.outside_files
    total.outside_bytes += r.outside_bytes
    if (r.scanned_at && (!total.scanned_at || r.scanned_at > total.scanned_at)) total.scanned_at = r.scanned_at
  }
  return total
}
