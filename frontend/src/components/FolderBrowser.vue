<script setup lang="ts">
// 服务端目录浏览器：自托管环境的"目录选择框"（浏览器无法弹系统级选择框拿服务器路径）
// 支持在浏览过程中新建子目录、重命名子目录（走 /api/v1/fs/mkdir 与 /api/v1/fs/rename）。
// 用原生 <dialog>.showModal()：语义（role=dialog/aria-modal）、焦点圈定、Esc/返回手势关闭、
// 关闭后焦点回到触发按钮均由浏览器提供；本组件只负责命名、初始焦点与遮罩点击关闭。
import { nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { api } from '../api'
import { useI18n } from '../i18n'
import { useTheme } from '../theme'
import Icon from './Icon.vue'

const { t } = useI18n()
const { theme } = useTheme()
// returnFocusTo：打开本弹窗的按钮（浏览器会把焦点还给 showModal 时的焦点元素，
// 但 Safari 点击按钮不给焦点，这里显式兜底）
const props = defineProps<{ returnFocusTo?: HTMLElement | null }>()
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
  // 列表重建会让原焦点元素（如刚点进去的文件夹行）消失：确保焦点仍在弹窗内
  await nextTick()
  ensureFocus()
}

// ---- 弹窗生命周期 ----
const dlg = ref<HTMLDialogElement | null>(null)

function close(): void {
  // close() 后浏览器同步把焦点还给打开前的焦点元素，再派发 close 事件
  if (dlg.value?.open) dlg.value.close()
  else emit('close')
}

function onClose(): void {
  emit('close')
  // 焦点兜底：Safari 等不给点击按钮焦点的浏览器，关闭后焦点会落到 body
  const trigger = props.returnFocusTo
  if (trigger && document.activeElement !== trigger) trigger.focus()
}

// 遮罩点击关闭（保留原鼠标行为）。closedby="any" 是渐进增强，这里按指针位置判断：
// 按下与松开都在弹窗外才关闭，拖选文字到遮罩上松开不会误关
function isOutside(e: PointerEvent): boolean {
  const d = dlg.value
  if (!d) return false
  const r = d.getBoundingClientRect()
  return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom
}
let pressedOutside = false
function onPointerDown(e: PointerEvent): void {
  pressedOutside = isOutside(e)
}
function onPointerUp(e: PointerEvent): void {
  if (pressedOutside && isOutside(e)) close()
  pressedOutside = false
}

function ensureFocus(): void {
  const d = dlg.value
  if (!d || !d.open) return
  if (d.contains(document.activeElement) && document.activeElement !== d) return
  const target = d.querySelector<HTMLElement>('.browser-row, .browser-footer .btn')
  ;(target ?? d).focus()
}

// 行内编辑里的 Esc 只取消编辑，不关弹窗（keydown 阻止默认即不会产生 close request）
function cancelInlineEdit(): void {
  cancelCreate()
  cancelRename()
}

// ---- 新建文件夹（行内输入，插在列表最上方）----
const creating = ref(false)
const newName = ref('')
const busy = ref(false)

/** DOM 更新后把焦点移到对话框内匹配选择器的元素（行内编辑取消后焦点不至于掉到页面上）。 */
function focusInDialog(selector: string): void {
  void nextTick(() => {
    dlg.value?.querySelector<HTMLElement>(selector)?.focus()
  })
}

