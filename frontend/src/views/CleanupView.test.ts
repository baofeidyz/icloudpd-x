import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createApp, nextTick, type App } from 'vue'
import { accounts, selectedAccountId } from '../accountStore'
import { api, ApiError } from '../api'
import { locale } from '../i18n'
import CleanupView from './CleanupView.vue'

const account = { account_id: 7, display_name: 'a@example.com', auth_state: 'AUTHENTICATED' }
const part = { filename: 'IMG_01.HEIC', size_bytes: 1000, role: 'original_image' }
const item = {
  ...part, scan_id: 11, asset_id: 12, resource_id: 13, scope: 'shared_library',
  backed_up: true, can_delete: true,
  components: [part, { filename: 'IMG_01.MOV', size_bytes: 12000, role: 'live_motion' }],
}
const response = { phrase: '我已完成确认删除', total: 1, items: [item] }
let app: App
const el = document.createElement('div')
const row = () => el.querySelector<HTMLButtonElement>('.files button.btn')!
const dialog = () => el.querySelector('dialog')!
const confirm = () => el.querySelector<HTMLButtonElement>('dialog .danger')
const input = () => el.querySelector<HTMLInputElement>('dialog input')!
async function type(value: string) {
  input().value = value
  input().dispatchEvent(new Event('input'))
  await nextTick()
}
async function flush() {
  await nextTick()
  await Promise.resolve()
  await nextTick()
}
async function mount() {
  document.body.appendChild(el)
  app = createApp(CleanupView)
  app.mount(el)
  await flush()
}
beforeEach(() => {
  // jsdom does not implement the native dialog top layer.
  Object.defineProperties(HTMLDialogElement.prototype, {
    showModal: { configurable: true, value(this: HTMLDialogElement) { this.open = true } },
    close: { configurable: true, value(this: HTMLDialogElement) { this.open = false } },
  })
  locale.value = 'zh-Hans'
  accounts.value = [account]
  selectedAccountId.value = null
  vi.spyOn(api, 'get').mockResolvedValue(structuredClone(response))
  vi.spyOn(api, 'postOnce').mockResolvedValue({ status: 'moved' })
})
afterEach(() => {
  app.unmount()
  el.remove()
  vi.restoreAllMocks()
})

