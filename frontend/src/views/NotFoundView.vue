<script setup lang="ts">
// 兜底路由：未知深链接不再渲染空白页（仅顶栏 + Dock）
import { useI18n } from '../i18n'

const { t } = useI18n()
</script>

<template>
  <h1>{{ t('notFound.title') }}</h1>
  <div class="notice" style="margin-top: 1rem">{{ t('notFound.body') }}</div>
  <div class="actions" style="margin-top: 1rem">
    <router-link to="/" class="btn primary">{{ t('notFound.back') }}</router-link>
  </div>
</template>
