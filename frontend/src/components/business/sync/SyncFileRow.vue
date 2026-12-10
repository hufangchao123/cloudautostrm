<script setup lang="ts">
import { computed } from 'vue'
import {
  displayFilePath,
  fileProgressPercent,
  formatElapsed,
  formatSize,
  formatSpeed,
  isActiveSyncStatus,
  statusColorClass,
  statusLabel,
  transferModeMeta,
  type SyncFileEvent,
} from '@/lib/syncFile'

const props = defineProps<{ ev: SyncFileEvent }>()

const active = computed(() => isActiveSyncStatus(props.ev.status))
const percent = computed(() => fileProgressPercent(props.ev))
const modeMeta = computed(() => transferModeMeta(props.ev.transfer_mode, props.ev.action, props.ev.status))
const shownPath = computed(() => displayFilePath(props.ev))
const speedText = computed(() => formatSpeed(props.ev.speed_bps))
const elapsedText = computed(() => formatElapsed(props.ev.elapsed_s))

const sizeText = computed(() => {
  const total = Number(props.ev.size || 0)
  const done = Number(props.ev.done_bytes || 0)
  if (active.value && total > 0) {
    return `${formatSize(Math.min(done, total))} / ${formatSize(total)}`
  }
  if (active.value && done > 0) {
    return formatSize(done)
  }
  if (total > 0) return formatSize(total)
  return '-'
})

const hasDetailRow = computed(() => {
  return (
    active.value ||
    Boolean(props.ev.message) ||
    Boolean(speedText.value) ||
    Boolean(elapsedText.value) ||
    Boolean(props.ev.stage_label)
  )
})
</script>

<template>
  <div
    class="border-b border-[hsl(var(--border)/0.55)] px-4 py-2.5 text-xs transition-colors hover:bg-[hsl(var(--accent)/0.25)]"
    :class="active ? 'bg-sky-500/[0.045]' : ''"
  >
    <!-- Row 1: status + mode badge + rel_path + size -->
    <div class="flex flex-wrap items-center gap-2 sm:flex-nowrap">
      <div class="flex shrink-0 items-center gap-1.5">
        <span
          class="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-semibold"
          :class="statusColorClass(ev.status)"
        >
          <span v-if="active" class="h-1.5 w-1.5 animate-pulse rounded-full bg-current" />
          {{ statusLabel(ev.status) }}
        </span>
        <span
          class="inline-flex items-center rounded border px-1.5 py-0.5 text-[10px] font-medium"
          :class="modeMeta.className"
        >
          {{ modeMeta.label }}
        </span>
        <span
          v-if="ev.stage_label && active"
          class="inline-flex items-center rounded border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.55)] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]"
        >
          {{ ev.stage_label }}
        </span>
      </div>

      <span
        class="min-w-0 flex-1 basis-[180px] truncate font-medium text-[hsl(var(--foreground))]"
        :title="ev.path"
      >
        {{ shownPath || ev.path }}
      </span>

      <span class="shrink-0 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
        {{ sizeText }}
      </span>
    </div>

    <!-- Row 2: progress bar / speed / elapsed / message -->
    <div v-if="hasDetailRow" class="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px]">
      <template v-if="active">
        <div class="flex min-w-[140px] flex-1 items-center gap-2">
          <div class="h-1.5 flex-1 overflow-hidden rounded-full bg-[hsl(var(--muted))]">
            <div
              v-if="percent !== null"
              class="h-full rounded-full bg-gradient-to-r from-[hsl(var(--primary))] to-sky-500 transition-all duration-300"
              :style="{ width: `${percent}%` }"
            />
            <div
              v-else
              class="h-full w-1/3 animate-pulse rounded-full bg-sky-500/75"
            />
          </div>
          <span class="w-11 shrink-0 text-right font-mono font-medium text-sky-700 dark:text-sky-300">
            {{ percent !== null ? `${percent.toFixed(1)}%` : '预检' }}
          </span>
        </div>
        <div class="flex flex-wrap items-center gap-x-2.5 gap-y-0.5 text-[hsl(var(--muted-foreground))]">
          <span v-if="speedText" class="font-mono text-emerald-600 dark:text-emerald-400">{{ speedText }}</span>
          <span v-if="elapsedText" class="font-mono">{{ elapsedText }}</span>
          <span v-if="ev.message" class="max-w-[260px] truncate" :title="ev.message">{{ ev.message }}</span>
        </div>
      </template>

      <template v-else>
        <span
          class="min-w-0 flex-1 truncate"
          :class="String(ev.status || '').toLowerCase() === 'failed' ? 'text-rose-600 dark:text-rose-400' : 'text-[hsl(var(--muted-foreground))]'"
          :title="ev.message || ev.ts || ''"
        >
          {{ ev.message || ev.stage_label || '-' }}
        </span>
        <div class="flex shrink-0 items-center gap-2 font-mono text-[10px] text-[hsl(var(--muted-foreground))]">
          <span v-if="speedText && String(ev.status || '').toLowerCase() !== 'skipped'">{{ speedText }}</span>
          <span v-if="elapsedText">{{ elapsedText }}</span>
        </div>
      </template>
    </div>
  </div>
</template>
