import { describe, expect, it } from 'vitest'
import {
  aggregateDiskUsage,
  backupQueueBusy,
  backupStartGate,
  backupUpToDate,
  canRetryFailed,
  hasVerifiableFiles,
  nothingTracked,
  outstandingFiles,
  type DiskUsageRoot,
} from './statusRules'

describe('canRetryFailed', () => {
  it('有失败任务才可重试', () => {
    expect(canRetryFailed({ failed_tasks: 0 })).toBe(false)
    expect(canRetryFailed({})).toBe(false)
    expect(canRetryFailed(null)).toBe(false)
    expect(canRetryFailed({ failed_tasks: 3 })).toBe(true)
  })
})

describe('hasVerifiableFiles', () => {
  it('没有本机文件 → 不可校验', () => {
    expect(hasVerifiableFiles(null)).toBe(false)
    expect(hasVerifiableFiles({ completion: null })).toBe(false)
    expect(
      hasVerifiableFiles({
        completion: { resource_on_disk: 0, resource_complete: 0, denominators: { resources: 10 } },
      }),
    ).toBe(false)
  })
  it('有本机文件（含后台核验中）→ 可校验；旧后端缺 on_disk 回退 complete', () => {
    expect(
      hasVerifiableFiles({
        completion: { resource_on_disk: 4, resource_complete: 1, denominators: { resources: 10 } },
      }),
    ).toBe(true)
    expect(
      hasVerifiableFiles({ completion: { resource_complete: 2, denominators: { resources: 2 } } }),
    ).toBe(true)
  })
})

describe('nothingTracked', () => {
  it('分母全 0 才算未纳管', () => {
    expect(nothingTracked({ completion: { denominators: { assets: 0, resources: 0 } } })).toBe(true)
    expect(nothingTracked({ completion: { denominators: { assets: 1, resources: 0 } } })).toBe(false)
    expect(nothingTracked({})).toBe(false)
  })
})

describe('aggregateDiskUsage', () => {
  const root = (over: Partial<DiskUsageRoot> = {}): DiskUsageRoot => ({
    storage_root_id: 1,
    files: 10,
    bytes: 5000,
    in_scope_files: 4,
    in_scope_bytes: 2000,
    outside_files: 6,
    outside_bytes: 3000,
    scanned_at: '2026-12-22T10:00:00+00:00',
    ...over,
  })

  it('没有快照（旧后端 / 从未扫描）→ null', () => {
    expect(aggregateDiskUsage(undefined)).toBeNull()
    expect(aggregateDiskUsage(null)).toBeNull()
    expect(aggregateDiskUsage([])).toBeNull()
  })
  it('多个存储根加总，scanned_at 取最新', () => {
    expect(
      aggregateDiskUsage([
        root(),
        root({ storage_root_id: 2, files: 3, bytes: 900, in_scope_files: 3, in_scope_bytes: 900, outside_files: 0, outside_bytes: 0, scanned_at: '2026-12-23T08:00:00+00:00' }),
      ]),
    ).toEqual({
      files: 13,
      bytes: 5900,
      in_scope_files: 7,
      in_scope_bytes: 2900,
      outside_files: 6,
      outside_bytes: 3000,
      scanned_at: '2026-12-23T08:00:00+00:00',
    })
  })
})

