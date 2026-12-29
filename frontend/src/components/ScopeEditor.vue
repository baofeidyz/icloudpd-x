<script setup lang="ts">
import { ref, onMounted } from 'vue'
import { api } from '../api'
import { useI18n } from '../i18n'
import { sharedLibraryId, sharedLibraryLabel } from '../accountStore'

const { t } = useI18n()

const props = defineProps<{ accountId: number }>()
// loading 生命周期同步给父组件：范围加载期间隐藏布局区 + 底部操作条（与拆分前行为一致）
const emit = defineEmits<{ (e: 'loading-change', loading: boolean): void }>()

// ---------- 备份范围（按库 / 相簿勾选） ----------
interface ScopeOption {
  route: string
  label: string
  scope: string
  supported: boolean
  count?: number
  detail?: string
  support_status?: string
}
interface ScopeConfig {
  personal_mode: 'all' | 'albums' | 'none'
  personal_albums: string[]
  shared_libraries: string[]
}
const options = ref<ScopeOption[]>([])
const config = ref<ScopeConfig>({ personal_mode: 'all', personal_albums: [], shared_libraries: [] })
const loading = ref(false)
const error = ref('')
// 快照打开时的范围：保存后对比判断「范围是否变化」——
// 目录改动对新下载立即生效，只有范围变化才需要重新扫描
const snapshot = ref(JSON.stringify(config.value))

const changed = () => JSON.stringify(config.value) !== snapshot.value

async function load(accountId: number) {
  error.value = ''
  loading.value = true
  emit('loading-change', true)
  try {
    const r = await api.get<{ options: ScopeOption[]; current: ScopeConfig }>(
      `/api/v1/scope/options?account_id=${accountId}`,
    )
    options.value = r.options
    config.value = r.current
    snapshot.value = JSON.stringify(r.current)
  } catch (e: any) {
    error.value = e.message
  } finally {
    loading.value = false
    emit('loading-change', false)
  }
}

const albumOptions = () => options.value.filter((o) => o.route.startsWith('album:'))
const sharedLibOptions = () => options.value.filter((o) => o.route.startsWith('shared-lib:'))
// 枚举状态条目（route 不带冒号，不会混进 sharedLibOptions）：empty=确认没有 / 其他=枚举失败
const sharedEnumEntry = () =>
  options.value.find((o) => o.route === 'shared-libraries' && o.scope === 'shared_library')
const sharedEmptyMessage = () => {
  const entry = sharedEnumEntry()
  if (entry && entry.support_status !== 'empty') {
    return `${t('scope.sharedEnumFailed')}${entry.detail ? `（${entry.detail}）` : ''}`
  }
  return t('scope.noShared')
}

function albumChecked(path: string): boolean {
  return config.value.personal_albums.includes(path)
}
function setAlbumChecked(path: string, checked: boolean) {
  const list = config.value.personal_albums
  if (checked && !list.includes(path)) config.value.personal_albums = [...list, path]
  if (!checked) config.value.personal_albums = list.filter((p) => p !== path)
}
function sharedChecked(name: string): boolean {
  return config.value.shared_libraries.includes(name)
}
function setSharedChecked(name: string, checked: boolean) {
  const list = config.value.shared_libraries
  if (checked && !list.includes(name)) config.value.shared_libraries = [...list, name]
  if (!checked) config.value.shared_libraries = list.filter((p) => p !== name)
}

async function save() {
  if (
    config.value.personal_mode === 'none' &&
    sharedLibOptions().every((o) => !sharedChecked(o.route.split(':', 2)[1]))
  ) {
    error.value = t('scope.emptyScope')
    return
  }
  error.value = ''
  try {
    const submitted = { ...config.value }
    const result = await api.put<{ sync_paused?: boolean }>(`/api/v1/scope`, {
      account_id: props.accountId,
      ...submitted,
    })
    snapshot.value = JSON.stringify(submitted)
    return result
  } catch (e: any) {
    error.value = e.message
  }
}

defineExpose({ error, loading, changed, save })

onMounted(() => {
  void load(props.accountId)
})
</script>

