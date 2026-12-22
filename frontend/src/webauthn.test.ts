import { afterEach, describe, expect, it, vi } from 'vitest'
import { authenticatePasskey, registerPasskey } from './webauthn'

// 契约测试：后端 fido2 按 WebAuthn JSON 表示法解析，凭据字段必须嵌套在 response 下。
// 此前前端平铺发送（clientDataJSON 等直接在顶层），后端解析时 response 为空：
//   RegistrationResponse.__init__() missing 1 required keyword-only argument: 'response'
// 平铺形状（旧实现的输出）：任何字段都不该再出现在顶层
const FLAT_KEYS = ['clientDataJSON', 'attestationObject', 'authenticatorData', 'signature', 'transports']

function buf(text: string): ArrayBuffer {
  return Uint8Array.from(text, (ch) => ch.charCodeAt(0)).buffer
}

function installCredentials(create: unknown, get: unknown) {
  Object.defineProperty(window, 'isSecureContext', { value: true, configurable: true })
  Object.defineProperty(navigator, 'credentials', { value: { create, get }, configurable: true })
}

afterEach(() => {
  vi.restoreAllMocks()
})

describe('registerPasskey', () => {
  it('nests credential fields under response (WebAuthn JSON representation)', async () => {
    const cred = {
      id: 'cred-id',
      rawId: buf('raw-credential-id'),
      type: 'public-key',
      authenticatorAttachment: 'platform',
      getClientExtensionResults: () => ({ credProps: { rk: true } }),
      response: {
        clientDataJSON: buf('{"type":"webauthn.create"}'),
        attestationObject: buf('attestation'),
        getTransports: () => ['internal'],
      },
    }
    const create = vi.fn(async () => cred)
    installCredentials(create, vi.fn())

    const out = (await registerPasskey({ challenge: 'AAAA', user: { id: 'AAAA' } })) as Record<string, any>

    expect(out).toEqual({
      id: 'cred-id',
      rawId: 'cmF3LWNyZWRlbnRpYWwtaWQ',
      type: 'public-key',
      response: {
        clientDataJSON: 'eyJ0eXBlIjoid2ViYXV0aG4uY3JlYXRlIn0',
        attestationObject: 'YXR0ZXN0YXRpb24',
        transports: ['internal'],
      },
      clientExtensionResults: { credProps: { rk: true } },
      authenticatorAttachment: 'platform',
    })
    for (const key of FLAT_KEYS) expect(key in out).toBe(false)
  })
})

describe('authenticatePasskey', () => {
  it('nests credential fields under response (WebAuthn JSON representation)', async () => {
    const cred = {
      id: 'cred-id',
      rawId: buf('raw-credential-id'),
      type: 'public-key',
      authenticatorAttachment: null,
      getClientExtensionResults: () => ({}),
      response: {
        clientDataJSON: buf('{"type":"webauthn.get"}'),
        authenticatorData: buf('auth-data'),
        signature: buf('sig'),
        userHandle: buf('user'),
      },
    }
    const get = vi.fn(async () => cred)
    installCredentials(vi.fn(), get)

    const out = (await authenticatePasskey({ challenge: 'AAAA' })) as Record<string, any>

    expect(out.response).toEqual({
      clientDataJSON: 'eyJ0eXBlIjoid2ViYXV0aG4uZ2V0In0',
      authenticatorData: 'YXV0aC1kYXRh',
      signature: 'c2ln',
      userHandle: 'dXNlcg',
    })
    expect(out.id).toBe('cred-id')
    expect(out.rawId).toBe('cmF3LWNyZWRlbnRpYWwtaWQ')
    expect(out.type).toBe('public-key')
    for (const key of FLAT_KEYS) expect(key in out).toBe(false)
  })
})