describe('备份门禁：outstandingFiles / backupStartGate / backupUpToDate', () => {
  // 队列空闲的基础状态；分母 10 个文件
  const idle = (factors: Record<string, number>, extra: Record<string, unknown> = {}) => ({
    completion: { denominators: { assets: 5, resources: 10 }, factors },
    ...extra,
  })
  const allOnDisk = { missing_resources: 0, insufficiently_verified_resources: 0, size_match_only_resources: 0 }

  it('未在本机的文件数 = 缺失 + 不可信 − 本地索引待核验（已在盘上，不重下）', () => {
    expect(outstandingFiles(idle({ ...allOnDisk, missing_resources: 3 }))).toBe(3)
    expect(
      outstandingFiles(idle({ missing_resources: 1, insufficiently_verified_resources: 4, size_match_only_resources: 2 })),
    ).toBe(3)
    // 全部是本地索引命中（等待后台哈希核验）→ 没有需要下载的文件
    expect(outstandingFiles(idle({ insufficiently_verified_resources: 6, size_match_only_resources: 6 }))).toBe(0)
    // 旧后端缺 factors → null（不知道），绝不当成 0
    expect(outstandingFiles({ completion: { denominators: { resources: 10 } } })).toBeNull()
    expect(outstandingFiles(null)).toBeNull()
  })

  it('清单里还有文件没在本机 → ready（可开始备份）', () => {
    expect(backupStartGate(idle({ ...allOnDisk, missing_resources: 1 }))).toBe('ready')
  })

  it('备份完成：队列空闲 + 文件已全部在本机 → up_to_date，按钮禁用', () => {
    const s = idle(allOnDisk)
    expect(backupStartGate(s)).toBe('up_to_date')
    expect(backupUpToDate(s)).toBe(true)
  })

  it('备份进行中（队列任一活动计数 > 0）不算完成；扫描中仍保持完成态', () => {
    expect(backupUpToDate({ ...idle(allOnDisk), active_tasks: 1 })).toBe(false)
    expect(backupUpToDate({ ...idle(allOnDisk), queue: { pending: 2 } })).toBe(false)
    expect(backupUpToDate({ ...idle(allOnDisk), queue: { retry_wait: 1 } })).toBe(false)
    // 扫描只读云端，不改变「文件是否在本机」
    expect(backupUpToDate({ ...idle(allOnDisk), scan_in_progress: true })).toBe(true)
    // 队列有活动时（按钮走暂停/恢复分支），门禁不报 up_to_date
    expect(backupStartGate({ ...idle(allOnDisk), active_tasks: 2, scan_in_progress: true })).toBe('scanning')
  })

  it('扫描进行中 → scanning（等扫描完成再备份）', () => {
    expect(backupStartGate({ ...idle({ ...allOnDisk, missing_resources: 4 }), scan_in_progress: true })).toBe('scanning')
  })

  it('没有可备份的清单（从未扫描 / 空图库 / 未解析出必需资源）→ nothing，不构成「备份完成」', () => {
    const never = { completion: { denominators: { assets: 0, resources: 0 }, factors: allOnDisk } }
    expect(backupStartGate(never)).toBe('nothing')
    expect(backupUpToDate(never)).toBe(false)
    const zeroRequired = idle({ ...allOnDisk, missing_assets: 5 }, { completion: { denominators: { assets: 5, resources: 0 }, factors: { ...allOnDisk, missing_assets: 5 } } })
    expect(backupStartGate(zeroRequired)).toBe('nothing')
    expect(backupUpToDate(zeroRequired)).toBe(false)
    expect(backupUpToDate({})).toBe(false)
  })

  it('旧后端缺 factors → 回退旧行为（可点），不误判为备份完成', () => {
    const legacy = { completion: { denominators: { assets: 5, resources: 10 } } }
    expect(backupStartGate(legacy)).toBe('ready')
    expect(backupStartGate({ ...legacy, scan_in_progress: true })).toBe('scanning')
    expect(backupUpToDate(legacy)).toBe(false)
  })

  it('backupQueueBusy：执行中 / 待执行 / 重试等待任一 > 0 即进行中', () => {
    expect(backupQueueBusy(null)).toBe(false)
    expect(backupQueueBusy({ active_tasks: 0, queue: { pending: 0, retry_wait: 0 } })).toBe(false)
    expect(backupQueueBusy({ active_tasks: 1 })).toBe(true)
    expect(backupQueueBusy({ queue: { pending: 1 } })).toBe(true)
    expect(backupQueueBusy({ queue: { retry_wait: 1 } })).toBe(true)
  })
})
