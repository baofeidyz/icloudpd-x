<script setup lang="ts">
// 备份照片版本（photo_size，按账号设置）：对齐上游 icloudpd docker 的 PHOTO_SIZE。
// original 恒纳管（备份完整性必需，UI 锁定勾选）；adjusted/alternative 可选。
import { ref, onMounted } from 'vue'
import { api } from '../api'
import { useI18n } from '../i18n'

const { t } = useI18n()

const props = defineProps<{ accountId: number }>()

const sizes = ref<Record<string, boolean>>({
  original: true,
  adjusted: true,
  alternative: true,
  medium: false,
  thumb: false,
  live_photo: true,
})
const busy = ref(false)
const error = ref('')
// 最近一次从后端加载/保存成功的集合，用于 changed() 判断是否有未保存修改
const loadedKeys = ref(new Set(Object.keys(sizes.value).filter(k => sizes.value[k])))

const KEYS = ['original', 'adjusted', 'alternative', 'medium', 'thumb', 'live_photo'] as const

function applySet(set: Set<string>) {
  sizes.value = {
    original: true, // 恒纳管，不可取消
    adjusted: set.has('adjusted'),
    alternative: set.has('alternative'),
    medium: set.has('medium'),
    thumb: set.has('thumb'),
    live_photo: set.has('live_photo'),
  }
  loadedKeys.value = new Set(KEYS.filter((k) => sizes.value[k]))
}

// 是否有未保存的修改（供父级合并保存后的提示语区分「需重扫 / 仅布局」）
function changed(): boolean {
  const now = new Set(KEYS.filter((k) => sizes.value[k]))
  if (now.size !== loadedKeys.value.size) return true
  for (const k of now) if (!loadedKeys.value.has(k)) return true
  return false
}

// GET /api/v1/photo-size 返回该账号生效集合；未配置 → 后端回默认
async function load() {
  error.value = ''
  try {
    const r = await api.get<{ sizes: string[] }>(`/api/v1/photo-size?account_id=${props.accountId}`)
    applySet(new Set(Array.isArray(r.sizes) ? r.sizes : []))
  } catch {
    /* 读取失败按默认展示，保存时后端兜底 */
  }
}

// 保存由父级（CloudAuthView 的合并保存 saveAll）触发，本组件不再提供独立保存按钮
async function save() {
  busy.value = true
  error.value = ''
  try {
    const value = KEYS.filter((k) => sizes.value[k])
    const r = await api.put<{ sizes: string[] }>('/api/v1/photo-size', {
      account_id: props.accountId,
      sizes: value,
    })
    applySet(new Set(r.sizes ?? value))
  } catch (e: any) {
    error.value = e.message || t('photoSize.saveFailed')
  } finally {
    busy.value = false
  }
}

defineExpose({ load, save, changed, error })

onMounted(load)
</script>

<template>
  <div class="photo-size">
    <div class="ps-head">{{ t('photoSize.title') }}</div>
    <div class="ps-options">
      <label class="ps-item locked" :title="t('photoSize.hint')">
        <input v-model="sizes.original" type="checkbox" disabled />
        <span>{{ t('photoSize.original') }}</span>
      </label>
      <label class="ps-item">
        <input v-model="sizes.adjusted" type="checkbox" />
        <span>{{ t('photoSize.adjusted') }}</span>
      </label>
      <label class="ps-item">
        <input v-model="sizes.alternative" type="checkbox" />
        <span>{{ t('photoSize.alternative') }}</span>
      </label>
      <label class="ps-item">
        <input v-model="sizes.live_photo" type="checkbox" />
        <span>{{ t('photoSize.livePhoto') }}</span>
      </label>
      <label class="ps-item">
        <input v-model="sizes.medium" type="checkbox" />
        <span>{{ t('photoSize.medium') }}</span>
      </label>
      <label class="ps-item">
        <input v-model="sizes.thumb" type="checkbox" />
        <span>{{ t('photoSize.thumb') }}</span>
      </label>
    </div>
    <div class="ps-foot">
      <span class="ps-hint">{{ t('photoSize.hint') }}</span>
    </div>
    <div v-if="error" class="error-box" style="margin-top: 0.4rem">{{ error }}</div>
  </div>
</template>

<style scoped>
.ps-head { font-size: 0.76rem; font-weight: 600; color: var(--text-dim); }
.ps-options { display: flex; flex-wrap: wrap; gap: 0.35rem; margin: 0.45rem 0; }
.ps-item {
  display: inline-flex; align-items: center; gap: 0.35rem;
  padding: 0.28rem 0.7rem; border-radius: 999px;
  border: 1px solid var(--glass-border);
  font-size: 0.78rem; color: var(--text); cursor: pointer; user-select: none;
}
.ps-item.locked { cursor: default; opacity: 0.85; }
.ps-item input[type='checkbox'] {
  width: 13px; height: 13px; margin: 0;
  accent-color: var(--accent); cursor: pointer; flex: none;
}
.ps-item.locked input[type='checkbox'] { cursor: not-allowed; }
.ps-foot {
  display: flex; flex-wrap: wrap; align-items: center; justify-content: flex-end;
  gap: 0.6rem;
}
.ps-hint {
  flex: 1; min-width: 12rem;
  font-size: 0.74rem; color: var(--text-dim); line-height: 1.5;
}
</style>
