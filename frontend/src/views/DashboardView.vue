<script setup lang="ts">
import { ref, computed, watch, onMounted, onUnmounted } from 'vue'
import { api } from '../api'
import Icon from '../components/Icon.vue'
import ScanDetailsPanel from '../components/ScanDetailsPanel.vue'
import { SSE_FALLBACK_POLL_MS, createThrottled, subscribeEvents } from '../events'
import { formatClock } from '../format'
import { fmtBytePair, fmtBytes } from '../bytes'
import { useI18n } from '../i18n'
import { d as dashboardText } from '../dashboardText'
import DashboardOverview from '../components/DashboardOverview.vue'
import { verdict, type Factors, type Activity } from '../dashboardStatus'
import { accountLabel, selectedAccountId } from '../accountStore'
import {
  aggregateDiskUsage,
  backupQueueBusy,
  backupStartGate,
  backupUpToDate,
  canRetryFailed,
  hasVerifiableFiles,
  nothingTracked,
  type DiskUsageRoot,
} from '../statusRules'

const { t } = useI18n()

interface ScanRunInfo {
  id: number
  state: string
  error_code: string | null
  error_detail: string | null
}

// 备份预览：三个计数是计划本体，提交时会原样带回校验；其余为仅供参考的估算。
type EditPreview = {
  download: number; replace: number; archive: number
  conflict?: number; bytes?: number; unknown_size?: number; history_bytes?: number; free_bytes?: number | null
}

interface Status {
  pending_archive?: number
  completion: {
    complete: boolean
    state_label: string
    asset_rate: number | null
    resource_rate: number | null
    // 分子（后端 2026-12 新增；旧响应缺失时前端按 0 兜底）
    asset_complete?: number
    resource_complete?: number
    // 已在本机分子（文件名+大小匹配即计入，含后台哈希核验中的本地索引文件）
    asset_on_disk?: number
    resource_on_disk?: number
    denominators: { assets: number; resources: number }
    byte_progress: {
      bytes: number
      expected_bytes?: number
      known_resources: number
      unknown_resources: number
    }
    empty_library: boolean
    problems: string[]
    // 判定因子明细（后端 summary().factors）：本地索引计数 + 「开始备份」门禁的未备份文件数
    factors?: Factors
    zero_required_tracked?: boolean
  }
  activity?: Activity
  sync_paused: boolean
  // 同步是否至少成功启动过一次：区分「暂停中→恢复同步」与「从未启动→开始同步」
  sync_ever_started?: boolean
  // 本地索引文件的默认后台哈希核验：是否在跑 + 剩余待核验数
  verify_running?: boolean
  verify_pending?: number
  queue?: { pending: number; retry_wait: number }
  failed_tasks?: number
  recent_failures?: Array<{ task_id: number; file_name: string; state: string; error_code: string | null; error_message: string }>
  download_pacing?: { workers: number; processed: number; limit: number; pause_remaining: number | null } | null
  disk_usage?: DiskUsageRoot[]
  active_downloads?: Array<{ task_id: number; file_name: string; file_path?: string; bytes_written: number; total_bytes: number | null }>
  recent_downloads?: Array<{ task_id: number; file_name: string; file_path?: string; bytes_written: number }>
  scan_in_progress: boolean
  active_tasks: number
  last_scan_at?: string | null
  last_verification_at?: string | null
  last_scan_run_id: number | null
  // 多账号：逐账号完成判定（多账号时展示分账号进度）
  accounts?: Array<{
    account_id: number
    display_name: string | null
    completion: {
      complete?: boolean
      factors?: Factors
      empty_library?: boolean
      state_label: string
      asset_rate: number | null
      resource_rate: number | null
      denominators: { assets: number; resources: number }
    }
  }>
  // 扫描实时进度（扫描中逐页更新；含最近终态摘要）
  scan_progress?: ScanProgressEntry[]
}

interface ScanProgressEntry {
  account_id: number
  display_name: string | null
  scan_run_id: number
  phase: 'started' | 'scanning' | 'validating' | 'local_indexing' | 'done'
  state: string | null
  pages_done: number
  observed_unique: number
  duplicate_count: number
  expected_total: number | null
  problem_count: number
}

const status = ref<Status | null>(null)
const lastScan = ref<ScanRunInfo | null>(null)
const error = ref('')
const actionNotice = ref('')
// 「开始备份」loading 态：请求发出至界面反映队列为止按钮转圈禁用
const syncStarting = ref(false)
const timer = ref<number | null>(null)
// 完成判定最近一次成功刷新的时刻（页面副标题如实展示，不再写死「刚刚」）
const updatedAt = ref<number | null>(null)

