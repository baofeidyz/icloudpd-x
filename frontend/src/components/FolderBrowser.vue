<script setup lang="ts">
// 服务端目录浏览器：自托管环境的"目录选择框"（浏览器无法弹系统级选择框拿服务器路径）
// 支持在浏览过程中新建子目录、重命名子目录（走 /api/v1/fs/mkdir 与 /api/v1/fs/rename）。
// 注意：外层必须 Teleport 到 body——.glass 的 backdrop-filter 会让 fixed 定位以面板为包含块，
// 遮罩就只剩面板那一块了。
import { onMounted, ref } from 'vue'
import { api } from '../api'
import { useI18n } from '../i18n'
import { useTheme } from '../theme'
import Icon from './Icon.vue'

const { t } = useI18n()
const { theme } = useTheme()
const emit = defineEmits<{ (e: 'selected', path: string): void; (e: 'close'): void }>()

interface Entry {
  name: string
  path: string
}
const current = ref('')
const parent = ref<string | null>(null)
const entries = ref<Entry[]>([])
const loading = ref(false)
const error = ref('')

// 面包屑：把当前路径拆成可点击的层级段（点任意一段直达该层）
interface Crumb {
  name: string
  path: string
}
const crumbs = ref<Crumb[]>([])

function buildCrumbs(path: string): void {
  const parts = path.split('/').filter((p) => p.length > 0)
  const list: Crumb[] = [{ name: '/', path: '/' }]
  let acc = ''
  for (const part of parts) {
    acc += `/${part}`
    list.push({ name: part, path: acc })
  }
  crumbs.value = list
}

async function load(path?: string) {
  loading.value = true
  error.value = ''
  try {
    const r = await api.get<{ path: string; parent: string | null; entries: Entry[] }>(
      `/api/v1/fs/browse${path ? `?path=${encodeURIComponent(path)}` : ''}`,
    )
    current.value = r.path
    parent.value = r.parent
    entries.value = r.entries
    buildCrumbs(r.path)
  } catch (e: any) {
    error.value = e.message
  } finally {
    loading.value = false
  }
}

// ---- 新建文件夹（行内输入，插在列表最上方）----
const creating = ref(false)
const newName = ref('')
const busy = ref(false)

function startCreate(): void {
  renamingPath.value = null
  creating.value = true
  newName.value = ''
}
function cancelCreate(): void {
  creating.value = false
  newName.value = ''
}
async function confirmCreate(): Promise<void> {
  const name = newName.value.trim()
  if (!name) {
    error.value = t('layout.nameRequired')
    return
  }
  busy.value = true
  try {
    await api.post('/api/v1/fs/mkdir', { path: current.value, name })
    creating.value = false
    newName.value = ''
    await load(current.value)
  } catch (e: any) {
    error.value = e.message
  } finally {
    busy.value = false
  }
}

// ---- 重命名（行内编辑）----
const renamingPath = ref<string | null>(null)
const renameValue = ref('')

function startRename(e: Entry): void {
  creating.value = false
  renamingPath.value = e.path
  renameValue.value = e.name
}
function cancelRename(): void {
  renamingPath.value = null
  renameValue.value = ''
}
async function confirmRename(): Promise<void> {
  const name = renameValue.value.trim()
  if (!name) {
    error.value = t('layout.nameRequired')
    return
  }
  busy.value = true
  try {
    await api.put('/api/v1/fs/rename', { path: renamingPath.value, name })
    cancelRename()
    await load(current.value)
  } catch (e: any) {
    error.value = e.message
  } finally {
    busy.value = false
  }
}

// 行内输入框自动聚焦
const vFocus = { mounted: (el: HTMLInputElement) => el.focus() }

onMounted(() => void load())
</script>

