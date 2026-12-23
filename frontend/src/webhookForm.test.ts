import { describe, expect, it } from 'vitest'
import type { WebhookEndpoint } from './api'
import {
  MASK,
  deliveryErrorKey,
  duplicatedHeaderNames,
  emptyForm,
  formFromEndpoint,
  headerIsSecret,
  parseHeaderText,
  payloadFromForm,
  switchTemplate,
  validateForm,
  WEBHOOK_TEMPLATES,
} from './webhookForm'

const generic: WebhookEndpoint = {
  id: 'a1',
  kind: 'generic',
  name: 'nas-hook',
  stages: ['backup_completed'],
  enabled: true,
  url: 'https://nas.example/hook?token=****&v=1',
  method: 'POST',
  headers: { authorization: `${MASK}alue`, 'content-type': 'application/json' },
  body: '{"ok": {{verified}}}',
  timeout_seconds: 20,
}

const mt: WebhookEndpoint = {
  id: 'm1',
  kind: 'mtphotos',
  name: '家庭照片',
  stages: ['backup_completed'],
  enabled: true,
  url: 'http://mt:8023/gallery/scan/7',
  method: 'GET',
  headers: { 'x-api-key': `${MASK}9999` },
  body: '',
  timeout_seconds: 10,
  mtphotos: { base_url: 'http://mt:8023', gallery_id: '7', scan_type: null },
}

describe('formFromEndpoint', () => {
  it('掩码的密钥头标记为 masked，普通头原样', () => {
    const f = formFromEndpoint(generic)
    expect(f.headers).toEqual([
      { name: 'authorization', value: `${MASK}alue`, masked: true },
      { name: 'content-type', value: 'application/json', masked: false },
    ])
    expect(f.timeoutSeconds).toBe(20)
  })
  it('mtphotos 预设：x-api-key 从请求头移入专用字段，预设参数回填', () => {
    const f = formFromEndpoint(mt)
    expect(f.headers).toEqual([])
    expect(f.mtApiKey).toBe(`${MASK}9999`)
    expect(f.mtBaseUrl).toBe('http://mt:8023')
    expect(f.mtGalleryId).toBe('7')
    expect(f.mtScanType).toBe('')
  })
})

describe('payloadFromForm', () => {
  it('generic：头名小写归一、无名空行忽略、GET 不带 body、id 仅在编辑时出现', () => {
    const f = emptyForm()
    f.kind = 'generic'
    f.name = ' x '
    f.url = 'http://h/'
    f.method = 'GET'
    f.body = 'should be dropped'
    f.headers = [
      { name: 'X-Auth', value: 'v', masked: false },
      { name: '  ', value: 'orphan', masked: false },
    ]
    const p = payloadFromForm(f)
    expect(p).toEqual({
      id: undefined, kind: 'generic', name: 'x', stages: ['backup_completed'], enabled: true,
      timeout_seconds: 10, method: 'GET', url: 'http://h/', headers: { 'x-auth': 'v' }, body: '',
    })
    f.id = 'a1'
    expect(payloadFromForm(f).id).toBe('a1')
  })
  it('mtphotos：只提交预设参数，空扫描类型归一为 null', () => {
    const f = emptyForm('mtphotos')
    f.name = 'mt'
    f.mtBaseUrl = 'http://mt/'
    f.mtApiKey = 'k'
    f.mtGalleryId = '7'
    expect(payloadFromForm(f)).toEqual({
      id: undefined, kind: 'mtphotos', name: 'mt', stages: ['backup_completed'], enabled: true,
      timeout_seconds: 10, mtphotos: { base_url: 'http://mt/', api_key: 'k', gallery_id: '7', scan_type: null },
    })
  })
})