async function refresh() {
  try {
    status.value = await api.get<Status>('/api/v1/status')
    updatedAt.value = Date.now()
    error.value = ''
    // 最近一次扫描若失败/不完整，必须可见——这是「点了扫描没反应」的可见性保障
    const rid = status.value.last_scan_run_id
    if (rid != null && !status.value.scan_in_progress) {
      try {
        const run = await api.get<ScanRunInfo>(`/api/v1/scans/${rid}`)
        lastScan.value = run.state === 'FAILED' || run.state === 'INCOMPLETE' ? run : null
      } catch {
        lastScan.value = null
      }
    } else {
      lastScan.value = null
    }
  } catch (e: any) {
    if (e.status !== 401) error.value = e.message
  }
}

let noticeTimer: number | null = null
function showNotice(msg: string) {
  actionNotice.value = msg
  if (noticeTimer) clearTimeout(noticeTimer)
  noticeTimer = window.setTimeout(() => { actionNotice.value = '' }, 4000)
}

async function action(path: string, body?: unknown, successKey?: string) {
  try {
    const r = await api.post<{
      planned?: Record<string, number>
      // 每库计划涉及的文件数（含已在队列中的；旧后端缺失）
      planned_tasks?: Record<string, number>
    }>(path, body)
    // 操作成功也要可见：幂等成功（数字不变）时尤其需要反馈；toast 4s 自动消失
    if (path === '/api/v1/sync/start' && r?.planned) {
      // 优先报「排了多少个文件」（后端 planned_tasks）；点击瞬间清单刚好追平时如实告知没有新文件。
      // 旧后端无 planned_tasks → 回退按库数提示。
      const files = r.planned_tasks ? Object.values(r.planned_tasks).reduce((a, b) => a + b, 0) : null
      if (files === 0) showNotice(t('dash.syncNothingPlanned'))
      else if (files !== null) showNotice(t('dash.syncQueued', { n: files }))
      else showNotice(t('dash.syncPlanned', { n: Object.keys(r.planned).length }))
    } else if (successKey) {
      showNotice(t(successKey))
    }
  } catch (e: any) {
    // 操作失败必须可见：扫描/同步/校验的 4xx/5xx 不允许静默丢弃
    error.value = e?.message ?? String(e)
    actionNotice.value = ''
  }
  await refresh()
}

async function startSync(accountId: number | null) {
  syncStarting.value = true
  try {
    const preview = await api.get<EditPreview>(
      '/api/v1/sync/preview' + (accountId != null ? '?account_id=' + accountId : ''),
    )
    // 替换和归档会动已有文件，冲突需要人工知情：这三种情况先让用户看清再继续。
    // 空间数字仅供参考（会自行变化），不参与计划的过期校验。
    const lines = [t('v.check.preview', {
      n: preview.download, r: preview.replace, a: preview.archive,
    })]
    if (preview.download || preview.replace) lines.push(t('v.check.previewSpace', {
      size: fmtBytes(preview.bytes ?? 0),
      history: fmtBytes(preview.history_bytes ?? 0),
      free: preview.free_bytes == null ? '—' : fmtBytes(preview.free_bytes),
    }))
    if (preview.unknown_size) lines.push(t('v.check.previewUnknownSize', { n: preview.unknown_size }))
    if (preview.conflict) lines.push(t('v.check.previewConflicts', { n: preview.conflict }))
    if ((preview.replace || preview.archive || preview.conflict) && !window.confirm(lines.join('\n'))) return
    await action('/api/v1/sync/start', { account_id: accountId ?? undefined, preview })
  } catch (e: any) {
    error.value = e.message
  } finally {
    syncStarting.value = false
  }
}

// 备份单按钮状态机：队列有活动（执行中/待执行/重试等待）即视为「备份进行中」，
// 展示「暂停备份」；否则展示「开始备份」。批间休息（pending>0）仍算进行中。
// 注意：scan_in_progress 不算备份进行中——扫描时队列必然为空，把它算进去会
// 在从未备份过的部署上误显示「暂停备份」（2026-12 用户报告的交互错误）。
const syncRunning = computed(() => backupQueueBusy(status.value))

