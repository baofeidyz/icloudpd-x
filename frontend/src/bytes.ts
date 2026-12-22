// 字节数的展示格式化（仪表盘体积卡片 / 下载进度行）。
// 二进制单位（KiB/MiB/GiB/TiB，1 级 = 1024），与下载面板既有写法一致。
// 注意用 2 ** n 而非位移：JS 位运算是 32 位的，1 << 40 会溢出成 256。

const UNITS: ReadonlyArray<readonly [unit: string, size: number]> = [
  ['TiB', 2 ** 40],
  ['GiB', 2 ** 30],
  ['MiB', 2 ** 20],
  ['KiB', 2 ** 10],
]

/** 按大小选单位：返回 [换算后的数值, 单位]（不足 1 KiB 为 [原值, 'B']）。 */
function split(n: number): [number, string] {
  n = Math.max(0, n)
  for (const [unit, size] of UNITS) {
    if (n >= size) return [n / size, unit]
  }
  return [n, 'B']
}

function render(value: number, unit: string): string {
  return unit === 'B' ? `${value} B` : `${value.toFixed(1)} ${unit}`
}

/** 单个字节数 → 自适应单位，如 1.9 MiB / 851.4 GiB / 1.2 TiB。 */
export function fmtBytes(n: number): string {
  const [value, unit] = split(n)
  return render(value, unit)
}

/**
 * 「已下载 / 总量」成对展示：两端统一用同一个单位，单位按较大的那个选。
 * 否则总量过 TiB 后会出现「851.4 GiB / 1.6 TiB」这种前后不一致的写法。
 * 小的一端不足单位的 1/10 时保留两位小数（26.4 GiB / 1.6 TiB → 0.03 TiB / 1.6 TiB），
 * 否则会显示成「0.0 TiB」，进度信息全丢。
 */
export function fmtBytePair(done: number, total: number): [string, string] {
  const [, unit] = split(Math.max(done, total))
  const size = UNITS.find((u) => u[0] === unit)?.[1]
  if (!size) return [render(done, 'B'), render(total, 'B')]
  return [renderPairValue(done / size, unit), renderPairValue(total / size, unit)]

function renderPairValue(value: number, unit: string): string {
  if (value !== 0 && value < 0.005) return `<0.01 ${unit}`
  if (value !== 0 && value < 0.1) return `${value.toFixed(2)} ${unit}`
  return render(value, unit)
}
}
