<script setup lang="ts">
import BaseModal from '@/components/ui/BaseModal.vue'
import CronPresetInput from '@/components/ui/CronPresetInput.vue'
import { reactive, watch } from 'vue'
import { CalendarCheck, Save, X } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleSwitch } from '@/components/ui/toggle-switch'

const props = defineProps<{
  open: boolean
  canWrite: boolean
  enabled: boolean
  crontab: string
  timezone: string
  skipTransferred: boolean
  savingScheduler: boolean
  savingSkipTransferred: boolean
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'save-scheduler', payload: { enabled: boolean; crontab: string; timezone: string }): void
  (e: 'toggle-skip-transferred', nextVal: boolean): void
}>()

const draft = reactive({
  enabled: false,
  crontab: '',
  timezone: 'Asia/Shanghai',
})

watch(
  () => [props.open, props.enabled, props.crontab, props.timezone] as const,
  ([isOpen, enabled, crontab, timezone]) => {
    if (isOpen) {
      draft.enabled = enabled
      draft.crontab = crontab || ''
      draft.timezone = timezone || 'Asia/Shanghai'
    }
  },
  { immediate: true },
)

function handleSubmit() {
  emit('save-scheduler', {
    enabled: draft.enabled,
    crontab: draft.crontab.trim(),
    timezone: draft.timezone.trim() || 'Asia/Shanghai',
  })
}
</script>

<template>
  <BaseModal
      :open="Boolean(open)"
      hide-header
      width="max-w-lg"
      z-class="z-50"
      @close="emit('close')"
    >
        <!-- 顶栏 -->
        <div class="modal-header flex items-center justify-between gap-3 px-5 py-4 sm:px-6">
          <div class="flex min-w-0 items-center gap-3">
            <span class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-[hsl(var(--primary)/0.12)] text-[hsl(var(--primary))]">
              <CalendarCheck class="h-4.5 w-4.5" />
            </span>
            <div class="min-w-0">
              <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">全局调度与转存策略</h3>
              <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
                控制所有已启用追剧任务的自动巡检周期与去重行为
              </p>
            </div>
          </div>
          <button
            type="button"
            class="flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] cursor-pointer"
            aria-label="关闭"
            @click="emit('close')"
          >
            <X class="h-4 w-4" />
          </button>
        </div>

        <!-- 内容区 -->
        <div class="flex-1 overflow-y-auto px-5 py-4 sm:px-6 space-y-4">
          <div class="modal-inset rounded-2xl p-4 space-y-3.5">
            <div class="flex items-center justify-between gap-3">
              <div>
                <div class="text-sm font-medium text-[hsl(var(--foreground))]">启用定时调度</div>
                <p class="text-xs text-[hsl(var(--muted-foreground))]">
                  按 Crontab 周期自动巡检所有处于「启用」状态的追剧转存任务
                </p>
              </div>
              <ToggleSwitch v-model="draft.enabled" :disabled="!canWrite" />
            </div>

            <div class="space-y-3">
              <div class="space-y-1.5">
                <label class="block text-xs font-medium text-[hsl(var(--muted-foreground))]">巡检周期</label>
                <CronPresetInput v-model="draft.crontab" :disabled="!canWrite" placeholder="0 */6 * * *" compact />
              </div>
              <div class="space-y-1.5">
                <label class="block text-xs font-medium text-[hsl(var(--muted-foreground))]">时区</label>
                <Input
                  v-model="draft.timezone"
                  :disabled="!canWrite"
                  placeholder="Asia/Shanghai"
                  class="text-xs"
                />
              </div>
            </div>
          </div>

          <div class="modal-inset rounded-2xl p-4">
            <div class="flex items-center justify-between gap-3">
              <div>
                <div class="text-sm font-medium text-[hsl(var(--foreground))]">跳过已转存历史</div>
                <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
                  开启后，已成功记录过的集数即使被移走、整理改名或手动删除，也不会在下次巡检时被重复转存（即时生效）
                </p>
              </div>
              <ToggleSwitch
                :model-value="skipTransferred"
                :disabled="!canWrite || savingSkipTransferred"
                @update:model-value="(val: boolean) => emit('toggle-skip-transferred', val)"
              />
            </div>
          </div>
        </div>

        <!-- 底栏 -->
        <div class="modal-footer flex items-center justify-end gap-2 px-5 py-3.5 sm:px-6">
          <Button variant="outline" size="sm" class="rounded-full" @click="emit('close')">关闭</Button>
          <Button
            size="sm"
            class="rounded-full"
            :disabled="!canWrite || savingScheduler"
            @click="handleSubmit"
          >
            <Save class="mr-1.5 h-3.5 w-3.5" />
            {{ savingScheduler ? '保存中...' : '保存调度配置' }}
          </Button>
        </div>
      </BaseModal>
</template>