// 「开始备份」门禁：清单里还有文件没在本机才可点（ready）。备份完成（up_to_date）
// 后禁用，直到一次新扫描再次发现未备份的文件；没有清单（nothing）提示先扫描。
const startGate = computed(() => status.value?.pending_archive && !status.value.scan_in_progress ? 'ready' : backupStartGate(status.value))
const startHint = computed(() => {
  if (startGate.value === 'scanning') return t('dash.startSyncAfterScan')
  if (startGate.value === 'up_to_date') return status.value?.completion.complete ? t('dash.startUpToDate') : dashboardText('local')
  if (startGate.value === 'nothing') {
    return status.value?.completion.empty_library ? t('dash.emptyLibrary') : t('dash.startNeedsScan')
  }
  return undefined
})

// 备份完成：队列空闲且最新清单的文件已全部在本机（横幅常驻，解释按钮为何禁用）
const backupDone = computed(() => !status.value?.pending_archive && backupUpToDate(status.value))

const firstProblemDetail = computed(() => {
  if (!lastScan.value?.error_detail) return ''
  try {
    const problems = JSON.parse(lastScan.value.error_detail) as Array<{ detail?: string }>
    return problems.find((p) => p.detail)?.detail ?? ''
  } catch {
    return ''
  }
})


function labelClass(label: string): string {
  if (label.startsWith('已验证备份')) return 'ok'
  if (label.includes('等待') || label === '待确认扫描' || label === '下载中') return 'warn'
  if (label === '存在失败' || label === '覆盖不确定') return 'bad'
  return ''
}

// ---------- 扫描完成 toast：与 Telegram 完成通知同一份结构化载荷 ----------
const scanToast = ref('')
let scanToastTimer: number | null = null

function showScanToast(ev: any) {
  if (!ev || ev.state == null) return
  const failed = ev.state !== 'COMPLETE'
  const lines: string[] = [t(failed ? 'dash.toast.failed' : 'dash.toast.done', { id: ev.scan_run_id })]
  if (!failed) {
    if (ev.observed_unique != null && ev.expected_total != null) {
      lines.push(
        t(
          ev.observed_unique === ev.expected_total ? 'dash.toast.match' : 'dash.toast.mismatch',
          { obs: ev.observed_unique, cloud: ev.expected_total },
        ),
      )
    }
    if ((ev.new_assets ?? 0) > 0) {
      lines.push(t('dash.toast.new', { n: ev.new_assets, size: fmtBytes(ev.new_assets_bytes ?? 0) }))
    }
    if ((ev.local_indexed ?? 0) > 0 || (ev.local_unmatched ?? 0) > 0) {
      lines.push(t('dash.toast.localIndexed', { n: ev.local_indexed ?? 0, u: ev.local_unmatched ?? 0 }))
    }
    if ((ev.problem_count ?? 0) > 0) {
      lines.push(t('dash.toast.problems', { n: ev.problem_count }))
    }
  }
  scanToast.value = lines.join('\n')
  if (scanToastTimer !== null) clearTimeout(scanToastTimer)
  scanToastTimer = window.setTimeout(() => (scanToast.value = ''), 8000)
}

// ---------- 备份完成 toast：仅在页面打开期间目睹「进行中 → 完成」时弹一次（8s）----------
// 与常驻横幅互补：横幅说明当前状态，toast 负责在下载面板清空的那一刻提醒用户。
// 刷新页面 / 再次进入不算事件，不弹（否则每次打开仪表盘都会打扰）。
const backupHeadline = computed(() => status.value?.completion.complete ? t('dash.backupDone') : dashboardText('local'))
const backupToast = ref('')
let backupToastTimer: number | null = null

watch(syncRunning, (running, wasRunning) => {
  if (running || !wasRunning || !backupDone.value) return
  backupToast.value = `✅ ${backupHeadline.value}\n${t('dash.backupDoneBody', {
    n: status.value?.completion.denominators.resources ?? 0,
  })}`
  if (backupToastTimer !== null) clearTimeout(backupToastTimer)
  backupToastTimer = window.setTimeout(() => (backupToast.value = ''), 8000)
})

// ---------- 进度卡（2026-12 重构：三卡，每卡百分比 + 进度条 + 分子/分母脚注） ----------
// 同步运行/暂停状态不再单独成卡：操作按钮形态（开始/暂停/恢复）与失败横幅已完整表达

function pct(rate: number | null): string {
  return rate === null ? '—' : (rate * 100).toFixed(1) + '%'
}

