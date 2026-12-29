<script setup lang="ts">
import { computed, ref, watch, onMounted } from 'vue'
import { api } from '../api'
import Icon from './Icon.vue'
import FolderBrowser from './FolderBrowser.vue'
import { useI18n } from '../i18n'
import { validateDirTemplate } from '../validation'

const { t } = useI18n()

const props = defineProps<{ accountId: number }>()

// ---------- 备份目录布局 ----------
interface LayoutConfig {
  personal_dir: string
  shared_dir: string
  dir_structure: 'flat' | 'year_month' | 'custom'
  dir_template: string
}
const config = ref<LayoutConfig>({
  personal_dir: '', // 未指定 = 存储根本身（加载后由后端回填实际路径）
  shared_dir: '',
  dir_structure: 'year_month', // 产品默认：按拍摄时间（年/月）落盘
  dir_template: '',
})
const root = ref('')
const error = ref('')
const browserTarget = ref<'personal' | 'shared' | null>(null)
// 打开目录弹窗的按钮：弹窗关闭后焦点还给它
const browserTrigger = ref<HTMLElement | null>(null)
// 加载完成时的快照：有未保存修改（changed()）供父级离开确认使用
const snapshot = ref(JSON.stringify(config.value))

// 自定义模板即时校验（规则与后端 normalize_dir_template 对齐）；提示在离开输入框后才出现，
// 避免边输入边报错；保存按钮在无效期间始终禁用
const templateTouched = ref(false)
const templateIssue = computed(() =>
  config.value.dir_structure === 'custom' ? validateDirTemplate(config.value.dir_template) : null,
)
const templateErrorKey = computed(() => (templateIssue.value ? `layout.tpl.${templateIssue.value}` : ''))
const invalid = computed(() => templateIssue.value !== null)
// 离开「自定义」时把模板恢复为加载值：界面上看不见的字段不该留下看不见的"未保存修改"
const loadedTemplate = ref('')
watch(
  () => config.value.dir_structure,
  (structure) => {
    if (structure !== 'custom') config.value.dir_template = loadedTemplate.value
  },
)

function onDirSelected(path: string) {
  if (browserTarget.value === 'personal') config.value.personal_dir = path
  if (browserTarget.value === 'shared') config.value.shared_dir = path
  browserTarget.value = null
}

async function load(accountId: number) {
  error.value = ''
  try {
    const r = await api.get<{
      personal_dir: string
      shared_dir: string
      dir_structure?: string
      dir_template?: string
      root_path: string
    }>(`/api/v1/storage-layout?account_id=${accountId}`)
    config.value = {
      personal_dir: r.personal_dir,
      shared_dir: r.shared_dir,
      // 非法/缺失值 → year_month（与后端 DEFAULT_DIR_STRUCTURE 一致）
      dir_structure:
        r.dir_structure === 'flat' || r.dir_structure === 'custom' ? r.dir_structure : 'year_month',
      dir_template: r.dir_template ?? '',
    }
    root.value = r.root_path
    loadedTemplate.value = config.value.dir_template
    snapshot.value = JSON.stringify(config.value)
  } catch (e: any) {
    error.value = e.message
  }
}

// 是否有未保存修改（供父级离开前确认）
function changed(): boolean {
  return JSON.stringify(config.value) !== snapshot.value
}

async function save() {
  error.value = ''
  try {
    const submitted = { ...config.value }
    const result = await api.put<{ sync_paused?: boolean }>('/api/v1/storage-layout', {
      account_id: props.accountId,
      ...submitted,
    })
    snapshot.value = JSON.stringify(submitted)
    loadedTemplate.value = submitted.dir_template
    return result
  } catch (e: any) {
    error.value = e.message
  }
}

defineExpose({ error, save, changed, invalid })

onMounted(() => {
  void load(props.accountId)
})
</script>

