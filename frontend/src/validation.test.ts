import { describe, expect, it } from 'vitest'
import {
  parseChatId,
  passwordChangeValid,
  sanitizeChatIdInput,
  validateDirTemplate,
  validatePasswordChange,
} from './validation'

describe('validateDirTemplate（对齐后端 normalize_dir_template）', () => {
  it('合法模板', () => {
    expect(validateDirTemplate('{year}/{month}')).toBeNull()
    expect(validateDirTemplate('/{year}/')).toBeNull()
    expect(validateDirTemplate('{year}/{year}-{month}/{day}')).toBeNull()
    expect(validateDirTemplate('Photos {year}')).toBeNull()
  })

  it('空值 / 超过 4 层', () => {
    expect(validateDirTemplate('')).toBe('empty')
    expect(validateDirTemplate('   ')).toBe('empty')
    expect(validateDirTemplate('///')).toBe('empty')
    expect(validateDirTemplate('{y}/{m}/{d}/{y}/{m}'.replace(/\{[ymd]\}/g, '{year}'))).toBe('depth')
  })

  it('某层没有时间变量', () => {
    expect(validateDirTemplate('foo/bar')).toBe('noToken')
    expect(validateDirTemplate('{year}/bar')).toBe('noToken')
  })

  it('未知 token 整条拒绝', () => {
    expect(validateDirTemplate('{year}/{bogus}')).toBe('unknownToken')
    expect(validateDirTemplate('{}')).toBe('unknownToken')
  })
})

describe('parseChatId', () => {
  it('只接受数字（允许前导 -）', () => {
    expect(parseChatId('12345')).toBe(12345)
    expect(parseChatId(' -1001234567890 ')).toBe(-1001234567890)
    expect(parseChatId('abc')).toBeNull()
    expect(parseChatId('12e5')).toBeNull()
    expect(parseChatId('')).toBeNull()
    expect(parseChatId('-')).toBeNull()
    expect(parseChatId('99999999999999999')).toBeNull()
  })

  it('sanitizeChatIdInput 过滤非数字字符', () => {
    expect(sanitizeChatIdInput('12e5')).toBe('125')
    expect(sanitizeChatIdInput('a-1b2')).toBe('-12')
    expect(sanitizeChatIdInput('1-2')).toBe('12')
  })
})

describe('validatePasswordChange（后端规则：新密码非空）', () => {
  it('空新密码 / 两次不一致', () => {
    expect(validatePasswordChange('', '')).toEqual({ newIssue: 'empty', confirmIssue: 'empty' })
    expect(validatePasswordChange('a', 'b')).toEqual({ newIssue: null, confirmIssue: 'mismatch' })
    expect(validatePasswordChange('short', 'short')).toEqual({ newIssue: null, confirmIssue: null })
  })
  it('passwordChangeValid', () => {
    expect(passwordChangeValid('x', 'x')).toBe(true)
    expect(passwordChangeValid('x', 'y')).toBe(false)
    expect(passwordChangeValid('', '')).toBe(false)
  })
})