function barStyle(rate: number | null): Record<string, string> {
  return { width: Math.min(100, (rate ?? 0) * 100).toFixed(1) + '%' }
}

const completion = computed(() => status.value?.completion ?? null)

// 按钮可用性：没有失败任务 / 本机没有可校验文件时禁用，并用 title 说明原因
const retryEnabled = computed(() => canRetryFailed(status.value))
const reverifyEnabled = computed(() => hasVerifiableFiles(status.value))

const assetFoot = computed(() => {
  const c = completion.value
  if (!c) return ''
  if (c.denominators.assets === 0) return t('dash.nothingTracked')
  const done = c.asset_complete ?? 0
  const pending = (c.asset_on_disk ?? done) - done
  if (pending > 0) return t('dash.assetFootVerifying', { done, n: c.denominators.assets, pending })
  return t('dash.assetFoot', { done, n: c.denominators.assets })
})

const resourceFoot = computed(() => {
  const c = completion.value
  if (!c) return ''
  if (c.denominators.resources === 0) return t('dash.nothingTracked')
  const done = c.resource_complete ?? 0
  // 有已在本机但尚未核验完的文件：脚注如实区分「已核验」与「核验中」
  const pending = (c.resource_on_disk ?? done) - done
  if (pending > 0) return t('dash.resourceFootVerifying', { done, n: c.denominators.resources, pending })
  return t('dash.resourceFoot', { done, n: c.denominators.resources })
})

// 展示进度口径：已在本机（含后台核验中）；旧后端无 on_disk 字段时回退到已核验比例
const assetPct = computed(() => {
  const c = completion.value
  if (!c) return null
  if (c.asset_on_disk == null) return c.asset_rate
  return c.denominators.assets === 0 ? null : c.asset_on_disk / c.denominators.assets
})
const resourcePct = computed(() => {
  const c = completion.value
  if (!c) return null
  if (c.resource_on_disk == null) return c.resource_rate
  return c.denominators.resources === 0 ? null : c.resource_on_disk / c.denominators.resources
})

// 字节进度分母：已知大小资源的期望字节总和（后端新字段；旧响应缺失时回退为 0）
const expectedBytes = computed(() => completion.value?.byte_progress?.expected_bytes ?? 0)
// 已下载 / 总量：两端统一单位（按总量选，过 TiB 后整体切到 TiB）
const bytePair = computed(() =>
  fmtBytePair(completion.value?.byte_progress?.bytes ?? 0, expectedBytes.value),
)

const byteBarStyle = computed(() => {
  const b = completion.value?.byte_progress
  if (!b || expectedBytes.value <= 0) return { width: '0%' }
  return { width: Math.min(100, (b.bytes / expectedBytes.value) * 100).toFixed(1) + '%' }
})

const byteFoot = computed(() => {
  const c = completion.value
  const b = c?.byte_progress
  if (!c || !b) return ''
  // 云端一个条目都没观察到：「0 B — 全部大小已知」读起来像已完成，改用空态措辞
  if (nothingTracked(status.value)) return t('dash.nothingTracked')
  if (b.unknown_resources > 0) return t('dash.unknownNotCounted', { n: b.unknown_resources })
  return t('dash.allSizesKnown')
})

// 备份目录实际占用（上次扫描本地索引时量出）：目录里未匹配到 iCloud 图库的文件
// 不计入「已下载体积」（后者按云端大小计算，不会超过云端总量），只在这里可见
const diskUsage = computed(() => aggregateDiskUsage(status.value?.disk_usage))
const diskPair = computed(() => (diskUsage.value ? fmtBytePair(diskUsage.value.outside_bytes, diskUsage.value.bytes) : null))

// 本地已有（未核验）：仅 SIZE_MATCH 的必需资源数（扫描期本地索引命中）
const sizeMatchOnly = computed(
  () => completion.value?.factors?.size_match_only_resources ?? 0,
)

// 下载行百分比：总大小未知时返回空串（由流动条表达）
function dlPercent(d: { bytes_written: number; total_bytes: number | null }): string {
  if (!d.total_bytes) return ''
  return Math.min(100, (d.bytes_written / d.total_bytes) * 100).toFixed(0) + '%'
}

