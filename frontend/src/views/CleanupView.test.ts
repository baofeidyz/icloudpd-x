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
const response = { phrase: '我已备份确认删除', total: 1, items: [item] }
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
    expect(el.textContent).toContain('iOS、iPadOS 或 macOS 的「照片」App')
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
    vi.mocked(api.get).mockResolvedValue({ ...response, phrase: 'I have backed up and confirm deletion' })
    locale.value = 'en'
    await flush()
    expect(dialog().open).toBe(false)
    row().click()
    await nextTick()
    expect(dialog().textContent).toContain('I have backed up and confirm deletion')
    await type(response.phrase)
    expect(confirm()?.disabled).toBe(true)
    await type('I have backed up and confirm deletion')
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
    expect(dialog().querySelector('[role=alert]')?.textContent).toContain('iOS、iPadOS 或 macOS 的「照片」App')
    expect(confirm()).toBeNull()
    expect(api.postOnce).toHaveBeenCalledTimes(1)
  })
})

describe('cleanup selection', () => {
  const another = (asset_id: number) => {
    const file = { ...part, filename: 'asset-' + asset_id + '.HEIC' }
    return { ...item, ...file, scope: 'personal', asset_id, resource_id: asset_id + 100, components: [file] }
  }
  const items = [
    item,
    { ...another(20), backed_up: false },
    another(21),
    { ...item, ...item.components[1], resource_id: 14 },
    { ...another(22), can_delete: false },
    another(23),
  ]
  const boxes = () => Array.from(el.querySelectorAll<HTMLInputElement>('.files .pick'))
  const checked = () => boxes().map(box => box.checked)
  const all = () => el.querySelector<HTMLInputElement>('.selection input')!
  const bulk = () => el.querySelector<HTMLButtonElement>('.selection button')!
  async function choose(i: number, shiftKey = false) {
    boxes()[i].dispatchEvent(new MouseEvent('click', { bubbles: true, shiftKey }))
    await nextTick()
  }
  async function reviewAll() {
    all().click()
    await nextTick()
    bulk().click()
    await nextTick()
    await type(response.phrase)
  }

  beforeEach(async () => {
    vi.mocked(api.get).mockResolvedValue({ ...response, items, total: items.length })
    await mount()
  })

  it('previews a locked row and keeps selection, details and deletion independent', async () => {
    el.querySelectorAll<HTMLButtonElement>('.layouts button')[1].click()
    await nextTick()
    const rows = el.querySelectorAll<HTMLElement>('.files li')
    const viewer = el.querySelector<HTMLDialogElement>('.viewer')!
    rows[1].querySelector<HTMLElement>('.size')!.click()
    await flush()
    expect(viewer.open).toBe(true)
    viewer.querySelector('button')!.click()
    await choose(0)
    rows[2].dispatchEvent(new MouseEvent('click', { bubbles: true, shiftKey: true }))
    await nextTick()
    expect(checked()).toEqual([true, false, true, true, false, false])
    rows[0].querySelector('summary')!.click()
    row().click()
    await flush()
    expect(viewer.open).toBe(false)
    expect(dialog().open).toBe(true)
    expect(api.postOnce).not.toHaveBeenCalled()
  })

  it('selects the reverse Shift range, skips read-only rows and groups Live Photo parts across layouts', async () => {
    expect(bulk().disabled).toBe(true)
    expect(boxes().map(r => r.disabled)).toEqual([false, true, false, false, true, false])
    await choose(5)
    expect(all().indeterminate).toBe(true)
    await choose(2, true)
    expect(checked()).toEqual([true, false, true, true, false, true])
    expect(all().checked).toBe(true)
    expect(bulk().textContent).toContain('3 项')
    el.querySelector<HTMLButtonElement>('.layouts button:last-child')!.click()
    await flush()
    expect(checked()).toEqual([true, false, true, true, false, true])
    await choose(5, true)
    expect(checked().some(Boolean)).toBe(false)
    expect(api.postOnce).not.toHaveBeenCalled()
    localStorage.removeItem('cleanup-layout')
  })

  it('supports disjoint multi-select and clears hidden choices and anchor on refresh', async () => {
    await choose(0)
    await choose(5)
    expect(checked()).toEqual([true, false, false, true, false, true])
    el.querySelector<HTMLButtonElement>('.filters button:nth-of-type(2)')!.click()
    await flush()
    expect(bulk().disabled).toBe(true)
    await choose(0, true)
    expect(checked()).toEqual([true, false, false, true, false, false])
  })

  it('reviews all parts once before posting only verified unique assets, even after double-click', async () => {
    await reviewAll()
    expect(dialog().querySelectorAll('li')).toHaveLength(4)
    expect(dialog().querySelector('[role=status]')).toBeNull()
    expect(dialog().textContent).toContain('共享图库的所有成员')
    expect(dialog().textContent).not.toContain('asset-20.HEIC')
    expect(api.postOnce).not.toHaveBeenCalled()
    const button = confirm()!
    button.click()
    button.click()
    await flush()
    expect(vi.mocked(api.postOnce).mock.calls.map(([, body]) => body)).toEqual(
      [item, items[2], items[5]].map(({ scan_id, asset_id, resource_id }) =>
        ({ scan_id, asset_id, resource_id, account_id: 7, confirmation: response.phrase, locale: 'zh-Hans' })),
    )
    expect(dialog().open).toBe(false)
    await vi.waitFor(() => expect(bulk()?.disabled).toBe(true))
  })

  it.each(['STALE_SNAPSHOT', 'BACKUP_REQUIRED', 'CLEANUP_UNCERTAIN', 'STOPPING'])(
    'stops on %s and reports partial progress without replaying', async code => {
      vi.mocked(api.postOnce).mockResolvedValueOnce({ status: 'moved' })
        .mockRejectedValueOnce(new ApiError(409, code, ''))
      await reviewAll()
      confirm()!.click()
      await flush()
      expect(api.postOnce).toHaveBeenCalledTimes(2)
      expect(dialog().querySelector('[role=status]')?.textContent).toContain('已移除 1 / 3 项')
      expect(dialog().querySelector('[role=status]')?.textContent).toContain('asset-21.HEIC')
      expect(dialog().querySelector('[role=alert]')?.textContent).toContain('后续 1 项未提交')
      expect(confirm()).toBeNull()
    },
  )

  it('reports a stopping service as not submitted', async () => {
    vi.mocked(api.postOnce).mockRejectedValueOnce(new ApiError(503, 'STOPPING', ''))
    await reviewAll()
    confirm()!.click()
    await flush()
    expect(api.postOnce).toHaveBeenCalledTimes(1)
    const alert = dialog().querySelector('[role=alert]')!
    expect(alert.textContent).toContain('服务正在停止')
    expect(alert.textContent).not.toContain('无法确定操作结果')
    expect(confirm()).toBeNull()
  })

  it.each(['account', 'stop'])('sends no further requests after %s change', async mode => {
    let finish!: (value: unknown) => void
    vi.mocked(api.postOnce).mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    await reviewAll()
    confirm()!.click()
    await nextTick()
    if (mode === 'account') accounts.value = [{ ...account, account_id: 8 }]
    else dialog().querySelector<HTMLButtonElement>('.actions button')!.click()
    await flush()
    finish({ status: 'moved' })
    await flush()
    expect(api.postOnce).toHaveBeenCalledTimes(1)
    expect(dialog().open).toBe(false)
    expect(bulk().disabled).toBe(true)
  })
})
