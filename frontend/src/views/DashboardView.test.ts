import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createApp, nextTick, type App } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { setLocale } from '../i18n'

// 仪表盘「开始备份」门禁与「备份完成」提示的视图级测试：用 createApp 直接挂载
// （仓库未引入 @vue/test-utils），只替换 API / SSE / 扫描详情子组件，模板逻辑走真实渲染。
const { getMock, refreshFns } = vi.hoisted(() => ({
  getMock: vi.fn(),
  refreshFns: [] as Array<() => void>,
}))
vi.mock('../api', () => ({
  api: { get: (url: string) => getMock(url), post: vi.fn(), patch: async () => ({}) },
}))
vi.mock('../events', () => ({
  SSE_FALLBACK_POLL_MS: 30000,
  // 不节流：把 refresh 交出来，测试里手动触发一次状态刷新（模拟轮询看到队列清空）
  createThrottled: (fn: () => void) => {
    refreshFns.push(fn)
    return { call: fn, cancel: () => {} }
  },
  subscribeEvents: () => () => {},
}))
vi.mock('../components/ScanDetailsPanel.vue', () => ({
  default: { name: 'ScanDetailsPanel', render: () => null },
}))
import DashboardView from './DashboardView.vue'
import { api } from '../api'

type AnyStatus = Record<string, any>

function makeStatus(over: AnyStatus = {}, factors: AnyStatus = {}): AnyStatus {
  return {
    completion: {
      complete: true,
      state_label: '已验证备份',
      asset_rate: 1,
      resource_rate: 1,
      asset_complete: 16575,
      resource_complete: 22780,
      asset_on_disk: 16575,
      resource_on_disk: 22780,
      denominators: { assets: 16575, resources: 22780 },
      byte_progress: { bytes: 2 ** 40, expected_bytes: 2 ** 40, known_resources: 22780, unknown_resources: 0 },
      empty_library: false,
      problems: [],
      factors: {
        missing_resources: 0,
        insufficiently_verified_resources: 0,
        size_match_only_resources: 0,
        ...factors,
      },
      ...(over.completion ?? {}),
    },
    sync_paused: false,
    sync_ever_started: true,
    verify_running: false,
    verify_pending: 0,
    queue: { pending: 0, retry_wait: 0 },
    failed_tasks: 0,
    scan_in_progress: false,
    active_tasks: 0,
    last_scan_run_id: 7,
    ...over,
  }
}

let current: AnyStatus
let app: App | null = null
let el: HTMLElement | null = null

async function flush(): Promise<void> {
  for (let i = 0; i < 6; i++) await Promise.resolve()
  await nextTick()
  for (let i = 0; i < 6; i++) await Promise.resolve()
  await nextTick()
}

async function mount(): Promise<HTMLElement> {
  el = document.createElement('div')
  document.body.appendChild(el)
  app = createApp(DashboardView)
  app.use(createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: DashboardView }],
  }))
  app.mount(el)
  await flush()
  return el
}

function actionButton(label: string): HTMLButtonElement | undefined {
  return Array.from(el!.querySelectorAll<HTMLButtonElement>('.actions button')).find((b) =>
    b.textContent?.includes(label),
  )
}
const labels = () => Array.from(el!.querySelectorAll('.actions button')).map((b) => b.textContent?.trim())
const banner = () => el!.querySelector('.backup-done')?.textContent ?? ''

beforeEach(() => {
  localStorage.setItem('icloudx-locale', 'zh-Hans')
  setLocale('zh-Hans')
  refreshFns.length = 0
  getMock.mockReset()
  current = makeStatus()
  getMock.mockImplementation(async (url: string) =>
    url === '/api/v1/status' ? current : { id: 7, state: 'COMPLETE', error_code: null, error_detail: null },
  )
})
afterEach(() => {
  app?.unmount()
  app = null
  el?.remove()
  el = null
  document.body.innerHTML = ''
})

