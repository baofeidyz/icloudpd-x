import { expect, it, vi } from 'vitest'
import { createApp } from 'vue'
import { selectedAccountId } from '../accountStore'
import { api } from '../api'
import VerifyView from './VerifyView.vue'
import { setLocale } from '../i18n'

it('loads the saved report and filters findings and keeps both exports in sync across account switches', async () => {
  const report = {
    run_id: 9, source: 'manual', mode: 'full', state: 'COMPLETE',
    started_at: new Date().toISOString(), total: 1, checked: 1, hashed: 0,
    hashed_bytes: 0, issues: 1, repair_tasks: 0, promoted: 0, skipped: 0,
    levels: { UNVERIFIED: 0, SIZE_MATCH: 0, TRANSFER_VERIFIED: 474, REMOTE_HASH_VERIFIED: 0, CORRUPT: 0 },
  }
  setLocale('zh-Hans')
  const get = vi.spyOn(api, 'get').mockImplementation(async path => {
    if (path.includes('/history')) return [report]
    if (path.includes('/findings')) return path.includes('kind=corrupt') ? [] :
      [{ id: 1, path: 'missing.jpg', kind: 'missing', account_id: 1 }]
    return { running: false, report }
  })
  const el = document.createElement('div')
  const app = createApp(VerifyView)
  try {
    app.mount(el)
    await vi.waitFor(() => expect(el.textContent).toContain('missing.jpg'))
    // What a level says is what was proven; the level iCloud can never reach is not listed.
    expect(Array.from(el.querySelectorAll('.levels span'), n => n.textContent?.replace(/\s/g, ''))).toEqual([
      '未校验·0', '大小一致·0', '与下载时一致·474', '损坏·0',
    ])
    const filter = el.querySelector<HTMLSelectElement>('.panel select')!
    filter.value = 'corrupt'
    filter.dispatchEvent(new Event('change'))
    await vi.waitFor(() => expect(el.textContent).not.toContain('missing.jpg'))
    expect(get.mock.calls.at(-1)?.[0]).toContain('kind=corrupt')
    expect(Array.from(el.querySelectorAll('a'), a => a.getAttribute('href'))).toEqual([
      '/api/v1/verifications/9/export?format=json&kind=corrupt', '/api/v1/verifications/9/export?format=csv&kind=corrupt',
    ])
    selectedAccountId.value = 2
    await vi.waitFor(() => expect(get.mock.calls.at(-1)?.[0]).toContain('kind=corrupt&account_id=2'))
    for (const link of Array.from(el.querySelectorAll('a'))) expect(link.href).toContain('kind=corrupt&account_id=2')
  } finally {
    selectedAccountId.value = null
    app.unmount()
    get.mockRestore()
  }
})