<template>
  <Teleport to="body">
    <div class="browser-overlay" @click.self="emit('close')">
      <div class="browser-modal glass" :class="{ 'theme-dark': theme === 'dark' }">
        <h3>{{ t('layout.browseTitle') }}</h3>
        <div class="browser-toolbar">
          <div class="browser-path">
            <button
              v-for="(c, i) in crumbs"
              :key="c.path"
              class="crumb"
              :title="c.path"
              @click="load(c.path)"
            >
              {{ i === 0 ? '/' : c.name }}<span v-if="i < crumbs.length - 1" class="crumb-sep">/</span>
            </button>
          </div>
          <button class="btn browser-new" :disabled="busy" @click="creating ? cancelCreate() : startCreate()">
            <Icon :name="creating ? 'x' : 'plus'" :size="14" />
            <span>{{ creating ? t('layout.cancel') : t('layout.newFolder') }}</span>
          </button>
        </div>
        <div class="browser-list">
          <div v-if="creating" class="browser-row editing">
            <Icon name="folder" :size="15" />
            <input
              v-focus
              v-model="newName"
              class="inline-input"
              :placeholder="t('layout.namePlaceholder')"
              :disabled="busy"
              @keyup.enter="confirmCreate"
              @keyup.escape="cancelCreate"
            />
            <button class="row-action ok" :disabled="busy" :title="t('layout.choose')" @click="confirmCreate">
              <Icon name="check" :size="14" />
            </button>
          </div>
          <button v-if="parent && !creating" class="browser-row" @click="load(parent)">
            <Icon name="migrate" :size="15" /> <span>..</span>
          </button>
          <template v-for="e in entries" :key="e.path">
            <div v-if="renamingPath === e.path" class="browser-row editing">
              <Icon name="folder" :size="15" />
              <input
                v-focus
                v-model="renameValue"
                class="inline-input"
                :placeholder="t('layout.namePlaceholder')"
                :disabled="busy"
                @keyup.enter="confirmRename"
                @keyup.escape="cancelRename"
              />
              <button class="row-action ok" :disabled="busy" :title="t('layout.choose')" @click="confirmRename">
                <Icon name="check" :size="14" />
              </button>
              <button class="row-action" :title="t('layout.cancel')" @click="cancelRename">
                <Icon name="x" :size="14" />
              </button>
            </div>
            <button v-else class="browser-row" @click="load(e.path)">
              <Icon name="folder" :size="15" /> <span>{{ e.name }}</span>
              <span
                class="row-action rename"
                :title="t('layout.rename')"
                @click.stop="startRename(e)"
              >
                <Icon name="pencil" :size="13" />
              </span>
            </button>
          </template>
          <div v-if="!loading && !creating && entries.length === 0" class="notice" style="margin: 0.3rem 0">
            {{ t('layout.empty') }}
          </div>
          <div v-if="loading" class="notice" style="margin: 0.3rem 0">{{ t('scope.loading') }}</div>
          <div v-if="error" class="error-box" style="margin-top: 0.4rem">{{ error }}</div>
        </div>
        <div class="browser-footer">
          <button class="btn" @click="emit('close')">{{ t('layout.cancel') }}</button>
          <button class="btn primary" @click="emit('selected', current); emit('close')">
            {{ t('layout.choose') }}
          </button>
        </div>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.browser-overlay {
  position: fixed; inset: 0; z-index: 90;
  background: rgba(15, 20, 35, 0.22);
  display: flex; align-items: center; justify-content: center;
}
.browser-modal {
  width: min(34rem, 92vw); max-height: 70vh;
  display: flex; flex-direction: column;
  border-radius: 1.1rem; padding: 1rem 1.1rem;
  /* .glass 的 --glass 只有 55%/8% 不透明度，浮在遮罩上会跟背景糊住；
     弹窗用近实体的表面色，玻璃模糊边框保留 */
  background: rgba(250, 250, 253, 0.92);
}
.browser-modal.theme-dark {
  background: rgba(24, 27, 40, 0.92);
}
.browser-toolbar {
  display: flex; align-items: flex-start; gap: 0.6rem;
}
.browser-path {
  flex: 1; min-width: 0;
  font-size: 0.76rem;
  word-break: break-all; margin: 0.3rem 0 0.6rem;
  line-height: 1.7;
}
.browser-new {
  flex-shrink: 0;
  display: inline-flex; align-items: center; gap: 0.3rem;
  padding: 0.25rem 0.6rem; font-size: 0.76rem;
  margin-top: 0.15rem;
}
.crumb {
  background: none; border: none; padding: 0;
  font-size: 0.76rem; color: var(--accent); cursor: pointer;
}
.crumb:hover { text-decoration: underline; }
.crumb-sep { color: var(--text-dim); margin: 0 0.15rem; }
.browser-list {
  overflow-y: auto; min-height: 8rem;
  display: flex; flex-direction: column; gap: 0.2rem;
}
.browser-row {
  display: flex; align-items: center; gap: 0.5rem;
  padding: 0.4rem 0.6rem; border-radius: 0.6rem;
  background: var(--track); border: none; cursor: pointer;
  font-size: 0.84rem; text-align: left; color: var(--text);
}
.browser-row:hover { filter: brightness(1.06); }
.browser-row.editing { cursor: default; }
.browser-row > span:first-of-type { flex: 1; min-width: 0; word-break: break-all; }
.row-action {
  flex-shrink: 0;
  display: inline-flex; align-items: center; justify-content: center;
  width: 1.5rem; height: 1.5rem; border-radius: 0.45rem;
  background: none; border: none; cursor: pointer;
  color: var(--text-dim);
}
.row-action:hover { color: var(--text); background: var(--glass-press); }
.row-action.ok:hover { color: var(--accent); }
/* 重命名入口：默认隐藏，悬停行时浮现，避免列表视觉噪音 */
.row-action.rename {
  opacity: 0; transition: opacity 0.15s ease;
}
.browser-row:hover .row-action.rename { opacity: 1; }
.inline-input {
  flex: 1; min-width: 0;
  background: var(--track); border: 1px solid var(--glass-border);
  border-radius: 0.5rem; padding: 0.2rem 0.5rem;
  font-size: 0.8rem; color: var(--text);
}
.inline-input:focus { outline: none; border-color: var(--accent); }
.browser-footer {
  display: flex; justify-content: flex-end; gap: 0.6rem; margin-top: 0.8rem;
}
</style>
