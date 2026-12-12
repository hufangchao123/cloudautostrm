<script setup lang="ts">
import BaseModal from '@/components/ui/BaseModal.vue'
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { AlertTriangle, FileX2, Flame, Info, Loader2, ShieldAlert, Trash2, X } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import {
  executeRecordDelete,
  executeStorageDelete,
  previewRecordDelete,
  previewStorageDelete,
} from '@/api/organizeHub'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'
import type {
  ThoroughDeleteExecuteResult,
  ThoroughDeleteMode,
  ThoroughDeletePreviewResult,
} from '@/types/organizeHub'

export interface ThoroughDeleteTarget {
  kind: 'records' | 'files'
  record_ids?: string[]
  source_key?: string
  files?: Array<{ path: string; name?: string; fid?: string; is_dir?: boolean }>
  title?: string
}

const props = defineProps<{
  open: boolean
  target: ThoroughDeleteTarget | null
}>()

const emit = defineEmits<{
  (e: 'update:open', val: boolean): void
  (e: 'deleted', res: ThoroughDeleteExecuteResult): void
}>()

const { toast } = useToast()

const mode = ref<ThoroughDeleteMode>('record_only')
const pauseRelatedTasks = ref(true)
const confirmNonEmptyDir = ref(false)
const allowPermanentDelete = ref(false)
const loadingPreview = ref(false)
const executing = ref(false)
const preview = ref<ThoroughDeletePreviewResult | null>(null)

let previewReqSeq = 0
let previewController: AbortController | null = null

const isFilesMode = computed(() => props.target?.kind === 'files')
const isDestructiveMediaMode = computed(() => mode.value !== 'record_only')

const isBlockedByProtection = computed(() => isDestructiveMediaMode.value && Boolean(preview.value?.blocked_by_protection))
const isExceedsBatchLimit = computed(() => isDestructiveMediaMode.value && Boolean(preview.value?.exceeds_batch_limit))
const needsNonEmptyDirConfirm = computed(() => isDestructiveMediaMode.value && Boolean(preview.value?.has_non_empty_dir))
const needsPermanentConfirm = computed(() => isDestructiveMediaMode.value && Boolean(preview.value?.requires_permanent_confirm))
const showsSoftDeleteHint = computed(() => isDestructiveMediaMode.value && Boolean(preview.value?.will_soft_delete))

const submitDisabled = computed(() => {
  if (executing.value || loadingPreview.value || !preview.value) return true
  if (isBlockedByProtection.value || isExceedsBatchLimit.value) return true
  if (needsNonEmptyDirConfirm.value && !confirmNonEmptyDir.value) return true
  if (needsPermanentConfirm.value && !allowPermanentDelete.value) return true
  return false
})

