// 仪表盘 / 校验页操作按钮的"有无事可做"判定（纯函数；输入是 /api/v1/status 的子集）。
// 从状态响应里提取，避免各页面各自解读字段。

export interface StatusLike {
  failed_tasks?: number
  completion?: {
    resource_complete?: number
    resource_on_disk?: number
    denominators?: { assets?: number; resources?: number }
    // 判定因子明细（后端 summary().factors；旧后端缺失）
    factors?: {
      missing_resources?: number
      insufficiently_verified_resources?: number
      size_match_only_resources?: number
    } | null
  } | null
  scan_in_progress?: boolean
  active_tasks?: number
  queue?: { pending?: number; retry_wait?: number } | null
}

/** 有失败任务才允许「重试全部失败」。 */
export function canRetryFailed(s: StatusLike | null | undefined): boolean {
  return (s?.failed_tasks ?? 0) > 0
}

/**
 * 有本机文件才允许「重新校验」：校验是对已下载文件重新哈希，
 * 一个文件都没有（从未备份）时没有任何可校验对象。
 * 旧后端缺 resource_on_disk 时回退 resource_complete。
 */
export function hasVerifiableFiles(s: StatusLike | null | undefined): boolean {
  const c = s?.completion
  if (!c) return false
  const local = c.resource_on_disk ?? c.resource_complete ?? 0
  return local > 0
}

// ---------- 「开始备份」按钮门禁（纯函数；输入是 /api/v1/status 的子集） ----------
// 口径：最新成功扫描的清单里，还有多少文件没在本机。这个数 > 0 才允许开始备份；
// 归零（备份完成）后按钮禁用，直到一次新扫描再次发现未备份的文件。
// 与后端 Reconciler.build_plan 的差异判定同源：本机没有的文件、有文件但不可信
// （损坏 / 校验等级不足）的文件会生成下载任务；按文件名+大小匹配到、等待后台
// 哈希核验的本地文件已在盘上，不重下，不计入。

/** 备份队列有活动（执行中 / 待执行 / 重试等待）。批间休息（pending>0）仍算进行中。 */
export function backupQueueBusy(s: StatusLike | null | undefined): boolean {
  return (
    (s?.active_tasks ?? 0) > 0 ||
    (s?.queue?.pending ?? 0) > 0 ||
    (s?.queue?.retry_wait ?? 0) > 0
  )
}

/**
 * 最新清单里尚未在本机的文件数（≈ 点「开始备份」会排入队列的下载条数）。
 * 旧后端缺 factors 时返回 null：无法判定，调用方须回退旧行为——
 * 绝不能把「不知道」当成「已是最新」而禁用按钮。
 */
export function outstandingFiles(s: StatusLike | null | undefined): number | null {
  const f = s?.completion?.factors
  if (!f) return null
  const n =
    (f.missing_resources ?? 0) +
    (f.insufficiently_verified_resources ?? 0) -
    (f.size_match_only_resources ?? 0)
  return Math.max(0, n)
}

/** 清单里是否有可备份的文件（分母为 0 = 从未扫描 / 空图库 / 未解析出必需资源）。 */
function hasManifestFiles(s: StatusLike | null | undefined): boolean {
  return (s?.completion?.denominators?.resources ?? 0) > 0
}

/**
 * 备份完成：队列空闲，且最新清单的文件已全部在本机。
 * 与扫描是否进行中无关（扫描只读云端，不改变「文件是否在本机」）。
 * 分母为 0 时恒为 false——没有清单就不构成「完成」（诚实原则）。
 */
export function backupUpToDate(s: StatusLike | null | undefined): boolean {
  return !backupQueueBusy(s) && hasManifestFiles(s) && outstandingFiles(s) === 0
}

export type BackupStartGate = 'ready' | 'scanning' | 'up_to_date' | 'nothing'

/**
 * 「开始备份」按钮的可用性（仅用于队列为空闲的分支；队列有活动时按钮是「暂停/恢复」）。
 * - ready：清单里还有文件没在本机 → 可点
 * - scanning：扫描进行中 → 等扫描完成
 * - up_to_date：备份完成 → 需先扫描出新文件
 * - nothing：没有可备份的清单（从未扫描 / 空图库）→ 需先扫描
 */
export function backupStartGate(s: StatusLike | null | undefined): BackupStartGate {
  if (backupUpToDate(s)) return 'up_to_date'
  if (s?.scan_in_progress) return 'scanning'
  const outstanding = outstandingFiles(s)
  if (outstanding === null || outstanding > 0) return 'ready'
  return 'nothing'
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
