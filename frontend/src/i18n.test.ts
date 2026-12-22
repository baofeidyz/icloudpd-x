import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { htmlLangFor, pageTitle, setLocale } from './i18n'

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