describe('cleanup', () => {
  it('uses lazy stills, switches layout without reloading, and opens the viewer from a cover', async () => {
    await mount()
    const cover = el.querySelector<HTMLButtonElement>('.tiles .cover')!
    const image = cover.querySelector('img')!
    expect(image.getAttribute('loading')).toBe('lazy')
    expect(image.src).toContain('resource_id=13&variant=thumbnail')
    vi.mocked(api.get).mockResolvedValueOnce({ camera: null })
    image.dispatchEvent(new Event('error'))
    expect(image.hidden).toBe(true)
    cover.click()
    await flush()
    expect(el.querySelector<HTMLDialogElement>('.viewer')!.open).toBe(true)
    el.querySelector<HTMLButtonElement>('.viewer button')!.click()
    el.querySelector<HTMLButtonElement>('.layouts button:last-child')!.click()
    await flush()
    expect(el.querySelector('.cover')).toBeNull()
    expect(localStorage.getItem('cleanup-layout')).toBe('list')
    expect(api.get).toHaveBeenCalledTimes(2)
    expect(api.postOnce).not.toHaveBeenCalled()
    localStorage.removeItem('cleanup-layout')
  })

  it('keeps capture details visible after lazy loading without hovering', async () => {
    vi.mocked(api.get).mockResolvedValueOnce({
      ...response, items: [{ ...item, captured_at: '2026-12-13T08:59:03Z' }],
    }).mockResolvedValueOnce({ camera: 'Camera A' })
    await mount()
    const cover = el.querySelector('.cover')!
    expect(api.get).toHaveBeenCalledTimes(1)
    cover.querySelector('img')!.dispatchEvent(new Event('load'))
    await flush()
    expect(el.querySelector('.capture')?.textContent).toContain('2026-12')
    await vi.waitFor(() => expect(el.querySelector('.capture')?.textContent).toContain('Camera A'))
    expect(api.get).toHaveBeenLastCalledWith(expect.stringContaining('/camera?account_id=7&scan_id=11&asset_id=12&resource_id=13'))
    cover.dispatchEvent(new Event('mouseleave'))
    await flush()
    expect(el.querySelector('.capture')?.textContent).toContain('Camera A')
  })

  it('previews even a locked video and releases it on close', async () => {
    const movie = { ...item, filename: 'a.MOV', backed_up: false, can_delete: false }
    vi.mocked(api.get).mockResolvedValue({ ...response, items: [movie] })
    await mount()
    el.querySelector<HTMLButtonElement>('.preview-link')!.click()
    await flush()
    const video = el.querySelector('video')!
    expect(video.controls).toBe(true)
    expect(video.src).toContain('variant=rendition')
    video.dispatchEvent(new Event('error'))
    await flush()
    expect(el.querySelector('video')!.src).toContain('variant=original')
    expect(video.src).toContain('/cleanup/preview?account_id=7&scan_id=11&asset_id=12&resource_id=13')
    el.querySelector<HTMLButtonElement>('.viewer button')!.click()
    await flush()
    expect(el.querySelector('video')).toBeNull()
    expect(api.postOnce).not.toHaveBeenCalled()
  })

  it('closes the preview when the selected account changes', async () => {
    accounts.value.push({ ...account, account_id: 8 })
    selectedAccountId.value = 7
    await mount()
    el.querySelector<HTMLButtonElement>('.preview-link')!.click()
    await flush()
    expect(el.querySelector<HTMLDialogElement>('dialog.viewer')!.open).toBe(true)
    selectedAccountId.value = 8
    await flush()
    const viewer = el.querySelector<HTMLDialogElement>('dialog.viewer')!
    expect(viewer.open).toBe(false)
    expect(viewer.querySelector('video, img')).toBeNull()
  })

  it('requires an explicit account in a multi-account installation and ignores stale responses', async () => {
    accounts.value.push({ ...account, account_id: 8 })
    let resolve!: (value: unknown) => void
    vi.mocked(api.get).mockReturnValueOnce(new Promise(r => { resolve = r }))
    await mount()
    expect(api.get).not.toHaveBeenCalled()
    selectedAccountId.value = 7
    await flush()
    selectedAccountId.value = 8
    await flush()
    resolve({ ...response, items: [] })
    await flush()
    expect(row()).toBeTruthy()
    expect(api.get).toHaveBeenLastCalledWith(expect.stringContaining('account_id=8'))
  })

  it('requests size sorting, thresholds and pagination from the server', async () => {
    vi.mocked(api.get).mockResolvedValue({ ...response, total: 51 })
    await mount()
    expect(api.get).toHaveBeenCalledWith(expect.stringContaining('order=desc'))
    el.querySelector<HTMLButtonElement>('.pager button:last-child')!.click()
    await flush()
    expect(api.get).toHaveBeenLastCalledWith(expect.stringContaining('page=2'))
    el.querySelector<HTMLButtonElement>('.filters button')!.click()
    await flush()
    expect(api.get).toHaveBeenLastCalledWith(expect.stringMatching(/page=1.*order=asc/))
    const select = el.querySelector('select')!
    select.selectedIndex = 5
    select.dispatchEvent(new Event('change'))
    await flush()
    expect(api.get).toHaveBeenLastCalledWith(expect.stringContaining('min_bytes=5368709120'))
  })

  it.each([{ backed_up: false }, { can_delete: false }, { components: [] }])('blocks unsafe rows %o', async overrides => {
    vi.mocked(api.get).mockResolvedValue({ ...response, items: [{ ...item, ...overrides }] })
    await mount()
    expect(el.textContent).toContain('Apple 设备上手动删除')
    expect(row().disabled).toBe(true)
    row().click()
    expect(dialog().open).toBe(false)
    expect(api.postOnce).not.toHaveBeenCalled()
  })

  it('shows all parts and shared scope, prevents paste and requires exact manual entry before one POST', async () => {
    await mount()
    row().click()
    await nextTick()
    expect(dialog().open).toBe(true)
    expect(dialog().textContent).toContain('IMG_01.MOV')
    expect(dialog().textContent).toContain('共享图库的所有成员')
    expect(input().dispatchEvent(new Event('paste', { cancelable: true }))).toBe(false)
    await type(response.phrase + ' ')
    expect(confirm()?.disabled).toBe(true)
    await type(response.phrase)
    expect(confirm()?.disabled).toBe(false)
    const button = confirm()!
    button.click()
    button.click()
    await flush()
    expect(api.postOnce).toHaveBeenCalledTimes(1)
    expect(api.postOnce).toHaveBeenCalledWith('/api/v1/cleanup', {
      account_id: 7, scan_id: 11, asset_id: 12, resource_id: 13, locale: 'zh-Hans', confirmation: response.phrase,
    })
    expect(dialog().open).toBe(false)
    expect(el.textContent).toContain('已移到')
    expect(api.get).toHaveBeenCalledTimes(2)
  })

  it('clears old confirmations on cancellation and locale changes', async () => {
    await mount()
    row().click()
    await nextTick()
    await type(response.phrase)
    dialog().dispatchEvent(new Event('cancel', { cancelable: true }))
    await nextTick()
    row().click()
    await nextTick()
    expect(input().value).toBe('')
    vi.mocked(api.get).mockResolvedValue({ ...response, phrase: 'I confirm deletion' })
    locale.value = 'en'
    await flush()
    expect(dialog().open).toBe(false)
    row().click()
    await nextTick()
    expect(dialog().textContent).toContain('I confirm deletion')
    await type(response.phrase)
    expect(confirm()?.disabled).toBe(true)
    await type('I confirm deletion')
    expect(confirm()?.disabled).toBe(false)
    expect(api.postOnce).not.toHaveBeenCalled()
  })

  it('reports a failed backup recheck inside the modal and disallows resubmission', async () => {
    vi.mocked(api.postOnce).mockRejectedValue(new ApiError(409, 'BACKUP_REQUIRED', ''))
    await mount()
    row().click()
    await nextTick()
    await type(response.phrase)
    confirm()!.click()
    await flush()
    expect(dialog().querySelector('[role=alert]')?.textContent).toContain('Apple 设备上手动删除')
    expect(confirm()).toBeNull()
    expect(api.postOnce).toHaveBeenCalledTimes(1)
  })
})