<template>
  <div v-if="error" class="error-box">{{ error }}</div>
  <div v-if="loading" class="notice" style="margin: 0.4rem 0">{{ t('scope.loading') }}</div>
  <template v-else>
    <!-- 个人/共享左右分栏，窄屏回落单列，降低视觉噪音 -->
    <div class="scope-cols">
      <section class="scope-col">
        <h4 class="sec-title">{{ t('scope.personal') }}</h4>
        <div class="mode-seg">
          <label class="seg-item"><input v-model="config.personal_mode" type="radio" value="all" /><span>{{ t('scope.modeAll') }}</span></label>
          <label class="seg-item"><input v-model="config.personal_mode" type="radio" value="albums" /><span>{{ t('scope.modeAlbums') }}</span></label>
          <label class="seg-item"><input v-model="config.personal_mode" type="radio" value="none" /><span>{{ t('scope.modeNone') }}</span></label>
        </div>
        <div v-if="config.personal_mode === 'albums'" class="scope-list">
          <label v-for="o in albumOptions()" :key="o.route" class="check-row" :class="{ dim: !o.supported }">
            <input
              type="checkbox"
              :checked="albumChecked(o.route.split(':', 2)[1])"
              :disabled="!o.supported"
              @change="setAlbumChecked(o.route.split(':', 2)[1], ($event.target as HTMLInputElement).checked)"
            />
            <span>{{ o.label }}<span v-if="o.count != null" class="count"> · {{ o.count }}</span></span>
          </label>
          <div v-if="albumOptions().length === 0" class="hint" style="margin: 0">{{ t('scope.noAlbums') }}</div>
        </div>
      </section>

      <section class="scope-col">
        <h4 class="sec-title">{{ t('scope.sharedLibs') }}</h4>
        <div class="scope-list">
          <label v-for="o in sharedLibOptions()" :key="o.route" class="check-row" :class="{ dim: !o.supported }">
            <input
              type="checkbox"
              :checked="sharedChecked(o.route.split(':', 2)[1])"
              :disabled="!o.supported"
              @change="setSharedChecked(o.route.split(':', 2)[1], ($event.target as HTMLInputElement).checked)"
            />
            <span :title="sharedLibraryId(o.label) ? o.label : undefined">{{ sharedLibraryLabel(o.label, t) }}<span v-if="o.count != null" class="count"> · {{ o.count }}</span></span>
          </label>
          <div v-if="sharedLibOptions().length === 0" class="hint" style="margin: 0">{{ t('scope.noShared') }}</div>
        </div>
        <div class="hint">{{ t('scope.sharedAlbumsUnsupported') }}</div>
      </section>
    </div>
  </template>
</template>

<style scoped>
/* 左右分栏：个人图库 | 共享图库，窄屏回落单列 */
.scope-cols {
  display: grid; grid-template-columns: 1fr 1fr; gap: 0.4rem 1.6rem;
}
@media (max-width: 860px) { .scope-cols { grid-template-columns: 1fr; } }
.scope-col { min-width: 0; }
.sec-title {
  font-size: 0.76rem; font-weight: 600; color: var(--text-dim);
  margin: 0 0 0.45rem;
}
/* 模式选择：行内 pill（不套 .option-row 的卡片框），选中态轻量高亮 */
.mode-seg {
  display: flex; flex-wrap: wrap; gap: 0.35rem; margin-bottom: 0.5rem;
}
.seg-item {
  display: inline-flex; align-items: center; gap: 0.35rem;
  padding: 0.28rem 0.7rem; border-radius: 999px;
  background: transparent; border: 1px solid var(--glass-border);
  font-size: 0.78rem; color: var(--text); cursor: pointer; user-select: none;
  transition: background 0.15s, border-color 0.15s;
}
.seg-item:hover { border-color: color-mix(in oklab, var(--accent) 40%, transparent); }
.seg-item:has(input:checked) {
  background: var(--run-bg); border-color: color-mix(in oklab, var(--accent) 55%, transparent);
}
.seg-item input[type='radio'] {
  width: 13px; height: 13px; margin: 0;
  accent-color: var(--accent); cursor: pointer; flex: none;
}
/* 勾选列表：紧凑无框行，缩进体现从属 */
.scope-list {
  display: flex; flex-direction: column; gap: 0.15rem;
  margin: 0 0 0.3rem 0.4rem; min-width: 0;
}
.check-row {
  display: flex; align-items: center; gap: 0.45rem;
  padding: 0.22rem 0.4rem; border-radius: 0.5rem;
  cursor: pointer; min-width: 0;
}
.check-row:hover { background: var(--track); }
.check-row.dim { opacity: 0.5; cursor: not-allowed; }
.check-row input[type='checkbox'] {
  width: 15px; height: 15px; margin: 0;
  accent-color: var(--accent); cursor: pointer; flex: none;
}
.check-row span {
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.check-row .count { color: var(--text-dim); flex: none; }
.hint { font-size: 0.74rem; color: var(--text-dim); line-height: 1.5; margin: 0.25rem 0.4rem 0; }
</style>
