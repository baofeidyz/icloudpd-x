import { describe, expect, it } from 'vitest'
import { verdict, type DashboardData, type Factors } from './dashboardStatus'
import { locale } from './i18n'

describe('dashboard verdict', () => {
  it.each<[string, Factors]>([
    ['未能获取完整清单', { coverage_ok: false }],
    ['等待再次扫描确认', { coverage_ok: false, incremental: true }],
    ['两次扫描结果不一致', { confirmation_scan_matches: false }],
    ['2 个文件损坏', { corrupted_resources: 2, insufficiently_verified_resources: 2 }],
    ['3 个文件待校验', { insufficiently_verified_resources: 3 }],
    ['1,762 个文件待备份', { missing_resources: 1762 }],
    ['3 个任务等待重试', { unresolved_tasks: 3, waiting_retry: 3 }],
    ['文件排队中', { unresolved_tasks: 4, waiting_retry: 3 }],
    ['需要登录 iCloud', { waiting_auth: true, failed_tasks: 5 }],
    ['5 个任务失败', { failed_tasks: 5, missing_resources: 7 }],
    ['暂时无法确认备份是否完整', {}],
  ])('%s', (label, factors) => {
    locale.value = 'zh-Hans'
    const s: DashboardData = {
      completion: { state_label: '覆盖不确定', denominators: { resources: 2000 }, factors },
    }
    expect(verdict(s).label).toBe(label)
    expect(verdict({ ...s, scan_in_progress: true }).label).toBe('正在扫描图库')
  })
})