function formatBytes(bytes?: number): string {
  const b = Number(bytes || 0)
  if (!Number.isFinite(b) || b <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let idx = 0
  let v = b
  while (v >= 1024 && idx < units.length - 1) {
    v /= 1024
    idx += 1
  }
  return `${v >= 100 || idx === 0 ? v.toFixed(0) : v.toFixed(1)} ${units[idx]}`
}

const modeOptions = computed(() =>
  isFilesMode.value
    ? [
        {
          value: 'record_only' as ThoroughDeleteMode,
          title: '仅清过期目录缓存（安全）',
          desc: '不删实际文件，仅移除本地目录缓存中的残留幽灵项。',
          tone: 'neutral',
          icon: FileX2,
        },
        {
          value: 'record_and_media' as ThoroughDeleteMode,
          title: '删云盘/本地媒体文件 + 清缓存',
          desc: '将所选文件移入网盘回收站（或删本地文件），同步清理对应 STRM 与目录缓存。',
          tone: 'amber',
          icon: Trash2,
        },
        {
          value: 'thorough' as ThoroughDeleteMode,
          title: '彻底清理防复活（媒体 + STRM/NFO + 暂停追剧）',
          desc: '连根清理媒体文件与本地 .strm/.nfo，并可同步暂停关联追剧任务防止自动重拉。',
          tone: 'red',
          icon: Flame,
        },
      ]
    : [
        {
          value: 'record_only' as ThoroughDeleteMode,
          title: '① 仅删整理记录（默认最安全）',
          desc: '只从整理历史列表中移除记录，不碰任何云盘/本地媒体文件与 STRM。',
          tone: 'neutral',
          icon: FileX2,
        },
        {
          value: 'record_and_media' as ThoroughDeleteMode,
          title: '② 删记录 + 网盘/本地媒体文件',
          desc: '移除记录并把对应云盘文件移入回收站（或删本地文件），同步清理 STRM 与目录缓存。',
          tone: 'amber',
          icon: Trash2,
        },
        {
          value: 'thorough' as ThoroughDeleteMode,
          title: '③ 彻底清理防复活（连根清除 + 暂停关联追剧）',
          desc: '同步清除记录、云盘/本地媒体文件、本地 .strm/.nfo，并可暂停关联追剧任务防复活。',
          tone: 'red',
          icon: Flame,
        },
      ],
)

function abortPendingPreview() {
  if (previewController) {
    previewController.abort()
    previewController = null
  }
}

async function loadPreview() {
  if (!props.open || !props.target) return
  abortPendingPreview()
  const seq = ++previewReqSeq
  const ctrl = new AbortController()
  previewController = ctrl
  loadingPreview.value = true
  confirmNonEmptyDir.value = false
  allowPermanentDelete.value = false
  try {
    const data =
      props.target.kind === 'records'
        ? await previewRecordDelete(
            { record_ids: props.target.record_ids || [], mode: mode.value },
            ctrl.signal,
          )
        : await previewStorageDelete(
            { source_key: props.target.source_key || '', items: props.target.files || [], mode: mode.value },
            ctrl.signal,
          )
    if (seq !== previewReqSeq) return
    preview.value = data
  } catch (err: unknown) {
    if (seq !== previewReqSeq || ctrl.signal.aborted) return
    const code = (err as { code?: string; name?: string })?.code || (err as { name?: string })?.name
    if (code === 'ERR_CANCELED' || code === 'AbortError' || code === 'CanceledError') return
    toast.error(extractErrorMessage(err, '预览删除影响范围失败'))
  } finally {
    if (seq === previewReqSeq) {
      loadingPreview.value = false
      previewController = null
    }
  }
}

watch(
  () => [props.open, props.target],
  ([isOpen]) => {
    if (!isOpen || !props.target) {
      abortPendingPreview()
      return
    }
    mode.value = props.target.kind === 'files' ? 'record_and_media' : 'record_only'
    pauseRelatedTasks.value = true
    confirmNonEmptyDir.value = false
    allowPermanentDelete.value = false
    preview.value = null
    void loadPreview()
  },
  { immediate: true },
)

watch(mode, () => {
  if (props.open && props.target) void loadPreview()
})

onBeforeUnmount(() => {
  abortPendingPreview()
})

async function handleExecute() {
  if (!props.target || submitDisabled.value) return
  executing.value = true
  try {
    const res =
      props.target.kind === 'records'
        ? await executeRecordDelete({
            record_ids: props.target.record_ids || [],
            mode: mode.value,
            pause_related_tasks: pauseRelatedTasks.value,
            allow_permanent_delete: allowPermanentDelete.value,
          })
        : await executeStorageDelete({
            source_key: props.target.source_key || '',
            items: props.target.files || [],
            mode: mode.value,
            pause_related_tasks: pauseRelatedTasks.value,
            allow_permanent_delete: allowPermanentDelete.value,
          })

    const parts = [
      res.deleted_records ? `记录 ${res.deleted_records}` : '',
      res.deleted_cloud ? `云盘 ${res.deleted_cloud}` : '',
      res.deleted_local ? `本地 ${res.deleted_local}` : '',
      res.deleted_strm ? `STRM ${res.deleted_strm}` : '',
      res.paused_tasks?.length ? `已暂停追剧 ${res.paused_tasks.length}` : '',
    ].filter(Boolean)

    if (res.ok) {
      toast.success(`清理完成：${parts.join(' · ') || '已处理'}`)
    } else {
      toast.info(`部分完成（有 ${res.errors.length} 条错误）`, { description: res.errors[0] })
    }
    emit('deleted', res)
    emit('update:open', false)
  } catch (err) {
    toast.error(extractErrorMessage(err, '执行清理失败'))
  } finally {
    executing.value = false
  }
}

function close() {
  abortPendingPreview()
  emit('update:open', false)
}
</script>

<template>
  <BaseModal
      :open="Boolean(open && target)"
      hide-header
      width="max-w-xl"
      z-class="z-[85]"
      @close="close"
    >
      <template v-if="open && target">
        <div class="flex items-center justify-between gap-2 border-b border-[hsl(var(--border))] px-5 py-3.5">
          <div class="flex items-center gap-2">
            <ShieldAlert class="h-4 w-4 text-rose-500" />
            <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">
              选择清理档位{{ target.title ? ` · ${target.title}` : '' }}
            </h3>
          </div>
          <button
            type="button"
            class="rounded-full p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer"
            @click="close"
          >
            <X class="h-4 w-4" />
          </button>
        </div>

        <div class="max-h-[70dvh] overflow-y-auto p-5 space-y-3.5">
          <!-- 三档单选卡片 -->
          <div class="space-y-2">
            <button
              v-for="opt in modeOptions"
              :key="opt.value"
              type="button"
              class="flex w-full items-start gap-3 rounded-xl border p-3 text-left transition cursor-pointer"
              :class="
                mode === opt.value
                  ? opt.tone === 'red'
                    ? 'border-rose-500 bg-rose-500/10 ring-1 ring-rose-500/40'
                    : opt.tone === 'amber'
                      ? 'border-amber-500 bg-amber-500/10 ring-1 ring-amber-500/40'
                      : 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.08)] ring-1 ring-[hsl(var(--primary)/0.35)]'
                  : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] hover:bg-[hsl(var(--muted)/0.5)]'
              "
              @click="mode = opt.value"
            >
              <component
                :is="opt.icon"
                class="mt-0.5 h-4 w-4 shrink-0"
                :class="opt.tone === 'red' ? 'text-rose-500' : opt.tone === 'amber' ? 'text-amber-500' : 'text-[hsl(var(--muted-foreground))]'"
              />
              <div class="min-w-0 flex-1">
                <div class="text-xs font-semibold text-[hsl(var(--foreground))]">{{ opt.title }}</div>
                <p class="mt-0.5 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">{{ opt.desc }}</p>
              </div>
            </button>
          </div>

          <!-- 影响范围实时预览 -->
          <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] p-3 text-xs space-y-2.5">
            <div class="flex items-center justify-between">
              <span class="font-semibold text-[hsl(var(--foreground))]">影响范围预览</span>
              <Loader2 v-if="loadingPreview" class="h-3.5 w-3.5 animate-spin text-[hsl(var(--primary))]" />
            </div>
            <template v-if="preview">
              <div class="grid grid-cols-2 gap-2 sm:grid-cols-4 text-[11px]">
                <div class="rounded-lg bg-[hsl(var(--card))] p-2">
                  <div class="text-[hsl(var(--muted-foreground))]">选中条目</div>
                  <div class="mt-0.5 font-semibold">{{ preview.record_count }}</div>
                </div>
                <div class="rounded-lg bg-[hsl(var(--card))] p-2">
                  <div class="text-[hsl(var(--muted-foreground))]">云盘媒体</div>
                  <div class="mt-0.5 font-semibold">{{ mode === 'record_only' ? 0 : preview.cloud_file_count }}</div>
                </div>
                <div class="rounded-lg bg-[hsl(var(--card))] p-2">
                  <div class="text-[hsl(var(--muted-foreground))]">本地媒体</div>
                  <div class="mt-0.5 font-semibold">{{ mode === 'record_only' ? 0 : preview.local_file_count }}</div>
                </div>
                <div class="rounded-lg bg-[hsl(var(--card))] p-2">
                  <div class="text-[hsl(var(--muted-foreground))]">本地 STRM</div>
                  <div class="mt-0.5 font-semibold">{{ mode === 'record_only' ? 0 : preview.strm_file_count }}</div>
                </div>
              </div>

              <!-- 递归目录影响统计 -->
              <div
                v-if="isDestructiveMediaMode && ((preview.dir_count || 0) > 0 || (preview.recursive_total_bytes || 0) > 0)"
                class="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-[hsl(var(--card))] px-2.5 py-2 text-[11px] text-[hsl(var(--muted-foreground))]"
              >
                <span>
                  涉及文件夹 <strong class="text-[hsl(var(--foreground))]">{{ preview.dir_count || 0 }}</strong> 个 ·
                  预计影响文件 <strong class="text-[hsl(var(--foreground))]">{{ preview.recursive_file_count || 0 }}</strong> 个
                </span>
                <span>
                  总体积 <strong class="text-[hsl(var(--foreground))]">{{ formatBytes(preview.recursive_total_bytes) }}</strong>
                </span>
              </div>

              <!-- 受保护目录红色阻断 -->
              <div
                v-if="isBlockedByProtection"
                data-testid="delete-protection-blocked"
                class="rounded-lg border border-rose-500/40 bg-rose-500/12 p-2.5 text-[11.5px] text-rose-700 dark:text-rose-300 space-y-1"
              >
                <div class="flex items-center gap-1.5 font-semibold">
                  <ShieldAlert class="h-4 w-4 shrink-0" />
                  <span>安全拦截：选中项命中受保护目录或其上级目录，禁止执行删除</span>
                </div>
                <ul class="list-disc pl-5 space-y-0.5 text-[11px]">
                  <li v-for="(c, idx) in preview.protected_conflicts || []" :key="idx">
                    {{ c.path }} → 受保护根「{{ c.protected_root }}」（{{ c.reason }}）
                  </li>
                </ul>
              </div>

              <!-- 超过单批上限阻断 -->
              <div
                v-if="isExceedsBatchLimit"
                data-testid="delete-batch-limit-blocked"
                class="flex items-start gap-2 rounded-lg border border-rose-500/40 bg-rose-500/10 p-2.5 text-[11.5px] text-rose-700 dark:text-rose-300"
              >
                <AlertTriangle class="mt-0.5 h-4 w-4 shrink-0" />
                <span>单次最多删除 {{ preview.max_batch || 50 }} 项（当前已选 {{ preview.record_count }} 项），请分批勾选后再执行。</span>
              </div>

              <!-- 软删除隔离区友好提示（如天翼云盘） -->
              <div
                v-if="showsSoftDeleteHint && !isBlockedByProtection"
                data-testid="delete-soft-recycle-hint"
                class="flex items-start gap-2 rounded-lg border border-sky-500/35 bg-sky-500/10 p-2.5 text-[11.5px] text-sky-700 dark:text-sky-300"
              >
                <Info class="mt-0.5 h-4 w-4 shrink-0" />
                <span>将移入云盘 /_回收 目录保留 30 天（可随时在回收站一键还原），不会直接不可恢复物理删除。</span>
              </div>

              <!-- 含非空文件夹二次确认 -->
              <div
                v-if="needsNonEmptyDirConfirm && !isBlockedByProtection && !isExceedsBatchLimit"
                data-testid="delete-non-empty-dir-confirm"
                class="rounded-lg border border-amber-500/35 bg-amber-500/10 p-2.5"
              >
                <label class="flex items-start gap-2 cursor-pointer">
                  <input v-model="confirmNonEmptyDir" type="checkbox" class="mt-0.5 h-3.5 w-3.5 accent-amber-500" />
                  <span class="flex items-center gap-1 text-[11.5px] font-medium text-amber-800 dark:text-amber-300">
                    <AlertTriangle class="h-3.5 w-3.5 shrink-0" />
                    我已核对文件夹内共 {{ preview.recursive_file_count || 0 }} 个文件（{{ formatBytes(preview.recursive_total_bytes) }}），确认递归删除
                  </span>
                </label>
              </div>

              <!-- 无回收站网盘（迅雷/光鸭）不可恢复物理删除确认 -->
              <div
                v-if="needsPermanentConfirm && !isBlockedByProtection && !isExceedsBatchLimit"
                data-testid="delete-permanent-confirm"
                class="rounded-lg border border-rose-500/40 bg-rose-500/12 p-2.5"
              >
                <label class="flex items-start gap-2 cursor-pointer">
                  <input v-model="allowPermanentDelete" type="checkbox" class="mt-0.5 h-3.5 w-3.5 accent-rose-600" />
                  <span class="text-[11.5px] font-semibold text-rose-700 dark:text-rose-300">
                    我已明确知悉：所选网盘不支持安全回收站，本次操作将直接物理彻底删除且无法恢复
                  </span>
                </label>
              </div>

              <div v-if="mode === 'thorough' && preview.related_tasks.length" class="rounded-lg border border-rose-500/30 bg-rose-500/8 p-2.5 space-y-1.5">
                <label class="flex items-start gap-2 cursor-pointer">
                  <input v-model="pauseRelatedTasks" type="checkbox" class="mt-0.5 h-3.5 w-3.5 accent-rose-500" />
                  <span class="text-[11.5px] font-medium text-rose-700 dark:text-rose-300">
                    同时自动暂停关联的 {{ preview.related_tasks.length }} 个追剧任务（防止下次定时巡检重新转存复活）
                  </span>
                </label>
                <div class="flex flex-wrap gap-1 pl-5">
                  <span
                    v-for="t in preview.related_tasks"
                    :key="t.id"
                    class="rounded-full bg-[hsl(var(--card))] px-2 py-0.5 text-[10.5px] text-[hsl(var(--foreground))]"
                  >
                    #{{ t.id }} {{ t.taskname }} ({{ t.enabled ? '运行中' : '已暂停' }})
                  </span>
                </div>
              </div>

              <div v-for="(w, i) in preview.warnings" :key="i" class="flex items-start gap-1.5 text-[11px] text-amber-700 dark:text-amber-300">
                <AlertTriangle class="mt-0.5 h-3.5 w-3.5 shrink-0" />
                <span>{{ w }}</span>
              </div>
            </template>
          </div>
        </div>

        <div class="flex items-center justify-end gap-2 border-t border-[hsl(var(--border))] px-5 py-3">
          <Button type="button" variant="outline" size="sm" @click="close">取消</Button>
          <Button
            type="button"
            size="sm"
            :variant="mode === 'thorough' || needsPermanentConfirm ? 'destructive' : 'default'"
            :disabled="submitDisabled"
            @click="handleExecute"
          >
            <Loader2 v-if="executing" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
            {{ mode === 'thorough' ? '确认彻底清理' : mode === 'record_and_media' ? '确认删除媒体' : '确认清理' }}
          </Button>
        </div>
      </template>
    </BaseModal>
</template>