describe('validateForm', () => {
  it('合法的 generic / mtphotos 表单无问题', () => {
    const g = emptyForm()
    Object.assign(g, { name: 'n', url: 'https://h/x', method: 'POST' })
    expect(validateForm(g)).toEqual([])
    const m = emptyForm('mtphotos')
    Object.assign(m, { name: 'n', mtBaseUrl: 'http://mt', mtApiKey: 'k', mtGalleryId: '7' })
    expect(validateForm(m)).toEqual([])
  })
  it('generic：缺名称 / 非 http(s) URL / GET 带 body / 重复头名', () => {
    const f = emptyForm()
    f.url = 'ftp://h/'
    f.method = 'GET'
    f.body = '{}'
    f.headers = [
      { name: 'A', value: '1', masked: false },
      { name: 'a', value: '2', masked: false },
    ]
    expect(validateForm(f).map((i) => i.field)).toEqual(['name', 'url', 'body', 'headers'])
  })
  it('mtphotos：缺地址 / 缺 Key / 图库 ID 非法 / 扫描类型非法', () => {
    const f = emptyForm('mtphotos')
    f.name = 'n'
    f.mtGalleryId = '7/8'
    f.mtScanType = 'a;b'
    expect(validateForm(f).map((i) => i.field)).toEqual(['mtBaseUrl', 'mtApiKey', 'mtGalleryId', 'mtScanType'])
    f.mtBaseUrl = 'http://mt'
    f.mtApiKey = 'k'
    f.mtGalleryId = 'abc-1'
    f.mtScanType = 'incremental'
    expect(validateForm(f)).toEqual([])
  })
})

describe('helpers', () => {
  it('headerIsSecret 与后端判定词一致', () => {
    expect(headerIsSecret('Authorization')).toBe(true)
    expect(headerIsSecret('x-api-key')).toBe(true)
    expect(headerIsSecret('X-Auth-Token')).toBe(true)
    expect(headerIsSecret('Content-Type')).toBe(false)
  })
  it('duplicatedHeaderNames 大小写不敏感，空名不算', () => {
    expect(duplicatedHeaderNames([{ name: 'a', value: '', masked: false }, { name: 'B', value: '', masked: false }])).toBeNull()
    expect(duplicatedHeaderNames([{ name: 'a', value: '', masked: false }, { name: 'A', value: '', masked: false }])).toBe('a')
  })
  it('parseHeaderText：按首个冒号切分，空行忽略，值内可含冒号', () => {
    expect(parseHeaderText('A: 1\n\nB\nX-Url: http://h/a:b\n')).toEqual([
      { name: 'A', value: '1' },
      { name: 'B', value: '' },
      { name: 'X-Url', value: 'http://h/a:b' },
    ])
  })
  it('deliveryErrorKey：已知原因码映射，未知回退', () => {
    expect(deliveryErrorKey('timeout')).toBe('v.wh.err.timeout')
    expect(deliveryErrorKey('nope')).toBe('v.wh.err.unknown')
    expect(deliveryErrorKey('error')).toBe('v.wh.err.unknown') // 后端兜底码：无专属文案，回退通用
    expect(deliveryErrorKey(null)).toBe('v.wh.err.unknown')
  })
})

describe('模板', () => {
  it('新建入口的模板集合：自定义在前，MT Photos 在后', () => {
    expect([...WEBHOOK_TEMPLATES]).toEqual(['generic', 'mtphotos'])
  })
  it('切换模板：通用字段保留，目标模板的字段从空开始', () => {
    const f = emptyForm('generic')
    Object.assign(f, {
      name: '我的通知', enabled: false, timeoutSeconds: 30,
      url: 'http://h/', headers: [{ name: 'a', value: 'b', masked: false }], body: '{"x":1}',
    })
    const mt = switchTemplate(f, 'mtphotos')
    expect(mt).toMatchObject({ kind: 'mtphotos', name: '我的通知', enabled: false, timeoutSeconds: 30, stages: ['backup_completed'] })
    expect(mt.headers).toEqual([]) // 不把通用模板的请求头带到 MT Photos（Key 存放位置不同）
    expect(mt.mtApiKey).toBe('') // 尤其不能把旧请求头里的值当成 Key
    const back = switchTemplate(mt, 'generic')
    expect(back).toMatchObject({ kind: 'generic', name: '我的通知', enabled: false, timeoutSeconds: 30 })
    expect(back.url).toBe('') // 切回来也不保留已丢弃的地址
  })
  it('切到当前模板是空操作（返回同一对象，不丢已填内容）', () => {
    const f = emptyForm('mtphotos')
    f.mtApiKey = 'k'
    expect(switchTemplate(f, 'mtphotos')).toBe(f)
  })
})
