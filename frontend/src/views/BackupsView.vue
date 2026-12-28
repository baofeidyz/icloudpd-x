<script setup lang="ts">
import ActivityHistory from '../components/ActivityHistory.vue'
import { useI18n } from '../i18n'

const { t } = useI18n()
</script>

<template>
  <h1>{{ t('nav.backups') }}</h1>
  <ActivityHistory kind="backup" />
</template>
