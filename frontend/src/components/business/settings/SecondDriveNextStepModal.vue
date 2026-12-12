<script setup lang="ts">
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import { ArrowRight, CheckCircle2, Copy, Database, FileCode2 } from 'lucide-vue-next'
import BaseModal from '@/components/ui/BaseModal.vue'
import { Button } from '@/components/ui/button'
import { useToast } from '@/composables/useToast'
import { copyToClipboard } from '@/lib/clipboard'
import type { SecondDriveIntentKind } from './SecondDriveIntentWizard.vue'

const props = defineProps<{
  open: boolean
  intent: SecondDriveIntentKind | null
  accountName: string
}>()

const emit = defineEmits<{
  close: []
}>()

const router = useRouter()
const { toast } = useToast()

const embyMountPath = computed(() => {
  const clean = String(props.accountName || '').trim() || '新网盘'
  return `/strm/${clean}/`
})

async function handleCopyPath() {
  const ok = await copyToClipboard(embyMountPath.value)
  if (ok) toast.success(`已复制 Emby 新增挂载路径：${embyMountPath.value}`)
  else toast.info(`请手动复制：${embyMountPath.value}`)
}

function goTarget(path: string) {
  emit('close')
  void router.push(path)
}
</script>

<template>
  <BaseModal
    :open="open"
    :title="intent === 'cross_cas_backup' ? '灾备盘已就绪 · 下一步开启 CAS 秒传' : '新主力盘已就绪 · 下一步接入媒体库'"
    subtitle="按刚才选择的新盘定位，为您准备好直达操作入口"
    size="md"
    @close="emit('close')"
  >
    <div v-if="intent === 'cross_cas_backup'" class="space-y-3.5 text-xs">
      <div class="flex items-start gap-2.5 rounded-xl border border-emerald-500/30 bg-emerald-500/[0.07] p-3">
        <CheckCircle2 class="mt-0.5 h-4 w-4 shrink-0 text-emerald-500" />
        <div class="space-y-1">
          <div class="font-semibold text-[hsl(var(--foreground))]">
            「{{ accountName }}」已作为跨盘灾备盘接入
          </div>
          <p class="leading-relaxed text-[hsl(var(--muted-foreground))]">
            无需在 Emby / 飞牛中额外挂载重复目录，前往开启 CAS 跨盘自动秒传后，主盘限速或不可用时将自动无感切换到该盘播放。
          </p>
        </div>
      </div>

      <div class="flex flex-wrap items-center justify-end gap-2 pt-1">
        <Button variant="outline" size="sm" @click="emit('close')">稍后再说</Button>
        <Button size="sm" @click="goTarget('/settings?section=dl302&sub=cas')">
          <Database class="mr-1.5 h-3.5 w-3.5" />
          一键前往开启 CAS 跨盘备源
          <ArrowRight class="ml-1 h-3.5 w-3.5" />
        </Button>
      </div>
    </div>

    <div v-else class="space-y-3.5 text-xs">
      <div class="flex items-start gap-2.5 rounded-xl border border-emerald-500/30 bg-emerald-500/[0.07] p-3">
        <CheckCircle2 class="mt-0.5 h-4 w-4 shrink-0 text-emerald-500" />
        <div class="space-y-1">
          <div class="font-semibold text-[hsl(var(--foreground))]">
            「{{ accountName }}」已作为新主力盘接入
          </div>
          <p class="leading-relaxed text-[hsl(var(--muted-foreground))]">
            您可以立即为新盘生成 STRM，并在 Emby / 飞牛中新增挂载该账号的 STRM 目录（或直接挂载根 <code>/strm</code> 自动包含全部账号）。
          </p>
        </div>
      </div>

      <div class="flex items-center justify-between gap-2 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] px-3 py-2">
        <code class="truncate font-mono text-xs text-[hsl(var(--foreground))]">{{ embyMountPath }}</code>
        <Button size="sm" variant="outline" class="h-7 shrink-0 px-2.5 text-[11px]" @click="handleCopyPath">
          <Copy class="mr-1 h-3 w-3" />
          复制路径
        </Button>
      </div>

      <div class="flex flex-wrap items-center justify-end gap-2 pt-1">
        <Button variant="outline" size="sm" @click="emit('close')">稍后再说</Button>
        <Button size="sm" @click="goTarget('/drives/strm')">
          <FileCode2 class="mr-1.5 h-3.5 w-3.5" />
          立即为新盘生成 STRM
          <ArrowRight class="ml-1 h-3.5 w-3.5" />
        </Button>
      </div>
    </div>
  </BaseModal>
</template>