<template>
  <h4 class="sec-title">{{ t('layout.title') }}</h4>
  <div class="dir-rows">
    <div class="dir-row">
      <span class="dir-label">{{ t('layout.personal') }}</span>
      <code class="dir-path" :title="config.personal_dir">{{ config.personal_dir }}</code>
      <button
        type="button"
        class="btn"
        style="white-space: nowrap"
        @click="browserTarget = 'personal'; browserTrigger = $event.currentTarget as HTMLElement"
      >
        <Icon name="migrate" :size="14" /> {{ t('layout.browse') }}
      </button>
    </div>
    <div class="dir-row">
      <span class="dir-label">{{ t('layout.shared') }}</span>
      <code class="dir-path" :title="config.shared_dir">{{ config.shared_dir }}</code>
      <button
        type="button"
        class="btn"
        style="white-space: nowrap"
        @click="browserTarget = 'shared'; browserTrigger = $event.currentTarget as HTMLElement"
      >
        <Icon name="migrate" :size="14" /> {{ t('layout.browse') }}
      </button>
    </div>
  </div>

  <!-- 目录结构：平铺 / 按拍摄时间（年/月）/ 自定义模板 -->
  <div class="structure-row">
    <span class="dir-label" id="dir-structure-label">{{ t('layout.structure') }}</span>
    <div class="mode-seg" role="radiogroup" aria-labelledby="dir-structure-label">
      <label class="seg-item"><input v-model="config.dir_structure" type="radio" value="flat" /><span>{{ t('layout.structureFlat') }}</span></label>
      <label class="seg-item"><input v-model="config.dir_structure" type="radio" value="year_month" /><span>{{ t('layout.structureYearMonth') }}</span></label>
      <label class="seg-item"><input v-model="config.dir_structure" type="radio" value="custom" /><span>{{ t('layout.structureCustom') }}</span></label>
    </div>
  </div>
  <div v-if="config.dir_structure === 'custom'" class="dir-row template-row">
    <label class="dir-label" for="dir-template">{{ t('layout.templateLabel') }}</label>
    <input
      id="dir-template"
      v-model="config.dir_template"
      class="input template-input"
      type="text"
      spellcheck="false"
      :placeholder="t('layout.templatePlaceholder')"
      :aria-invalid="templateTouched && invalid"
      :aria-describedby="templateTouched && invalid ? 'dir-template-hint dir-template-error' : 'dir-template-hint'"
      @blur="templateTouched = true"
    />
  </div>
  <div v-if="templateTouched && invalid" id="dir-template-error" class="field-error">
    {{ t(templateErrorKey) }}
  </div>
  <div id="dir-template-hint" class="hint">{{ t('layout.structureHint') }}</div>

  <FolderBrowser
    v-if="browserTarget"
    :return-focus-to="browserTrigger"
    @selected="onDirSelected"
    @close="browserTarget = null"
  />
</template>

<style scoped>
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
.hint { font-size: 0.74rem; color: var(--text-dim); line-height: 1.5; margin: 0.25rem 0.4rem 0; }
/* 备份目录：label + 路径 + 按钮同一行，长路径截断（悬停看全） */
.dir-rows { display: flex; flex-direction: column; gap: 0.35rem; }
.dir-row {
  display: flex; align-items: center; gap: 0.7rem;
  padding: 0.3rem 0.4rem 0.3rem 0.6rem; border-radius: 0.7rem;
}
.dir-row:hover { background: var(--track); }
.dir-label { flex: none; min-width: 6.5rem; font-size: 0.8rem; }
.dir-path {
  flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  font-family: ui-monospace, 'SF Mono', Menlo, monospace;
  font-size: 0.74rem; color: var(--text-dim);
}
/* 目录结构行：label 与 pill 单行排布（复用 mode-seg 样式） */
.structure-row {
  display: flex; align-items: center; gap: 0.7rem;
  padding: 0.5rem 0.4rem 0.3rem 0.6rem;
}
.structure-row .mode-seg { margin-bottom: 0; }
/* 自定义模板输入：与目录行同款排布，等宽字体呼应路径展示 */
.template-input {
  flex: 1; min-width: 0; max-width: 24rem;
  font-family: ui-monospace, 'SF Mono', Menlo, monospace;
  font-size: 0.78rem; padding: 0.35rem 0.6rem;
}
</style>
