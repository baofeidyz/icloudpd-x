// WebAuthn 浏览器端仪式封装（2026-12 管理员通行密钥）。
// 后端按 WebAuthn JSON 表示法下发 options（bytes → base64url），
// 此处转 ArrayBuffer 调 navigator.credentials，再把响应字段转回 base64url。
// 注意：仅在安全上下文（HTTPS 或 localhost）可用，调用方需先判 isSecureContext。
// 响应结构：凭据字段必须嵌套在 response 下（WebAuthn JSON 表示法 / PublicKeyCredential.toJSON()），
// 与平铺的字典表示（{clientDataJSON, attestationObject} 直接在顶层）不同——后端 fido2 按前者解析。

function b64uToBytes(s: string): Uint8Array {
  const pad = '='.repeat((4 - (s.length % 4)) % 4)
  const raw = atob(s.replace(/-/g, '+').replace(/_/g, '/') + pad)
  return Uint8Array.from(raw, (c) => c.charCodeAt(0))
}

function bytesToB64u(buf: ArrayBuffer): string {
  return btoa(String.fromCharCode(...new Uint8Array(buf)))
    .replace(/\+/g, '-')
    .replace(/\//g, '_')
    .replace(/=+$/, '')
}

export function webauthnAvailable(): boolean {
  return typeof window !== 'undefined' && window.isSecureContext === true && !!navigator.credentials
}

/** 注册通行密钥：options 为后端 creation options，返回浏览器 attestation 响应（JSON）。 */
export async function registerPasskey(options: any): Promise<Record<string, unknown>> {
  const cred = (await navigator.credentials.create({
    publicKey: {
      challenge: b64uToBytes(options.challenge),
      rp: options.rp,
      user: { ...options.user, id: b64uToBytes(options.user.id) },
      pubKeyCredParams: options.pubKeyCredParams,
      timeout: options.timeout,
      excludeCredentials: (options.excludeCredentials ?? []).map((c: any) => ({
        ...c,
        id: b64uToBytes(c.id),
      })),
      authenticatorSelection: options.authenticatorSelection,
      attestation: options.attestation,
    },
  })) as PublicKeyCredential | null
  if (!cred) throw new Error('credential creation aborted')
  const r = cred.response as AuthenticatorAttestationResponse
  return {
    id: cred.id,
    rawId: bytesToB64u(cred.rawId),
    type: cred.type,
    response: {
      clientDataJSON: bytesToB64u(r.clientDataJSON),
      attestationObject: bytesToB64u(r.attestationObject),
      transports: r.getTransports?.() ?? [],
    },
    clientExtensionResults: cred.getClientExtensionResults(),
    authenticatorAttachment: cred.authenticatorAttachment,
  }
}

/** 通行密钥登录：options 为后端 request options，返回浏览器 assertion 响应（JSON）。 */
export async function authenticatePasskey(options: any): Promise<Record<string, unknown>> {
  const cred = (await navigator.credentials.get({
    publicKey: {
      challenge: b64uToBytes(options.challenge),
      rpId: options.rpId,
      timeout: options.timeout,
      allowCredentials: (options.allowCredentials ?? []).map((c: any) => ({
        ...c,
        id: b64uToBytes(c.id),
      })),
      userVerification: options.userVerification,
    },
  })) as PublicKeyCredential | null
  if (!cred) throw new Error('authentication aborted')
  const r = cred.response as AuthenticatorAssertionResponse
  return {
    id: cred.id,
    rawId: bytesToB64u(cred.rawId),
    type: cred.type,
    response: {
      clientDataJSON: bytesToB64u(r.clientDataJSON),
      authenticatorData: bytesToB64u(r.authenticatorData),
      signature: bytesToB64u(r.signature),
      userHandle: r.userHandle ? bytesToB64u(r.userHandle) : null,
    },
    clientExtensionResults: cred.getClientExtensionResults(),
    authenticatorAttachment: cred.authenticatorAttachment,
  }
}
