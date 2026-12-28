import { expect, it, vi } from 'vitest'
import { createApp } from 'vue'
import { api } from '../api'
import { setLocale } from '../i18n'
import ScansView from './ScansView.vue'

vi.mock('../components/ScanDetailsPanel.vue', () => ({
  default: { name: 'ScanDetailsPanel', render: () => null },
}))

const at = '2026-12-25T00:00:00Z'

it('says why a library fell back to a full scan, with the raw reason only in the tooltip', async () => {
  setLocale('zh-Hans')
  const get = vi.spyOn(api, 'get').mockImplementation(async (url) => url.includes('/history/') ? [] : ({
    scan_in_progress: false,
    library_checkpoints: [
      {
        account_id: 1, library: 'primary-library', checked_at: at, full_at: at, mode: 'full', changes: 0,
        fallback: { reason: 'record of type CPLQuery is not an asset', kind: 'records', count: 2, at },
      },
      { account_id: 1, library: 'shared-lib:Family', checked_at: at, full_at: at, mode: 'incremental', changes: 3, fallback: null },
      {
        account_id: 2, library: 'primary-library', checked_at: null, full_at: null, mode: null, changes: 0,
        fallback: { reason: 'something new', kind: 'brand-new', count: 1, at },
      },
    ],
  }))
  const el = document.createElement('div')
  const app = createApp(ScansView)
  try {
    app.mount(el)
    await vi.waitFor(() => expect(el.textContent).toContain('变化记录的形态无法可靠解析'))
    const note = el.querySelector<HTMLElement>('[data-testid="fallback-1-primary-library"]')!
    expect(note.textContent).toContain('第 2 次')
    expect(note.textContent).not.toContain('CPLQuery')
    expect(note.title).toBe('record of type CPLQuery is not an asset')
    // A library whose baseline never got established still shows why, and says so.
    const missing = el.querySelector<HTMLElement>('[data-testid="fallback-2-primary-library"]')!
    expect(missing.textContent).toContain('第 1 次')
    expect(el.querySelector('[data-testid="nobaseline-2-primary-library"]')!.textContent).toContain('还没有建立变更基线')
    // A library whose deltas worked shows no warning at all.
    expect(el.querySelector('[data-testid="fallback-1-shared-lib:Family"]')).toBeNull()
    // A reason the interface does not know yet gets the generic wording, not a raw string.
    const unknown = el.querySelector<HTMLElement>('[data-testid="fallback-2-primary-library"]')!
    expect(unknown.textContent).toContain('响应无法读取')
    expect(unknown.textContent).not.toContain('brand-new')
  } finally {
    app.unmount()
    get.mockRestore()
  }
})