// 批次节流行：下载进行中才展示（本批 X/Y 条 · 批次结束后将短暂休息 / 短暂休息 Z 秒）
const pacingLine = computed(() => {
  const s = status.value
  const p = s?.download_pacing
  if (!s || !p || s.scan_in_progress) return ''
  if ((s.active_tasks ?? 0) === 0 && !p.pause_remaining) return ''
  if (p.pause_remaining) return t('dash.batchPause', { p: p.processed, l: p.limit, s: Math.ceil(p.pause_remaining) })
  return t('dash.batchProgress', { p: p.processed, l: p.limit })
})

const detailDialog = ref<HTMLDialogElement>()
const badge = computed(() => status.value && verdict(status.value))

// 完成判定由 SSE 事件驱动：任一状态变化事件到达即刷新（节流，事件风暴下至多每秒一次）。
const throttledRefresh = createThrottled(refresh, 1000)
let unsubscribers: Array<() => void> = []
let fastTimer: number | null = null

onMounted(() => {
  throttledRefresh.call()
  // snapshot 覆盖建连与每次断线重连；task/plan 覆盖任务终态与计划生成；
  // scan_progress 覆盖扫描中的逐页进度；scan 终态单独处理（toast 摘要 + 刷新）
  for (const type of ['snapshot', 'task', 'plan', 'scan_progress', 'delta']) {
    unsubscribers.push(subscribeEvents(type, throttledRefresh.call))
  }
  unsubscribers.push(
    subscribeEvents('scan', (data: any) => {
      throttledRefresh.call()
      showScanToast(data)
    }),
  )
  // 兜底：无事件覆盖的状态变化（如经 Telegram 暂停/恢复、会话过期）最迟 30 秒收敛
  timer.value = window.setInterval(throttledRefresh.call, SSE_FALLBACK_POLL_MS)
  // 下载/扫描进行中：SSE 无事件也 2s 一拉，实时进度条不卡顿
  fastTimer = window.setInterval(() => {
    const s = status.value
    if (!s) return
    if ((s.active_downloads?.length ?? 0) > 0 || s.active_tasks > 0 || s.scan_in_progress) {
      throttledRefresh.call()
    }
  }, 2000)
})
onUnmounted(() => {
  if (timer.value) clearInterval(timer.value)
  if (backupToastTimer !== null) clearTimeout(backupToastTimer)
  unsubscribers.forEach((u) => u())
  unsubscribers = []
  if (fastTimer !== null) clearInterval(fastTimer)
  throttledRefresh.cancel()
})
</script>

