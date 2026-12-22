import { describe, expect, it } from 'vitest'
import { canRetryFailed, hasVerifiableFiles, nothingTracked } from './statusRules'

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