function startCreate(): void {
  renamingPath.value = null
  creating.value = true
  newName.value = ''
}
// 取消后焦点回到「新建文件夹」按钮（Esc 或点取消都会让获得焦点的输入框/按钮被移除）
function cancelCreate(): void {
  creating.value = false
  newName.value = ''
  focusInDialog('.browser-new')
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
// 取消后焦点回到该文件夹所在行（原实现会掉到页面上，键盘用户丢失位置）
function cancelRename(): void {
  const path = renamingPath.value
  renamingPath.value = null
  renameValue.value = ''
  if (path !== null) {
    focusInDialog(`.browser-entry[data-path="${CSS.escape(path)}"] .browser-row`)
  }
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

onMounted(async () => {
  if (!dlg.value) return
  if (typeof dlg.value.showModal === 'function') dlg.value.showModal()
  else dlg.value.setAttribute('open', '')
  await load()
})

onBeforeUnmount(() => {
  // 组件因父级 v-if 卸载（如切换账号）而弹窗仍开着：先关，让浏览器处理焦点
  if (dlg.value?.open) dlg.value.close()
})
</script>

<template>
  <Teleport to="body">
    <dialog
      ref="dlg"
      class="browser-modal glass"
      :class="{ 'theme-dark': theme === 'dark' }"
      aria-labelledby="fb-title"
      v-bind="{ closedby: 'any' }"
      @close="onClose"
      @pointerdown="onPointerDown"
      @pointerup="onPointerUp"
    >
      <h3 id="fb-title">{{ t('layout.browseTitle') }}</h3>
      <div class="browser-toolbar">
        <div class="browser-path">
          <button
            v-for="(c, i) in crumbs"
            :key="c.path"
            type="button"
            class="crumb"
            :title="c.path"
            @click="load(c.path)"
          >
            {{ i === 0 ? '/' : c.name }}<span v-if="i < crumbs.length - 1" class="crumb-sep">/</span>
          </button>
        </div>
        <button type="button" class="btn browser-new" :disabled="busy" @click="creating ? cancelCreate() : startCreate()">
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
            type="text"
            :placeholder="t('layout.namePlaceholder')"
            :aria-label="t('layout.newFolder')"
            :disabled="busy"
            @keydown.enter.prevent="confirmCreate"
            @keydown.escape.stop.prevent="cancelInlineEdit"
          />
          <button type="button" class="row-action ok" :disabled="busy" :title="t('layout.choose')" :aria-label="t('layout.choose')" @click="confirmCreate">
            <Icon name="check" :size="14" />
          </button>
          <button type="button" class="row-action" :title="t('layout.cancel')" :aria-label="t('layout.cancel')" @click="cancelCreate">
            <Icon name="x" :size="14" />
          </button>
        </div>
        <button v-if="parent && !creating" type="button" class="browser-row" @click="load(parent)">
          <Icon name="migrate" :size="15" /> <span>..</span>
        </button>
        <!-- 每行 = 「打开」按钮 + 独立的「重命名」按钮（不再嵌套在行按钮里，键盘可达） -->
        <template v-for="e in entries" :key="e.path">
          <div v-if="renamingPath === e.path" class="browser-row editing">
            <Icon name="folder" :size="15" />
            <input
              v-focus
              v-model="renameValue"
              class="inline-input"
              type="text"
              :placeholder="t('layout.namePlaceholder')"
              :aria-label="t('layout.rename')"
              :disabled="busy"
              @keydown.enter.prevent="confirmRename"
              @keydown.escape.stop.prevent="cancelInlineEdit"
            />
            <button type="button" class="row-action ok" :disabled="busy" :title="t('layout.choose')" :aria-label="t('layout.choose')" @click="confirmRename">
              <Icon name="check" :size="14" />
            </button>
            <button type="button" class="row-action" :title="t('layout.cancel')" :aria-label="t('layout.cancel')" @click="cancelRename">
              <Icon name="x" :size="14" />
            </button>
          </div>
          <div v-else class="browser-entry" :data-path="e.path">
            <button type="button" class="browser-row" :title="e.path" @click="load(e.path)">
              <Icon name="folder" :size="15" /> <span>{{ e.name }}</span>
            </button>
            <button
              type="button"
              class="row-action rename"
              :title="t('layout.rename')"
              :aria-label="`${t('layout.rename')} ${e.name}`"
              @click="startRename(e)"
            >
              <Icon name="pencil" :size="13" />
            </button>
          </div>
        </template>
        <div v-if="!loading && !creating && entries.length === 0" class="notice" style="margin: 0.3rem 0">
          {{ t('layout.empty') }}
        </div>
        <div v-if="loading" class="notice" style="margin: 0.3rem 0">{{ t('scope.loading') }}</div>
        <div v-if="error" class="error-box" style="margin-top: 0.4rem">{{ error }}</div>
      </div>
      <div class="browser-footer">
        <button type="button" class="btn" @click="close">{{ t('layout.cancel') }}</button>
        <button type="button" class="btn primary" @click="emit('selected', current); close()">
          {{ t('layout.choose') }}
        </button>
      </div>
    </dialog>
  </Teleport>
</template>

<style scoped>
/* 原生 <dialog>：仅在 open 时布局（无条件 display 会覆盖关闭态） */
dialog.browser-modal {
  width: min(34rem, 92vw); max-height: 70vh;
  /* 全局 `* { margin: 0 }` 会抹掉 UA 的 margin:auto 居中，弹窗会贴到左上角——这里显式恢复 */
  margin: auto;
  padding: 1rem 1.1rem;
  border-radius: 1.1rem;
  color: var(--text);
  /* .glass 的 --glass 只有 55%/8% 不透明度，浮在遮罩上会跟背景糊住；
     弹窗用近实体的表面色，玻璃模糊边框保留 */
  background: rgba(250, 250, 253, 0.92);
}
dialog.browser-modal.theme-dark {
  background: rgba(24, 27, 40, 0.92);
}
dialog.browser-modal[open] {
  display: flex; flex-direction: column;
}
/* 滚动不链到弹窗后面的页面（渐进增强；Safari 不支持时仍由 showModal 阻止交互） */
dialog.browser-modal:modal { overscroll-behavior: contain; }
dialog.browser-modal::backdrop {
  background: rgba(15, 20, 35, 0.22);
  overflow: hidden;
  overscroll-behavior: contain;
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
/* 行容器：「打开」按钮占满 + 独立「重命名」按钮 */
.browser-entry {
  display: flex; align-items: center; gap: 0.15rem;
  border-radius: 0.6rem;
}
.browser-entry .browser-row { flex: 1; min-width: 0; }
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
.row-action:hover, .row-action:focus-visible { color: var(--text); background: var(--glass-press); }
.row-action.ok:hover { color: var(--accent); }
/* 重命名入口：默认隐藏，悬停行或键盘焦点落在行内时浮现，避免列表视觉噪音 */
.row-action.rename {
  opacity: 0; transition: opacity 0.15s ease;
}
.browser-entry:hover .row-action.rename,
.browser-entry:focus-within .row-action.rename { opacity: 1; }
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
