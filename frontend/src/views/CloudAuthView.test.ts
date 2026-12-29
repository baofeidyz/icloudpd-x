// @vitest-environment jsdom
import { createApp, nextTick } from 'vue'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'
import { expect, it, vi } from 'vitest'
import CloudAuthView from './CloudAuthView.vue'

vi.mock('../events', () => ({
  createThrottled: () => ({ cancel() {} }),
  subscribeEvents: () => () => {},
  SSE_FALLBACK_POLL_MS: 30000,
}))
vi.mock('../api', () => ({ api: {
  get: async (path: string) => {
    if (path.includes('auth/status')) return { accounts: [{ account_id: 1, auth_state: 'AUTHENTICATED' }] }
    if (path.includes('scope/options')) return {
      options: [], current: { personal_mode: 'all', personal_albums: [], shared_libraries: [] },
    }
    if (path.includes('photo-size')) return { sizes: ['original'] }
    return { personal_dir: '/photos', shared_dir: '/photos', dir_structure: 'year_month' }
  },
  put: async (_path: string, data: object) => data,
} }))

it.each(['saved', 'discard', 'revert'])('guards navigation after backup edits: %s', async scenario => {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/auth', component: CloudAuthView },
    { path: '/', component: { render: () => null } },
  ] })
  await router.push('/auth')
  const app = createApp(RouterView).use(router)
  const root = document.createElement('div')
  document.body.append(root)
  app.mount(root)
  const click = (selector: string) => root.querySelector<HTMLElement>(selector)!.click()
  const settle = () => new Promise(resolve => setTimeout(resolve, 0))
  try {
    await settle()
    click('.account-row button')
    await settle()
    const modal = root.querySelector('dialog.discard-dialog')!
    const show = vi.fn()
    Object.assign(modal, { showModal: show })
    click('input[value="albums"]')
    click('input[value="flat"]')
    await nextTick()
    click('.scope-actions button')
    await settle()
    expect(root.querySelector('.saved-tip')).toBeTruthy()
    if (scenario === 'saved') {
      await router.push('/')
      expect(show).not.toHaveBeenCalled()
      expect(router.currentRoute.value.path).toBe('/')
      return
    }
    click('input[value="all"]')
    await nextTick()
    expect(root.querySelector('.saved-tip')).toBeNull()
    const leaving = router.push('/')
    await settle()
    expect(show).toHaveBeenCalledOnce()
    if (scenario === 'discard') Object.assign(modal, { returnValue: 'discard' })
    modal.dispatchEvent(new Event('close'))
    await leaving
    if (scenario === 'discard') {
      expect(router.currentRoute.value.path).toBe('/')
      return
    }
    expect(router.currentRoute.value.path).toBe('/auth')
    click('input[value="albums"]')
    await nextTick()
    await router.push('/')
    expect(show).toHaveBeenCalledOnce()
    expect(router.currentRoute.value.path).toBe('/')
  } finally {
    app.unmount()
    root.remove()
  }
})
