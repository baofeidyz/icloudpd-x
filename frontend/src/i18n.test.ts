import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { htmlLangFor, pageTitle, setLocale, t, type Locale } from './i18n'

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(() => Promise.resolve({ ok: true, json: async () => ({}) })))
})
afterEach(() => vi.unstubAllGlobals())

describe('html lang', () => {
  it('每个 locale 映射到正确的 BCP 47 标签', () => {
    expect(htmlLangFor('zh-Hans')).toBe('zh-Hans')
    expect(htmlLangFor('zh-Hant')).toBe('zh-Hant')
    expect(htmlLangFor('en')).toBe('en')
    expect(htmlLangFor('ja')).toBe('ja')
    expect(htmlLangFor('ko')).toBe('ko')
  })
  it('setLocale 同步 document.documentElement.lang', () => {
    setLocale('ja')
    expect(document.documentElement.lang).toBe('ja')
    setLocale('zh-Hant')
    expect(document.documentElement.lang).toBe('zh-Hant')
    setLocale('zh-Hans')
  })
})

describe('pageTitle', () => {
  it('格式为「<页面名> · iCloudPD X」', () => {
    expect(pageTitle('仪表盘')).toBe('仪表盘 · iCloudPD X')
  })
})

describe('批次节流文案', () => {
  it('五语种齐备：批次进行中 → 批次结束后将短暂休息；休息中 → 短暂休息 N 秒', () => {
    const expected: Record<Locale, [string, string]> = {
      'zh-Hans': ['本批 260/266 条 · 批次结束后将短暂休息', '短暂休息 56 秒'],
      'zh-Hant': ['本批 260/266 條 · 批次結束後將短暫休息', '短暫休息 56 秒'],
      en: ['Batch 260/266 · a short pause follows once this batch finishes', 'Short pause · 56s'],
      ja: ['このバッチ 260/266 件 · バッチ終了後、短く休止します', '短い休止 · 56 秒'],
      ko: ['이번 배치 260/266개 · 배치가 끝나면 잠시 휴식합니다', '잠시 휴식 · 56초'],
    }
    for (const [locale, [progress, pause]] of Object.entries(expected) as [Locale, [string, string]][]) {
      setLocale(locale)
      expect(t('dash.batchProgress', { p: 260, l: 266 })).toBe(progress)
      expect(t('dash.batchPause', { p: 260, l: 266, s: 56 })).toBe(pause)
    }
  })
})
