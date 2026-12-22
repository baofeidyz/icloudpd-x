import { describe, expect, it } from 'vitest'
import { fmtBytePair, fmtBytes } from './bytes'

const GIB = 1 << 30
const TIB = 2 ** 40

describe('fmtBytes', () => {
  it('按大小自适应单位', () => {
    expect(fmtBytes(0)).toBe('0 B')
    expect(fmtBytes(512)).toBe('512 B')
    expect(fmtBytes(1500)).toBe('1.5 KiB')
    expect(fmtBytes(200 * (1 << 20))).toBe('200.0 MiB')
    expect(fmtBytes(1.5 * GIB)).toBe('1.5 GiB')
  })
  it('超过 1 TiB 切到 TiB（含恰好 1 TiB，不再显示 1024.0 GiB）', () => {
    expect(fmtBytes(TIB)).toBe('1.0 TiB')
    expect(fmtBytes(1.6 * TIB)).toBe('1.6 TiB')
    expect(fmtBytes(TIB - 1)).toBe('1024.0 GiB')
  })
})

describe('fmtBytePair', () => {
  it('总量过 1 TiB：已下载与总量统一用 TiB', () => {
    // 851.4 GiB / 1601.1 GiB → 不再是「851.4 GiB / 1.6 TiB」
    expect(fmtBytePair(851.4 * GIB, 1601.1 * GIB)).toEqual(['0.8 TiB', '1.6 TiB'])
  })
  it('总量不足 1 TiB：两端同为 GiB', () => {
    expect(fmtBytePair(120 * (1 << 20), 900 * GIB)).toEqual(['0.1 GiB', '900.0 GiB'])
    expect(fmtBytePair(3.5 * GIB, 3.5 * GIB)).toEqual(['3.5 GiB', '3.5 GiB'])
  })
  it('小的一端不足单位 1/10 时保留两位小数，不显示成 0.0', () => {
    expect(fmtBytePair(26.4 * GIB, 1.6 * TIB)).toEqual(['0.03 TiB', '1.6 TiB'])
    expect(fmtBytePair(1.5 * GIB, 2 * TIB)).toEqual(['<0.01 TiB', '2.0 TiB'])
    expect(fmtBytePair(0, 900 * GIB)).toEqual(['0.0 GiB', '900.0 GiB'])
  })
  it('小量级：同用 MiB / KiB / B', () => {
    expect(fmtBytePair(5 * (1 << 20), 80 * (1 << 20))).toEqual(['5.0 MiB', '80.0 MiB'])
    expect(fmtBytePair(300, 900)).toEqual(['300 B', '900 B'])
  })
})
