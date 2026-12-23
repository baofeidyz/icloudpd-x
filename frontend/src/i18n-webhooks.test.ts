// Webhook 页面文案完整性：t() 对缺失键会静默回退成键名本身（用户会看到 'v.wh.xxx'），
// 类型检查抓不到，所以在这里锁定五语种键集合一致、且页面用到的键都存在。
import { describe, expect, it } from 'vitest'
import { baseDicts, setLocale, t, type Locale } from './i18n'
import { viewDicts } from './i18n-views'
import { deliveryErrorKey } from './webhookForm'

const LOCALES: Locale[] = ['zh-Hans', 'zh-Hant', 'en', 'ja', 'ko']
const dict = (l: Locale) => ({ ...baseDicts[l], ...viewDicts[l] })
const whKeys = (l: Locale) => Object.keys(dict(l)).filter((k) => k.startsWith('v.wh.'))

describe('webhook 文案五语种齐备', () => {
  it('每个语种的 v.wh.* 键集合与 zh-Hans 完全一致', () => {
    const base = new Set(whKeys('zh-Hans'))
    expect(base.size).toBeGreaterThan(80)
    for (const l of LOCALES) {
      expect(new Set(whKeys(l)), l).toEqual(base)
    }
  })

  it('导航项存在（Dock 与页面标题共用）', () => {
    for (const l of LOCALES) {
      setLocale(l)
      expect(t('nav.webhooks')).not.toBe('nav.webhooks')
      expect(t('nav.webhooks').trim().length).toBeGreaterThan(0)
    }
  })

  it('投递失败的每个原因码都有本地化文案（动态拼键，静态分析抓不到）', () => {
    // 与后端 DeliveryError.kind 全集保持一致（delivery.py）；error/unknown 走回退
    const kinds = ['timeout', 'connection', 'ssl', 'redirect_blocked', 'http_status', 'render', 'error', 'unknown']
    for (const l of LOCALES) {
      setLocale(l)
      for (const kind of kinds) {
        const key = deliveryErrorKey(kind)
        expect(t(key), `${l} ${key}`).not.toBe(key)
      }
      expect(deliveryErrorKey('something-new')).toBe('v.wh.err.unknown') // 未知码回退
    }
  })

  it('占位符在五语种中一致（名称/数量/秒数）', () => {
    const expectParams: Record<string, string[]> = {
      'v.wh.count': ['{total}', '{enabled}'],
      'v.wh.deleteDesc': ['{name}'],
      'v.wh.f.timeoutValue': ['{s}'],
    }
    for (const [key, params] of Object.entries(expectParams)) {
      for (const l of LOCALES) {
        setLocale(l)
        const text = t(key)
        for (const p of params) expect(text, `${l} ${key}`).toContain(p)
      }
    }
  })

  it('文案里作为字面量展示的模板变量不被 t() 当成占位符破坏', () => {
    // urlHint / bodyHint 里写的是 {{verified}} 这类示例；t() 的占位符替换只处理单花括号
    setLocale('zh-Hans')
    expect(t('v.wh.f.urlHint')).toContain('{{verified}}')
    setLocale('en')
    expect(t('v.wh.f.bodyHint')).toContain('{{variable}}')
  })
})
