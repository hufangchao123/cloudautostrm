<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ChevronDown, ChevronRight, Clock } from 'lucide-vue-next'
import { Input } from '@/components/ui/input'

export interface CronPresetOption {
  label: string
  value: string
}

const DEFAULT_PRESETS: CronPresetOption[] = [
  { label: '每 30 分钟', value: '*/30 * * * *' },
  { label: '每小时', value: '0 * * * *' },
  { label: '每 2 小时', value: '0 */2 * * *' },
  { label: '每 4 小时', value: '0 */4 * * *' },
  { label: '每 6 小时', value: '0 */6 * * *' },
  { label: '每 12 小时', value: '0 */12 * * *' },
  { label: '每天 03:00', value: '0 3 * * *' },
  { label: '每天 04:00', value: '0 4 * * *' },
  { label: '每周日 04:00', value: '0 4 * * 0' },
]

const props = withDefaults(
  defineProps<{
    modelValue: string
    disabled?: boolean
    presets?: CronPresetOption[]
    placeholder?: string
    compact?: boolean
  }>(),
  {
    disabled: false,
    presets: undefined,
    placeholder: '0 */6 * * *',
    compact: false,
  },
)

const emit = defineEmits<{
  (e: 'update:modelValue', value: string): void
}>()

const presetList = computed(() => (props.presets && props.presets.length ? props.presets : DEFAULT_PRESETS))
const normalized = computed(() => String(props.modelValue || '').trim().replace(/\s+/g, ' '))
const isPresetMatched = computed(() => presetList.value.some((p) => p.value === normalized.value))
const customOpen = ref(!isPresetMatched.value && Boolean(normalized.value))

watch(
  () => props.modelValue,
  () => {
    if (normalized.value && !isPresetMatched.value) {
      customOpen.value = true
    }
  },
)

const WEEKDAY_NAMES: Record<string, string> = {
  '0': '周日',
  '1': '周一',
  '2': '周二',
  '3': '周三',
  '4': '周四',
  '5': '周五',
  '6': '周六',
  '7': '周日',
  sun: '周日',
  mon: '周一',
  tue: '周二',
  wed: '周三',
  thu: '周四',
  fri: '周五',
  sat: '周六',
}

function pad2(v: string): string {
  const n = Number(v)
  return Number.isFinite(n) && n >= 0 && n <= 59 ? String(n).padStart(2, '0') : v
}

function formatWeekdays(field: string): string {
  const parts = field.split(',').map((part) => {
    const k = part.trim().toLowerCase()
    return WEEKDAY_NAMES[k] || `周${part}`
  })
  return parts.join('、')
}

function describeCronHuman(expr: string): { ok: boolean; text: string } {
  const clean = String(expr || '').trim().replace(/\s+/g, ' ')
  if (!clean) {
    return { ok: false, text: '尚未设置定时周期，请点击下方快捷预设或填写自定义表达式' }
  }
  const fields = clean.split(' ')
  if (fields.length !== 5) {
    return { ok: false, text: '格式不正确：请输入 5 段定时表达式（分 时 日 月 周），例如 0 */6 * * *' }
  }
  const [min, hour, dom, month, dow] = fields
  const validPart = /^(\*|\*\/\d+|\d+(?:-\d+)?(?:\/\d+)?(?:,\d+(?:-\d+)?(?:\/\d+)?)*|[a-zA-Z]{3}(?:,[a-zA-Z]{3})*)$/
  if (!fields.every((f) => validPart.test(f))) {
    return { ok: false, text: '表达式包含无效字符，请检查 5 段数字与符号（* / , -）' }
  }

  // 每 N 分钟
  if (min.startsWith('*/') && hour === '*' && dom === '*' && month === '*' && dow === '*') {
    const step = Number(min.slice(2))
    if (step > 0) return { ok: true, text: `每隔 ${step} 分钟自动执行一次` }
  }
  // 每小时
  if (/^\d+$/.test(min) && hour === '*' && dom === '*' && month === '*' && dow === '*') {
    return { ok: true, text: Number(min) === 0 ? '每小时整点自动执行一次' : `每小时第 ${min} 分自动执行一次` }
  }
  // 每 N 小时
  if (/^\d+$/.test(min) && hour.startsWith('*/') && dom === '*' && month === '*' && dow === '*') {
    const step = Number(hour.slice(2))
    if (step > 0) {
      return {
        ok: true,
        text: Number(min) === 0 ? `每隔 ${step} 小时整点自动执行一次` : `每隔 ${step} 小时的第 ${min} 分执行一次`,
      }
    }
  }
  // 每天 / 每周 / 每月固定时间
  if (/^\d+$/.test(min) && /^\d+$/.test(hour)) {
    const hhmm = `${pad2(hour)}:${pad2(min)}`
    if (dom === '*' && month === '*' && dow === '*') {
      return { ok: true, text: `每天 ${hhmm} 自动执行一次` }
    }
    if (dom === '*' && month === '*' && dow !== '*') {
      return { ok: true, text: `每${formatWeekdays(dow)} ${hhmm} 自动执行一次` }
    }
    if (/^\d+$/.test(dom) && month === '*' && dow === '*') {
      return { ok: true, text: `每月 ${dom} 日 ${hhmm} 自动执行一次` }
    }
  }
  // 每天多个整点（如 0 3,15 * * *）
  if (/^\d+$/.test(min) && /^(\d+,)+\d+$/.test(hour) && dom === '*' && month === '*' && dow === '*') {
    const times = hour.split(',').map((h) => `${pad2(h)}:${pad2(min)}`).join('、')
    return { ok: true, text: `每天 ${times} 自动执行` }
  }

  return {
    ok: true,
    text: `自定义周期（分:${min} / 时:${hour} / 日:${dom} / 月:${month} / 周:${dow}）`,
  }
}

