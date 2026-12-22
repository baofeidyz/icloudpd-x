import { describe, expect, it } from 'vitest'
import { LOCALES } from './i18n'
import { viewDicts, type Locale } from './i18n-views'
import { POLL_ERROR_KINDS, isConnectivityKind, pollErrorKey } from './telegramPoll'

const TG_KEYS = [
  ...POLL_ERROR_KINDS.map((k) => `v.tg.pollError.${k}`),
  'v.tg.pollErrorRetrying',
  'v.tg.pollErrorNoProxy',
  'v.tg.pollErrorViaProxy',
  'v.tg.pendingBlocked',
  'v.tg.testFailed',
]

describe('telegramPoll 原因码映射', () => {
  it('已知原因码映射到对应 i18n key，其余落到 unknown', () => {
    for (const k of POLL_ERROR_KINDS) expect(pollErrorKey(k)).toBe(`v.tg.pollError.${k}`)
    expect(pollErrorKey('ConnectTimeout')).toBe('v.tg.pollError.unknown') // 旧后端的原始类名
    expect(pollErrorKey(undefined)).toBe('v.tg.pollError.unknown')
    expect(pollErrorKey('')).toBe('v.tg.pollError.unknown')
  })

  it('连接层原因视为连通性问题，Telegram 已应答的异常不算', () => {
    for (const k of ['proxy', 'connect_timeout', 'connection', 'tls', 'timeout', 'unknown']) {
      expect(isConnectivityKind(k)).toBe(true)
    }
    for (const k of ['api', 'http', 'bad_response']) expect(isConnectivityKind(k)).toBe(false)
    expect(isConnectivityKind(undefined)).toBe(false)
  })
})

describe('Telegram 轮询错误文案覆盖全部语种', () => {
  it('每个原因码 / 代理提示 / 测试失败文案在 5 个语种中都存在', () => {
    const locales: Locale[] = ['zh-Hans', 'zh-Hant', 'en', 'ja', 'ko']
    expect([...LOCALES.map((l) => l.value)].sort()).toEqual([...locales].sort()) // 与 i18n.ts 语种表一致
    for (const l of locales) {
      for (const k of TG_KEYS) expect(viewDicts[l][k], `${l}:${k}`).toBeTruthy()
    }
  })
})
