#!/usr/bin/env node
// i18n 键一致性门禁（CI + 本地均可跑）：
// 校验 5 个 locale（zh-Hans/zh-Hant/en/ja/ko）在 baseDicts（i18n.ts）与 viewDicts（i18n-views.ts）
// 两个字典中的键集合完全一致，且同一 locale 块内无重复键。
// 背景：曾出现 v.scans.recent 缺 4 语言的既有缺口靠人工比对发现——本脚本把这类问题变成 CI 红灯。
//
// 解析策略：两个字典文件均为扁平的 `'key': 'value',` 行式结构，按 `'locale': {` 行定位块起点，
// 首个独立成行的 `},` 为块终点，逐行收集键名；解析失败（找不到任何 locale 块）即 fail-fast 退出。
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const LOCALES = ['zh-Hans', 'zh-Hant', 'en', 'ja', 'ko']
const root = join(dirname(fileURLToPath(import.meta.url)), '..')
// [文件, 字典名]——字典名仅用于报错定位
const SOURCES = [
  ['frontend/src/i18n.ts', 'baseDicts'],
  ['frontend/src/i18n-views.ts', 'viewDicts'],
]

const errors = []

/**
 * 提取单个文件中各 locale 块的键集合。
 * @returns {Record<string, string[]>} locale -> 键名列表（按出现顺序，含重复项）
 */
function extractKeys(text, file, dictName) {
  const lines = text.split('\n')
  const result = {}
  let current = null // 当前 locale 或 null
  for (const line of lines) {
    if (current === null) {
      // zh-Hans/zh-Hant 键带引号；en/ja/ko 键不带引号（源码两种风格并存）
      const m = line.match(/^\s*(['"]?)(zh-Hans|zh-Hant|en|ja|ko)\1:\s*\{/)
      if (m) {
        current = m[2]
        result[current] = []
      }
      continue
    }
    // 块终点：值都是带引号的字符串，独立成行的 `},` 只能是块结束
    if (/^\s*\},?\s*$/.test(line)) {
      current = null
      continue
    }
    const km = line.match(/^\s*'([^']+)':/)
    if (km) result[current].push(km[1])
  }
  const found = Object.keys(result)
  if (found.length !== LOCALES.length) {
    errors.push(
      `${file} (${dictName}): 只解析到 ${found.length}/${LOCALES.length} 个 locale 块` +
        `（${found.join(', ') || '无'}）——字典结构变化时请同步调整本脚本`,
    )
  }
  return result
}

// 同一 locale 块内的重复键（后者静默覆盖前者，属隐蔽缺陷）
for (const [file, dictName] of SOURCES) {
  const text = readFileSync(join(root, file), 'utf8')
  const keys = extractKeys(text, file, dictName)
  for (const locale of LOCALES) {
    const seen = new Map()
    for (const k of keys[locale] ?? []) seen.set(k, (seen.get(k) ?? 0) + 1)
    for (const [k, n] of seen) {
      if (n > 1) errors.push(`${file} (${dictName}/${locale}): 重复键 '${k}' 出现 ${n} 次`)
    }
  }
}

// 跨 locale 键集合一致性：以 zh-Hans（源语言）为基准
for (const [file, dictName] of SOURCES) {
  const text = readFileSync(join(root, file), 'utf8')
  const keys = extractKeys(text, file, dictName)
  const base = new Set(keys['zh-Hans'] ?? [])
  for (const locale of LOCALES.slice(1)) {
    const mine = new Set(keys[locale] ?? [])
    const missing = [...base].filter((k) => !mine.has(k))
    const extra = [...mine].filter((k) => !base.has(k))
    for (const k of missing) errors.push(`${file} (${dictName}): locale '${locale}' 缺键 '${k}'`)
    for (const k of extra) errors.push(`${file} (${dictName}): locale '${locale}' 多余键 '${k}'（zh-Hans 无此键）`)
  }
}

if (errors.length > 0) {
  console.error(`i18n 键一致性校验失败（${errors.length} 个问题）：`)
  for (const e of errors) console.error(`  - ${e}`)
  process.exit(1)
}
console.log('i18n 键一致性校验通过：5 locale 键集合一致，无重复键。')