const preview = computed(() => describeCronHuman(normalized.value))

function selectPreset(val: string) {
  if (props.disabled) return
  emit('update:modelValue', val)
}

function handleInput(val: string | number) {
  emit('update:modelValue', String(val ?? ''))
}
</script>

<template>
  <div class="space-y-2">
    <!-- 常用快捷预设 -->
    <div class="flex flex-wrap items-center gap-1.5">
      <button
        v-for="preset in presetList"
        :key="preset.value"
        type="button"
        class="rounded-full border px-2.5 py-1 text-[11px] font-medium transition cursor-pointer disabled:cursor-not-allowed disabled:opacity-50"
        :class="
          normalized === preset.value
            ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.14)] text-[hsl(var(--primary))]'
            : 'border-[hsl(var(--border))] bg-[hsl(var(--background))] text-[hsl(var(--muted-foreground))] hover:border-[hsl(var(--primary)/0.6)] hover:text-[hsl(var(--foreground))]'
        "
        :disabled="disabled"
        @click="selectPreset(preset.value)"
      >
        {{ preset.label }}
      </button>
    </div>

    <!-- 中文人话解析预览 + 折叠自定义开关 -->
    <div
      class="flex flex-wrap items-center justify-between gap-2 rounded-xl border px-3 py-2 text-[11.5px]"
      :class="
        preview.ok
          ? 'border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.3)] text-[hsl(var(--foreground))]'
          : 'border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-300'
      "
    >
      <div class="flex items-center gap-1.5 min-w-0">
        <Clock class="h-3.5 w-3.5 shrink-0 text-[hsl(var(--primary))]" />
        <span class="truncate">{{ preview.text }}</span>
      </div>
      <button
        type="button"
        class="inline-flex shrink-0 items-center gap-0.5 text-[11px] font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
        @click="customOpen = !customOpen"
      >
        <ChevronDown v-if="customOpen" class="h-3.5 w-3.5" />
        <ChevronRight v-else class="h-3.5 w-3.5" />
        {{ customOpen ? '收起自定义' : '自定义 Cron' }}
      </button>
    </div>

    <!-- 折叠自定义 5 段 Cron 输入 -->
    <div v-if="customOpen" class="space-y-1">
      <Input
        :model-value="modelValue"
        :disabled="disabled"
        :placeholder="placeholder"
        class="font-mono text-xs"
        :class="compact ? 'h-8' : 'h-9'"
        @update:model-value="handleInput"
      />
      <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
        5 段格式：分钟(0-59) 小时(0-23) 日(1-31) 月(1-12) 星期(0-6，0=周日)。示例：<code>0 */6 * * *</code> 表示每 6 小时整点执行。
      </p>
    </div>
  </div>
</template>
