<script setup lang="ts">
import { computed } from 'vue'
import { RouterLink } from 'vue-router'
import { fmtBytes } from '../bytes'
import { formatLocalTime } from '../format'
import { useI18n } from '../i18n'
import { d } from '../dashboardText'
import type { DashboardData } from '../dashboardStatus'
import { outstandingFiles } from '../statusRules'
import Icon from './Icon.vue'

const props = defineProps<{ status: DashboardData }>()
const { t, locale } = useI18n()
const dash = '—'
const number = (n?: number | null) => (n == null ? dash : n.toLocaleString(locale.value))
const duration = (start?: string, end?: string | null) => {
  if (!start || !end) return dash
  const seconds = Math.floor((Date.parse(end) - Date.parse(start)) / 1000)
  if (!Number.isFinite(seconds) || seconds < 0) return dash
  return [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
    .map((n) => String(n).padStart(2, '0'))
    .join(':')
}
type Kind = 'scan' | 'verify' | 'backup'
type Row = [string, string, string?]
const time = (label: string, iso?: string | null): Row => {
  const full = formatLocalTime(iso)
  return [label, full.slice(5, 16) || dash, full]
}
const groups = computed<{ kind: Kind; icon: string; rows: Row[] }[]>(() => {
  const s = props.status
  const a = s.activity
  const v = a?.verification
  const f = s.completion.factors
  const free = a?.free_bytes
  const known = s.completion.denominators.resources > 0
  const bytes = known ? f?.pending_bytes : undefined
  const after =
    free == null || bytes == null || f?.pending_unknown ? dash : free < bytes ? d('low') : fmtBytes(free - bytes)
  return [
    {
      kind: 'scan',
      icon: 'scan',
      rows: [
        time(d('lastScan'), s.last_scan_at),
        time(d('nextScan'), a?.schedule?.scan),
        [d('mode'), a?.mode ? t(a.mode === 'incremental' ? 'v.check.incremental' : 'v.check.fullScan') : dash],
        time(d('baseline'), a?.full_at),
        [d('duration'), duration(a?.scan_started, s.last_scan_at)],
        a?.changes != null ? [d('changes'), number(a.changes)] : [d('observed'), number(a?.observed)],
      ],
    },
    {
      kind: 'verify',
      icon: 'verify',
      rows: [
        time(d('lastVerify'), s.last_verification_at),
        time(d('nextVerify'), a?.schedule?.verify),
        [d('method'), v?.mode ? t('v.check.' + v.mode) : dash],
        [d('checked'), number(v?.checked)],
        [d('duration'), duration(v?.started_at, s.last_verification_at)],
        [
          d('result'),
          v?.issues == null ? dash : v.issues ? t('v.check.issues') + ' ' + number(v.issues) : d('clean'),
        ],
      ],
    },
    {
      kind: 'backup',
      icon: 'download',
      rows: [
        time(d('download'), a?.last_download),
        [d('pending'), known ? number(outstandingFiles(s)) : dash],
        [d('estimate'), bytes == null ? dash : (f?.pending_unknown ? '≥ ' : '') + fmtBytes(bytes)],
        [d('failed'), number(s.failed_tasks)],
        [d('free'), free == null ? dash : fmtBytes(free)],
        [d('after'), after],
      ],
    },
  ]
})
const indicators = computed(() => {
  const s = props.status
  const a = s.activity
  const online = a?.accounts && a.connected === a.accounts
  const factors = s.completion.factors
  const schedule = (key: 'scan' | 'verify') =>
    !a?.schedule ? d('inactive') : a.schedule[key] ? d('on') : d('off')
  return [
    {
      label: online ? d('online') : a?.accounts ? 'iCloud ' + a.connected + '/' + a.accounts : 'iCloud —',
      ok: online,
    },
    { label: d('auto') + ' ' + schedule('scan'), ok: a?.schedule?.scan },
    { label: d('periodic') + ' ' + schedule('verify'), ok: a?.schedule?.verify },
    {
      label: s.sync_paused
        ? d('paused')
        : s.active_downloads?.length
        ? d('downloading')
        : factors?.waiting_auth
        ? d('auth')
        : factors?.waiting_retry && factors.waiting_retry === s.active_tasks
        ? d('retry', factors.waiting_retry)
        : s.active_tasks
        ? d('queued')
        : d('idle'),
      ok: false,
    },
  ]
})

const destinations = { scan: '/scans', verify: '/verify#history', backup: '/backups' }
</script>

<template>
  <div class="overview glass">
    <div v-if="(status.activity?.accounts ?? 0) > 1" class="scope">{{ d('scope') }}</div>
    <div class="groups">
      <section v-for="g in groups" :key="g.kind">
        <h3>
          <i><Icon :name="g.icon" :size="18" /></i>{{ d(g.kind) }}
          <RouterLink
            class="history-link"
            :to="destinations[g.kind]"
            :aria-label="d(g.kind) + ' · ' + d('history')"
          >
            {{ d('history') }} ›
          </RouterLink>
        </h3>
        <dl>
          <div v-for="[label, value, full] in g.rows" :key="label">
            <dt>{{ label }}</dt>
            <dd>
              <time v-if="full" :title="full">{{ value }}</time
              ><template v-else>{{ value }}</template>
            </dd>
          </div>
        </dl>
      </section>
    </div>
    <div class="strip">
      <span v-for="item in indicators" :key="item.label" :class="{ on: item.ok }">{{ item.label }}</span>
    </div>
  </div>
</template>

<style scoped>
.overview {
  margin-top: 20px;
  border-radius: 22px;
}
.groups {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  padding: 22px 0;
}
.groups section {
  padding: 0 22px;
}
.groups section + section {
  border-left: 1px solid var(--track);
}
.groups h3 {
  display: flex;
  align-items: center;
  gap: 9px;
  font-size: 15px;
  flex-wrap: wrap;
  margin-bottom: 16px;
}
.groups i {
  display: grid;
  place-items: center;
  min-width: 31px;
  height: 31px;
  background: var(--run-bg);
  color: var(--accent);
  border-radius: 10px;
}
.groups section:nth-child(2) i {
  background: #9460ed18;
  color: #9460ed;
}
.groups section:last-child i {
  background: var(--ok-bg);
  color: var(--ok);
}
.history-link {
  margin-left: auto;
  text-decoration: none;
  text-align: right;
  background: none;
  border: 0;
  color: var(--accent);
  font: inherit;
  font-size: 13px;
  cursor: pointer;
  padding: 6px 0;
}
.history-link:hover {
  text-decoration: underline;
}
dl div,
.strip {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
dl div {
  font-size: 13px;
  margin-top: 12px;
}
dt {
  color: color-mix(in srgb, var(--text) 68%, transparent);
}
dd {
  font-weight: 550;
  font-variant-numeric: tabular-nums;
  text-align: right;
}
time {
  white-space: nowrap;
}
.scope {
  padding: 14px 22px 0;
  font-size: 12px;
  color: var(--text-dim);
}
.strip {
  border-top: 1px solid var(--track);
  padding: 15px 22px;
  font-size: 13px;
  flex-wrap: wrap;
}
.strip span:before {
  content: '';
  display: inline-block;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--text-dim);
  margin-right: 8px;
  vertical-align: 2px;
}
.strip .on:before {
  background: var(--ok);
}
.strip span:last-child:before {
  background: var(--accent);
}
@media (max-width: 800px) {
  .groups {
    grid-template-columns: 1fr;
    padding: 0 20px;
  }
  .groups section,
  .groups section + section {
    padding: 18px 0;
    border: 0;
  }
  .groups section + section {
    border-top: 1px solid var(--track);
  }
  .strip {
    display: grid;
    grid-template-columns: 1fr 1fr;
    padding: 16px;
    gap: 14px 4px;
    font-size: 12px;
  }
}
</style>