<template>
  <h1>{{ t('dash.title') }}</h1>
  <div class="page-sub">
    {{ t('dash.updatedAt', { time: updatedAt ? formatClock(updatedAt) : '—' }) }}
    <button v-if="badge" class="verdict-chip" :class="badge.tone" aria-haspopup="dialog"
      @click="detailDialog?.showModal()">{{ badge.label }} ›</button>
  </div>
  <dialog ref="detailDialog" class="glass dashboard-dialog" aria-labelledby="verdict-title">
    <header><h3 id="verdict-title">{{ badge?.label }}</h3>
      <button class="btn" @click="detailDialog?.close()">{{ t('v.cleanup.close') }}</button>
    </header>
    <p v-if="completion?.denominators.resources">{{ resourceFoot }}</p>
    <p>{{ badge?.detail }}</p>
  </dialog>
  <div v-if="error" class="error-box" style="margin-top: 1rem">{{ error }}</div>
  <div v-if="lastScan" class="banner bad" style="margin-top: 1rem">
    <Icon name="verify" :size="20" />
    <div>
      <b>{{ t('dash.lastScanFailed') }} ({{ lastScan.error_code || lastScan.state }})</b>
      <p v-if="firstProblemDetail">{{ firstProblemDetail }}</p>
    </div>
  </div>

  <template v-if="status">
    <div class="cards" style="margin-top: 0.4rem">
      <!-- 照片/视频完成度：按「已在本机」计（含后台哈希核验中的本地索引文件）；
           顶部「已验证备份」状态仍只认核验通过的文件 -->
      <div class="tile">
        <div class="label">{{ t('dash.assetRate') }} <span class="pulse" v-if="status.scan_in_progress"></span></div>
        <div class="value grad">{{ pct(assetPct) }}</div>
        <div class="tile-bar"><div class="tile-fill" :style="barStyle(assetPct)" /></div>
        <div class="foot">{{ assetFoot }}</div>
      </div>
      <!-- 文件完成度：单个文件（Live Photo 的视频、RAW 等各算一个）维度 -->
      <div class="tile">
        <div class="label">{{ t('dash.resourceRate') }}</div>
        <div class="value">{{ pct(resourcePct) }}</div>
        <div class="tile-bar"><div class="tile-fill" :style="barStyle(resourcePct)" /></div>
        <div class="foot">{{ resourceFoot }}</div>
      </div>
      <!-- 已下载体积：分母为云端已知大小的总和；大小未知的文件如实注明不计入 -->
      <div class="tile">
        <div class="label">{{ t('dash.byteTitle') }}</div>
        <div class="value">
          {{ bytePair[0] }}
          <small v-if="expectedBytes > 0">/ {{ bytePair[1] }}</small>
        </div>
        <div class="tile-bar"><div class="tile-fill" :style="byteBarStyle" /></div>
        <div class="foot">{{ byteFoot }}</div>
      </div>
      <!-- 本地已有（未核验）：扫描期按文件名+大小匹配到、后台哈希核验尚未完成的文件。
           已计入上方两个完成度；核验完成或失败（转修复下载）后从此卡片退出。 -->
      <div class="tile" v-if="sizeMatchOnly > 0">
        <div class="label">{{ t('dash.localIndexed') }}</div>
        <div class="value">{{ sizeMatchOnly }}</div>
        <div class="foot">{{ t('dash.localIndexedFoot') }}</div>
      </div>
      <!-- 未匹配的本地文件：备份目录里没匹配到当前 iCloud 图库的文件（上次扫描时量出）。
           「图库外 / 目录总量」；目录比云端大的那部分只在这里可见。扫描过就常驻：
           隐藏的话无从判断功能是否生效（全部匹配时显示 0 B 并注明）。 -->
      <div class="tile" v-if="diskUsage && diskPair">
        <div class="label">{{ t('dash.diskTitle') }}</div>
        <div class="value">
          {{ diskPair[0] }}
          <small>/ {{ diskPair[1] }}</small>
        </div>
        <div class="foot">
          {{
            diskUsage.outside_files > 0
              ? t('dash.diskFoot', { n: diskUsage.files, m: diskUsage.outside_files })
              : t('dash.diskFootAll', { n: diskUsage.files })
          }}
        </div>
      </div>
    </div>

    <DashboardOverview :status="status" />
    <h2 class="section">{{ t('dash.actions') }}</h2>
    <div class="actions">
      <!-- 扫描组：只读云端，产出不可变清单，绝不自动下载 -->
      <!-- 页面唯一 primary 是备份按钮；扫描为常规按钮 -->
      <button
        class="btn"
        type="button"
        :disabled="status.scan_in_progress"
        @click="action('/api/v1/scans', { account_id: selectedAccountId ?? undefined, mode: 'auto' }, 'dash.scanStarted')"
      >
        <Icon name="scan" :size="15" /> {{ status.scan_in_progress ? t('dash.scanningNow') : t('dash.scanNow') }}
      </button>
      <!-- 备份组：单按钮多状态（2026-12）。同一时刻只出现一个备份操作：
           暂停中且队列有任务（确有东西可恢复）→ 恢复备份；
           队列有活动（执行中/待执行/重试等待）→ 暂停备份；
           队列空闲 → 开始备份（生成差异计划）。开始后下一次轮询自动切为「暂停」。
           「恢复备份」要求队列有活动：备份设置保存后会自动暂停并清空计划，
           此时队列已空，恢复是无操作——改由「开始备份」重建计划（它会自动解除暂停）。
           ever_started 缺省（旧后端）时保持旧行为（仅按 paused 判断）。 -->
      <button
        v-if="status.sync_paused && status.sync_ever_started !== false && (syncRunning || status.sync_ever_started == null)"
        type="button" class="btn primary" @click="action('/api/v1/sync/resume')"
      >
        <Icon name="play" :size="15" /> {{ t('dash.resumeSync') }}
      </button>
      <button v-else-if="syncRunning" type="button" class="btn" @click="action('/api/v1/sync/pause')">
        <Icon name="pause" :size="15" /> {{ t('dash.pauseSync') }}
      </button>
      <button
        v-else
        type="button"
        class="btn primary"
        :disabled="syncStarting || startGate !== 'ready'"
        :title="startHint"
        @click="startSync(selectedAccountId)"
      >
        <Icon name="download" :size="15" :class="{ spin: syncStarting }" />
        {{ syncStarting ? t('dash.syncing') : t('dash.startSync') }}
      </button>
      <button
        type="button"
        class="btn"
        :disabled="!retryEnabled"
        :title="retryEnabled ? undefined : t('dash.retryNoneHint')"
        @click="action('/api/v1/tasks/retry-failed')"
      >
        <Icon name="retry" :size="15" /> {{ t('dash.retryAllFailed') }}
      </button>
      <button
        type="button"
        class="btn"
        :disabled="!reverifyEnabled"
        :title="reverifyEnabled ? undefined : t('dash.reverifyNoneHint')"
        @click="action('/api/v1/verifications', {}, 'dash.verifyStarted')"
      >
        <Icon name="verify" :size="15" /> {{ t('dash.reverify') }}
      </button>
    </div>
    <!-- 备份完成：最新清单的文件已全部在本机。明确告知，并说明「开始备份」为何禁用
         （需先扫描出新文件）。中性玻璃底、不用成功色块——结论色只留给顶部判定徽章。 -->
    <div v-if="backupDone" class="banner backup-done" role="status">
      <Icon name="check" :size="20" />
      <div>
        <b>{{ backupHeadline }}</b>
        <p>
          {{ t('dash.backupDoneBody', { n: status.completion.denominators.resources }) }}
          {{ t('dash.backupDoneNext') }}
        </p>
      </div>
    </div>
    <div v-if="actionNotice" class="toast-ok">
      <Icon name="check" :size="13" /> {{ actionNotice }}
    </div>

    <!-- 操作区状态条：批次节流 / 失败任务 / 语义说明合并为一行（原三块各占一整行，
         信息密度低；说明文字降级为 hover 提示，失败重试内联为链接，不再重复按钮） -->
    <div
      v-if="pacingLine || (status.failed_tasks ?? 0) > 0 || (status.queue?.retry_wait ?? 0) > 0"
      class="ops-status"
    >
      <span v-if="pacingLine" class="ops-item">{{ pacingLine }}</span>
      <span v-if="(status.failed_tasks ?? 0) > 0" class="ops-item ops-bad">
        {{ t('dash.failedBanner', { n: status.failed_tasks ?? 0 }) }}
        <button class="ops-link" @click="action('/api/v1/tasks/retry-failed')">
          {{ t('dash.retryAllFailed') }}
        </button>
      </span>
      <span v-else-if="(status.queue?.retry_wait ?? 0) > 0" class="ops-item">
        {{ t('dash.retryingBanner', { n: status.queue?.retry_wait ?? 0 }) }}
      </span>
      <span class="ops-help" :title="t('dash.actionsHint')">
        <Icon name="info" :size="13" />
      </span>
    </div>

    <!-- 实时下载进度：正在下载 + 最近完成 + 最近失败（未知总大小时为流动条） -->
    <template v-if="(status.active_downloads?.length ?? 0) > 0 || (status.recent_downloads?.length ?? 0) > 0 || (status.recent_failures?.length ?? 0) > 0">
      <h2 class="section">{{ t('dash.activeDownloads') }}</h2>
      <div class="glass panel">
        <div v-for="d in status.active_downloads" :key="d.task_id" class="dl-row">
          <span class="dl-name" :title="d.file_path || d.file_name">{{ d.file_path || d.file_name }}</span>
          <div class="dl-bar" :class="{ indeterminate: !d.total_bytes }">
            <div
              class="dl-fill"
              :style="{ width: d.total_bytes ? Math.min(100, (d.bytes_written / d.total_bytes) * 100).toFixed(1) + '%' : '' }"
            />
          </div>
          <span class="dl-bytes">
            {{ dlPercent(d) }} · {{ fmtBytes(d.bytes_written) }}<template v-if="d.total_bytes"> / {{ fmtBytes(d.total_bytes) }}</template>
          </span>
        </div>
        <div v-for="r in status.recent_downloads ?? []" :key="'r' + r.task_id" class="dl-row done">
          <span class="dl-name" :title="r.file_path || r.file_name">{{ r.file_path || r.file_name }}</span>
          <span class="dl-done-mark"><Icon name="check" :size="12" /> {{ t('dash.done') }}</span>
          <span class="dl-bytes">{{ fmtBytes(r.bytes_written) }}</span>
        </div>
        <div v-for="f in status.recent_failures ?? []" :key="'f' + f.task_id" class="dl-row failed-row">
          <span class="dl-name" :title="f.error_message || f.file_name">{{ f.file_name }}</span>
          <span class="dl-fail-reason" :title="f.error_message">{{ f.error_message || f.error_code }}</span>
          <span class="dl-fail-mark"><Icon name="x" :size="12" /> {{ f.state === 'FAILED' ? t('dash.failed') : t('dash.retrying') }}</span>
        </div>
      </div>
    </template>

    <!-- 扫描实时进度：扫描中逐账号可见（页数/观察计数/云端计数），不再只有"扫描中" -->
    <template v-if="status.scan_in_progress && (status.scan_progress?.length ?? 0) > 0">
      <h2 class="section">{{ t('scan.progressTitle') }}</h2>
      <div class="glass panel">
        <div
          v-for="p in status.scan_progress"
          :key="p.account_id"
          style="display: flex; align-items: center; gap: 0.8rem; padding: 0.4rem 0; flex-wrap: wrap; font-size: 0.88rem"
        >
          <span style="min-width: 10rem">{{ accountLabel(p, t) }}</span>
          <span class="state-badge run">{{ t(`scan.phase.${p.phase}`) }}</span>
          <span style="margin-left: auto; color: var(--text-dim)">
            {{ t('scan.pagesDone', { n: p.pages_done }) }}
            · {{ t('scan.observedN', { n: p.observed_unique }) }}
            <span
              class="hint-icon"
              :title="t('scan.itemsHint')"
              aria-label="items"
              role="img"
            >
              <Icon name="info" :size="13" />
            </span>
            <template v-if="p.expected_total != null">
              · {{ t('scan.expectedN', { n: p.expected_total }) }}
            </template>
            <template v-if="p.problem_count > 0">
              · <span style="color: var(--warn)">{{ t('scan.problemsN', { n: p.problem_count }) }}</span>
            </template>
          </span>
        </div>
      </div>
      <!-- 扫描详情与日志：默认直接展开在仪表盘内，不再跳转到 /scans；
           active：扫描进行中 → 日志 HTTP 拉取用短间隔（多账号下仅凭日志尾部判断会提前降速） -->
      <ScanDetailsPanel :active="true" />
    </template>

    <!-- 多账号：逐账号进度（单账号聚合口径已足够，不重复展示） -->
    <template v-if="(status.accounts?.length ?? 0) > 1">
      <h2 class="section">{{ t('dash.accounts') }}</h2>
      <div class="glass panel">
        <div
          v-for="acc in status.accounts"
          :key="acc.account_id"
          :style="{
            display: 'flex',
            alignItems: 'center',
            gap: '0.8rem',
            padding: '0.45rem 0',
            flexWrap: 'wrap',
            opacity: selectedAccountId != null && acc.account_id !== selectedAccountId ? 0.45 : 1,
          }"
        >
          <span style="font-size: 0.9rem; min-width: 10rem">{{ accountLabel(acc, t) }}</span>
          <span class="state-badge" :class="acc.completion.complete ? 'ok' : ''">
            {{ verdict(acc).label }}
          </span>
          <span style="margin-left: auto; font-size: 0.85rem">
            {{ acc.completion.asset_rate === null ? '—' : (acc.completion.asset_rate * 100).toFixed(1) + '%' }}
            <span style="color: var(--text-dim)">· {{ acc.completion.denominators.resources }}</span>
          </span>
        </div>
      </div>
    </template>
  </template>

  <!-- 扫描 / 备份完成 toast：固定右下，8s 自动消失；点击任意处不阻断（轻量只读） -->
  <div v-if="scanToast" class="scan-toast" role="status">
    <pre>{{ scanToast }}</pre>
  </div>
  <div v-if="backupToast" class="scan-toast" role="status">
    <pre>{{ backupToast }}</pre>
  </div>
</template>

<style>
button.verdict-chip { border:0; cursor:pointer; font-family:inherit; padding:.25rem .65rem; }
.verdict-chip.run { color:var(--run); background:var(--run-bg); }
.verdict-chip.bad { color:var(--bad); background:var(--bad-bg); }
.verdict-chip.neutral { color:var(--text); background:var(--track); }
.dashboard-dialog { margin:auto; width:min(580px,94vw); max-height:82vh; overflow:auto; background:var(--wallpaper); color:var(--text); padding:22px; font-size:14px; line-height:1.6; }
.dashboard-dialog::backdrop { background:#13193155; backdrop-filter:blur(4px); }
.dashboard-dialog header { display:flex; align-items:center; justify-content:space-between; gap:10px; margin-bottom:14px; }
.dashboard-dialog p+p { margin-top:8px; }
@media(max-width:490px){ button.verdict-chip { display:block; margin:8px 0; } }
</style>