describe('仪表盘「开始备份」按钮', () => {
  it('按钮文案是「开始备份」，不再出现「同步」', async () => {
    await mount()
    expect(labels()).toEqual(['立即扫描', '开始备份', '重试全部失败', '重新校验'])
    expect(el!.querySelector('.actions')!.textContent).not.toContain('同步')
    expect(el!.querySelector('.strip')!.textContent).toContain('同步待命')
  })

  it('清单里还有文件没在本机 → 可点击，无「备份完成」横幅', async () => {
    current = makeStatus({}, { missing_resources: 12 })
    await mount()
    const btn = actionButton('开始备份')!
    expect(btn.disabled).toBe(false)
    expect(banner()).toBe('')
  })

  it('备份完成（文件已全部在本机、队列空闲）→ 明确提示，且不允许再点「开始备份」', async () => {
    await mount()
    const btn = actionButton('开始备份')!
    expect(btn.disabled).toBe(true)
    expect(btn.title).toBe('备份已完成：扫描发现新文件后才能再次备份')
    expect(banner()).toContain('备份完成')
    expect(banner()).toContain('最新扫描清单中的 22780 个文件已全部在本机。')
    expect(banner()).toContain('之后新增的照片需先「立即扫描」才会加入备份。')
  })

  it('本地索引命中、等待后台核验的文件算作已在本机（不重下）→ 仍是备份完成', async () => {
    current = makeStatus(
      {},
      { insufficiently_verified_resources: 30, size_match_only_resources: 30 },
    )
    await mount()
    expect(actionButton('开始备份')!.disabled).toBe(true)
    expect(banner()).toContain('备份完成')
  })

  it('备份进行中（队列有活动）→ 显示「暂停备份」；完成后自动切为禁用的「开始备份」+ 横幅', async () => {
    current = makeStatus({ active_tasks: 1, queue: { pending: 200, retry_wait: 0 } }, { missing_resources: 201 })
    await mount()
    expect(labels()).toEqual(['立即扫描', '暂停备份', '重试全部失败', '重新校验'])
    expect(banner()).toBe('')
    // 轮询：队列清空、文件全部落盘
    current = makeStatus()
    refreshFns[0]()
    await flush()
    expect(actionButton('暂停备份')).toBeUndefined()
    expect(actionButton('开始备份')!.disabled).toBe(true)
    expect(banner()).toContain('备份完成')
  })

  it('暂停中且队列有任务 → 「恢复备份」；暂停但队列已空且备份完成 → 不再给无操作的「恢复备份」', async () => {
    current = makeStatus({ sync_paused: true, queue: { pending: 5, retry_wait: 0 } }, { missing_resources: 5 })
    await mount()
    expect(actionButton('恢复备份')).toBeDefined()
    expect(actionButton('开始备份')).toBeUndefined()

    app!.unmount()
    app = null
    el!.remove()
    current = makeStatus({ sync_paused: true })
    await mount()
    expect(actionButton('恢复备份')).toBeUndefined()
    expect(actionButton('开始备份')!.disabled).toBe(true)
    expect(banner()).toContain('备份完成')
  })

  it('扫描进行中 → 禁用并说明等扫描完成', async () => {
    current = makeStatus({ scan_in_progress: true }, { missing_resources: 12 })
    await mount()
    const btn = actionButton('开始备份')!
    expect(btn.disabled).toBe(true)
    expect(btn.title).toBe('扫描进行中，完成后即可开始备份')
    expect(banner()).toBe('')
  })

  it('从未扫描 / 空图库 → 没有可备份的清单：禁用并提示先扫描，不构成「备份完成」', async () => {
    current = makeStatus({
      last_scan_run_id: null,
      completion: { state_label: '未开始', denominators: { assets: 0, resources: 0 }, factors: {} },
    })
    await mount()
    let btn = actionButton('开始备份')!
    expect(btn.disabled).toBe(true)
    expect(btn.title).toBe('还没有可备份的文件：请先「立即扫描」')
    expect(banner()).toBe('')

    app!.unmount()
    app = null
    el!.remove()
    current = makeStatus({
      completion: { state_label: '空图库', denominators: { assets: 0, resources: 0 }, empty_library: true, factors: {} },
    })
    await mount()
    btn = actionButton('开始备份')!
    expect(btn.disabled).toBe(true)
    expect(btn.title).toBe('空图库：云端未观察到任何照片。')
    expect(banner()).toBe('')
  })

  it('旧后端缺 factors → 保持旧行为：按钮可点', async () => {
    current = makeStatus({ completion: { state_label: '已验证备份', denominators: { assets: 16575, resources: 22780 } } })
    await mount()
    expect(actionButton('开始备份')!.disabled).toBe(false)
    expect(banner()).toBe('')
  })
})

describe('备份完成 toast', () => {
  it('页面打开期间目睹「进行中 → 完成」→ 右下角提示一次', async () => {
    current = makeStatus({ active_tasks: 1 }, { missing_resources: 1 })
    await mount()
    expect(document.body.textContent).not.toContain('✅ 备份完成')
    current = makeStatus()
    refreshFns[0]()
    await flush()
    expect(document.body.textContent).toContain('✅ 备份完成')
    expect(document.body.textContent).toContain('最新扫描清单中的 22780 个文件已全部在本机。')
  })

  it('打开页面时早已完成 / 队列清空但有失败文件 → 不弹 toast（只有常驻横幅或失败提示）', async () => {
    await mount()
    expect(document.body.textContent).not.toContain('✅ 备份完成')

    app!.unmount()
    app = null
    el!.remove()
    current = makeStatus({ failed_tasks: 2 }, { missing_resources: 2 })
    await mount()
    expect(document.body.textContent).not.toContain('✅ 备份完成')
    expect(banner()).toBe('')
  })
})

