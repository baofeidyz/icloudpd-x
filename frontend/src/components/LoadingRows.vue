<script setup lang="ts">
import { d } from '../dashboardText'
defineProps<{ grid?: boolean }>()
</script>

<template>
  <div role="status" :aria-label="d('loading')" :class="grid ? 'covers' : 'glass rows'">
    <div v-for="n in 6" :key="n" aria-hidden="true"><i /><i /><i /></div>
  </div>
</template>

<style scoped>
.covers { display: grid; grid-template-columns: repeat(auto-fill,minmax(min(100%,13rem),1fr)); gap: .85rem; }
.covers div::before { content: ''; grid-column: 1/-1; aspect-ratio: 4/3; background: var(--track); border-radius: 1rem; }
.rows div { min-height: var(--row-height); padding-inline: var(--row-inset); }
.rows div + div { border-top: 1px solid var(--track); }
.rows div, .covers div { display: grid; grid-template-columns: 2fr 1fr 1fr; align-items: center; gap: .7rem; }
i { width: 75%; height: .75rem; background: var(--track); border-radius: .4rem; }
div:nth-child(even) > i:first-child { width: 55%; }
@media (prefers-reduced-motion: no-preference) {
  i { animation: fade 1s ease-in-out infinite alternate; }
  @keyframes fade { to { opacity: .4; } }
}
</style>
