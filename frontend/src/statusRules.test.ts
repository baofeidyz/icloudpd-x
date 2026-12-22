import { describe, expect, it } from 'vitest'
import {
  aggregateDiskUsage,
  canRetryFailed,
  hasVerifiableFiles,
  nothingTracked,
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
