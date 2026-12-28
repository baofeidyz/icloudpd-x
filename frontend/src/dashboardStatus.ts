import { d, type DashboardKey } from './dashboardText'

export interface Factors {
  coverage_ok?: boolean
  incremental?: boolean
  validation_passed?: boolean
  confirmation_scan_matches?: boolean | null
  waiting_auth?: boolean
  failed_tasks?: number
  waiting_retry?: number
  unresolved_tasks?: number
  missing_components?: number
  corrupted_resources?: number
  insufficiently_verified_resources?: number
  missing_resources?: number
  size_match_only_resources?: number
  pending_bytes?: number
  pending_unknown?: number
}

export interface Activity {
  scan_started?: string
  mode?: string
  full_at?: string
  observed?: number
  changes?: number
  verification?: { mode?: string; started_at?: string; checked?: number; issues?: number }
  last_download?: string
  free_bytes?: number
  needs_login?: boolean
  connected: number
  accounts: number
  schedule?: { scan?: string; verify?: string }
}

export interface DashboardData {
  completion: {
    state_label: string
    complete?: boolean
    empty_library?: boolean
    zero_required_tracked?: boolean
    factors?: Factors
    denominators: { resources: number }
  }
  activity?: Activity
  last_scan_at?: string | null
  last_verification_at?: string | null
  sync_paused?: boolean
  sync_ever_started?: boolean
  active_tasks?: number
  failed_tasks?: number
  scan_in_progress?: boolean
  active_downloads?: unknown[]
}

// Presentation only. The backend remains authoritative for completion and the backup gate.
export function verdict(s: DashboardData) {
  const c = s.completion
  const f = c.factors ?? {}
  const result = (key: DashboardKey, help: DashboardKey, tone = 'warn', count = 0) => ({
    label: d(key, count),
    detail: d(help),
    tone,
  })
  if (s.scan_in_progress) return result('scanning', 'waitHelp', 'run')
  if (c.complete) return result((s.activity?.accounts ?? 1) > 1 ? 'all' : 'done', 'doneHelp', 'ok')
  if (s.activity?.needs_login || f.waiting_auth || c.state_label === '等待认证')
    return result('auth', 'loginHelp', 'bad')
  if (f.failed_tasks) return result('failures', 'retryHelp', 'bad', f.failed_tasks)
  if (f.corrupted_resources) return result('corrupt', 'verifyHelp', 'bad', f.corrupted_resources)
  if (c.state_label === '未开始' && !c.denominators.resources) return result('initial', 'scanHelp', 'neutral')
  if (c.empty_library) return result('empty', 'scanHelp', 'neutral')
  if (s.sync_paused && s.sync_ever_started !== false && f.unresolved_tasks) return result('paused', 'resumeHelp')
  if (f.waiting_retry && f.waiting_retry === f.unresolved_tasks)
    return result('retry', 'waitHelp', 'warn', f.waiting_retry)
  if (s.active_downloads?.length) return result('downloading', 'waitHelp', 'run')
  if (f.unresolved_tasks) return result('queued', 'waitHelp', 'run')
  if (
    f.validation_passed === false ||
    (f.coverage_ok === false && !f.incremental) ||
    f.missing_components ||
    c.zero_required_tracked
  )
    return result('coverage', 'scanHelp')
  if (f.missing_resources) return result('missing', 'backupHelp', 'warn', f.missing_resources)
  if (f.insufficiently_verified_resources)
    return result('unverified', 'verifyHelp', 'run', f.insufficiently_verified_resources)
  if (f.confirmation_scan_matches === false) return result('mismatch', 'scanHelp')
  if (c.state_label === '待确认扫描' || f.incremental) return result('confirm', 'confirmHelp', 'run')
  return result('unknown', 'scanHelp')
}