describe('开始备份前的预览', () => {
  const idle = { id: 7, state: 'COMPLETE', error_code: null, error_detail: null }
  const plan = {
    download: 3, replace: 1, archive: 0, runs: { '1:primary-library': 7 },
    conflict: 2, bytes: 5 * 2 ** 20, unknown_size: 1, history_bytes: 2 * 2 ** 10, free_bytes: 100 * 2 ** 20,
  }

  it('替换或冲突会动到已有文件：先讲清数量、空间和冲突，取消就不提交', async () => {
    current = makeStatus({}, { missing_resources: 12 })
    getMock.mockImplementation(async (url: string) =>
      url === '/api/v1/status' ? current : url.startsWith('/api/v1/sync/preview') ? plan : idle,
    )
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    try {
      await mount()
      actionButton('开始备份')!.click()
      await flush()
      expect(confirm).toHaveBeenCalledTimes(1)
      const text = confirm.mock.calls[0][0]
      expect(text).toContain('待下载编辑版 3 个，其中更新 1 个')
      expect(text).toContain('预计下载 5.0 MiB；历史副本已占用 2.0 KiB；可用空间 100.0 MiB。')
      expect(text).toContain('其中 1 个文件云端未给出大小，未计入。')
      expect(text).toContain('2 个编辑副本停在替换中途')
      expect(api.post).not.toHaveBeenCalled()

      confirm.mockReturnValue(true)
      actionButton('开始备份')!.click()
      await flush()
      // 原样带回预览：后端据此拒绝过期的计划（估算数字由后端自行忽略）。
      expect(vi.mocked(api.post)).toHaveBeenCalledWith('/api/v1/sync/start', {
        account_id: undefined, preview: plan,
      })
    } finally {
      confirm.mockRestore()
    }
  })

  it('只是新下载、没有冲突时不打断用户', async () => {
    current = makeStatus({}, { missing_resources: 12 })
    const plain = { download: 4, replace: 0, archive: 0, runs: {}, conflict: 0, bytes: 2 ** 20, unknown_size: 0, history_bytes: 0, free_bytes: 2 ** 30 }
    getMock.mockImplementation(async (url: string) =>
      url === '/api/v1/status' ? current : url.startsWith('/api/v1/sync/preview') ? plain : idle,
    )
    const confirm = vi.spyOn(window, 'confirm')
    try {
      await mount()
      actionButton('开始备份')!.click()
      await flush()
      expect(confirm).not.toHaveBeenCalled()
      expect(vi.mocked(api.post)).toHaveBeenCalledWith('/api/v1/sync/start', {
        account_id: undefined, preview: plain,
      })
    } finally {
      confirm.mockRestore()
    }
  })
})

it('刷新后以本地时间展示上一次扫描和校验，缺少记录时显示占位符', async () => {
  const root = await mount()
  const times = () => Array.from(root.querySelectorAll('.groups section:nth-child(-n+2) dl div:first-child dd'), node => node.textContent)
  expect(times()).toEqual(['—', '—'])
  current = makeStatus({
    last_scan_at: new Date(2026, 11, 28, 9, 5, 1).toISOString(),
    last_verification_at: new Date(2026, 11, 27, 18, 30, 2).toISOString(),
  })
  refreshFns[0]!()
  await flush()
  expect(times()).toEqual(['12-28 09:05', '12-27 18:30'])
})

it('文件已在本机但等待确认时，顶部和操作区都不宣称已验证', async () => {
  current = makeStatus()
  current.completion.complete = false
  current.completion.state_label = '待确认扫描'
  const root = await mount()
  expect(root.querySelector('.verdict-chip')?.textContent).toContain('等待再次扫描确认')
  expect(banner()).toContain('清单文件已全部在本机')
  expect(actionButton('开始备份')?.disabled).toBe(true)
})

it('五种语言的全部历史入口都直接指向对应页面', async () => {
  const root = await mount()
  for (const [lang, history] of [
    ['zh-Hans', '全部历史'], ['zh-Hant', '全部歷史'], ['en', 'All history'], ['ja', '全履歴'], ['ko', '전체 기록'],
  ] as const) {
    setLocale(lang)
    await flush()
    const links = Array.from(root.querySelectorAll('a.history-link'))
    expect(links.map(link => link.getAttribute('href'))).toEqual(['/scans', '/verify#history', '/backups'])
    expect(links.every(link => link.textContent?.includes(history))).toBe(true)
    expect(root.querySelector('.overview dialog')).toBeNull()
  }
  setLocale('zh-Hans')
})

it('五种语言的备份历史空状态和标题', async () => {
  const { default: BackupsView } = await import('./BackupsView.vue')
  getMock.mockResolvedValue([])
  el = document.createElement('div')
  app = createApp(BackupsView)
  app.mount(el)
  for (const [lang, title, empty] of [
    ['zh-Hans', '备份历史', '暂无记录'], ['zh-Hant', '備份歷史', '暫無記錄'],
    ['en', 'Backup History', 'No records'], ['ja', 'バックアップ履歴', '記録なし'],
    ['ko', '백업 기록', '기록 없음'],
  ] as const) {
    setLocale(lang)
    await flush()
    expect(el.querySelector('h1')?.textContent).toBe(title)
    expect(el.querySelector('.activity-history p')?.textContent).toBe(empty)
  }
  setLocale('zh-Hans')
})
