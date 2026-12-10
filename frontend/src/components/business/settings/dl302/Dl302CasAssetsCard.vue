<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import axios from 'axios'
import { Database, RefreshCw, ShieldCheck, Trash2, AlertTriangle, Loader2, X } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import { http } from '@/api/http'
import { useToast } from '@/composables/useToast'
import { formatBytes } from '@/lib/capacity'
import { extractErrorMessage } from '@/lib/driveAuth'

interface CasAssetSummary {
  total_manifests: number
  multi_source_count: number
  single_source_count: number
  orphan_count: number
  remote_orphan_count?: number
  remote_orphan_bytes?: number
  coverage_ratio: number
  by_drive: Record<string, number>
  replica_by_drive: Record<string, number>
}

interface CasAssetItem {
  store_rel_path: string
  rel_path: string
  name: string
  size: number
  source_count: number
  active_source_count: number
  origin_drive: string
  drives: string[]
  replica_drives: string[]
  is_orphan: boolean
  orphan_reason: string
  updated_at: string | null
}

interface CasRemoteCandidate {
  replica_id: number
  origin_account_id: number
  replica_account_id: number
  replica_drive_type: string
  replica_fid: string
  replica_path: string
  file_size: number
  state: string
  reason: string
}

interface CasRemoteBlocked {
  replica_id: number
  account_id: number
  drive_type: string
  replica_path: string
  reason: string
}

interface CasCleanupResult {
  ok?: boolean
  dry_run?: boolean
  include_remote_replicas?: boolean
  orphan_count?: number
  deleted?: number
  paths?: string[]
  remote_candidate_count?: number
  remote_reclaimable_bytes?: number
  remote_candidates?: CasRemoteCandidate[]
  remote_deleted?: number
  remote_reclaimed_bytes?: number
  remote_blocked?: CasRemoteBlocked[]
  remote_errors?: string[]
  message?: string
}

const props = defineProps<{ canWrite: boolean }>()
const { toast } = useToast()

const loading = ref(false)
const cleaning = ref(false)
const previewingCleanup = ref(false)
const cleanupModalOpen = ref(false)
const includeRemoteReplicas = ref(false)
const cleanupPreview = ref<CasCleanupResult | null>(null)
const filterMode = ref<'all' | 'multi' | 'single' | 'orphan'>('all')
const query = ref('')
const summary = ref<CasAssetSummary | null>(null)
const items = ref<CasAssetItem[]>([])

let loadReqSeq = 0
let loadAbortController: AbortController | null = null
let cleanupReqSeq = 0
let cleanupAbortController: AbortController | null = null
let isUnmounted = false

function isRequestCanceled(err: unknown): boolean {
  if (axios.isCancel(err)) return true
  const e = err as { code?: string; name?: string } | null
  return e?.code === 'ERR_CANCELED' || e?.name === 'AbortError' || e?.name === 'CanceledError'
}

const coveragePct = computed(() => {
  const ratio = Number(summary.value?.coverage_ratio || 0)
  return `${(ratio * 100).toFixed(1)}%`
})

const totalOrphanCount = computed(
  () => (summary.value?.orphan_count || 0) + (summary.value?.remote_orphan_count || 0),
)

const canConfirmCleanup = computed(
  () =>
    !cleaning.value &&
    !previewingCleanup.value &&
    cleanupPreview.value !== null &&
    Boolean(cleanupPreview.value.include_remote_replicas) === includeRemoteReplicas.value,
)

const replicaDriveEntries = computed(() =>
  Object.entries(summary.value?.replica_by_drive || {}).sort((a, b) => b[1] - a[1]),
)

async function loadAssets() {
  const seq = ++loadReqSeq
  loadAbortController?.abort()
  const controller = new AbortController()
  loadAbortController = controller
  loading.value = true
  try {
    const { data } = await http.get<{ summary: CasAssetSummary; items: CasAssetItem[] }>('/dl302/cas/assets', {
      params: { filter_mode: filterMode.value, q: query.value.trim() || undefined, limit: 80 },
      signal: controller.signal,
    })
    if (isUnmounted || seq !== loadReqSeq) return
    summary.value = data.summary
    items.value = data.items || []
  } catch (err) {
    if (isRequestCanceled(err) || isUnmounted || seq !== loadReqSeq) return
    toast.error(extractErrorMessage(err, '加载 CAS 灾备资产失败'))
  } finally {
    if (!isUnmounted && seq === loadReqSeq) {
      loading.value = false
      if (loadAbortController === controller) {
        loadAbortController = null
      }
    }
  }
}

async function runCleanupPreview() {
  if (!props.canWrite) return
  const seq = ++cleanupReqSeq
  cleanupAbortController?.abort()
  const controller = new AbortController()
  cleanupAbortController = controller
  cleanupPreview.value = null
  previewingCleanup.value = true
  try {
    const { data } = await http.post<CasCleanupResult>(
      '/dl302/cas/assets/cleanup',
      {
        dry_run: true,
        include_remote_replicas: includeRemoteReplicas.value,
      },
      { signal: controller.signal },
    )
    if (isUnmounted || seq !== cleanupReqSeq) return
    cleanupPreview.value = data
  } catch (err) {
    if (isRequestCanceled(err) || isUnmounted || seq !== cleanupReqSeq) return
    toast.error(extractErrorMessage(err, '预览孤儿 CAS 清单失败'))
  } finally {
    if (!isUnmounted && seq === cleanupReqSeq) {
      previewingCleanup.value = false
      if (cleanupAbortController === controller) {
        cleanupAbortController = null
      }
    }
  }
}

function handleOpenCleanupModal() {
  if (!props.canWrite || cleaning.value) return
  const localCount = summary.value?.orphan_count || 0
  const remoteCount = summary.value?.remote_orphan_count || 0
  if (localCount + remoteCount <= 0) return
  includeRemoteReplicas.value = localCount === 0 && remoteCount > 0
  cleanupPreview.value = null
  cleanupModalOpen.value = true
  void runCleanupPreview()
}

function handleCloseCleanupModal() {
  if (cleaning.value) return
  cleanupAbortController?.abort()
  cleanupAbortController = null
  cleanupModalOpen.value = false
}

async function handleCleanupOrphans() {
  if (!props.canWrite || !canConfirmCleanup.value) return
  const seq = ++cleanupReqSeq
  cleanupAbortController?.abort()
  const controller = new AbortController()
  cleanupAbortController = controller
  cleaning.value = true
  try {
    const { data } = await http.post<CasCleanupResult>(
      '/dl302/cas/assets/cleanup',
      {
        dry_run: false,
        include_remote_replicas: includeRemoteReplicas.value,
      },
      { signal: controller.signal },
    )
    if (isUnmounted || seq !== cleanupReqSeq) return
    const remoteErrors = data.remote_errors || []
    if (remoteErrors.length > 0) {
      const baseMsg = data.message || `已清理 ${data.deleted || 0} 份本地清单 / ${data.remote_deleted || 0} 个远端副本`
      toast.error(`${baseMsg}（${remoteErrors.length} 个远端副本清理失败：${remoteErrors[0]}）`)
    } else {
      toast.success(data.message || `已清理 ${data.deleted || 0} 份孤儿清单`)
    }
    cleanupModalOpen.value = false
    await loadAssets()
  } catch (err) {
    if (isRequestCanceled(err) || isUnmounted || seq !== cleanupReqSeq) return
    toast.error(extractErrorMessage(err, '清理孤儿 CAS 清单失败'))
  } finally {
    if (!isUnmounted && seq === cleanupReqSeq) {
      cleaning.value = false
      if (cleanupAbortController === controller) {
        cleanupAbortController = null
      }
    }
  }
}

onMounted(() => {
  void loadAssets()
})

onBeforeUnmount(() => {
  isUnmounted = true
  loadAbortController?.abort()
  loadAbortController = null
  cleanupAbortController?.abort()
  cleanupAbortController = null
})
</script>

<template>
  <SettingCard
    title="CAS 多源灾备资产与覆盖率看板"
    description="透明追踪本地 .cas 多源容灾覆盖率、各网盘秒传副本分布与孤儿清单；普通 /dl2/{drive}/... 存量 STRM 在主盘异常时亦自动利用此处备源透明切换。"
    :icon="ShieldCheck"
  >
    <template #actions>
      <div class="flex items-center gap-1.5">
        <Button variant="outline" size="sm" class="h-7 px-2.5 text-xs" :disabled="loading" @click="loadAssets">
          <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': loading }" />
          刷新
        </Button>
        <Button
          v-if="canWrite && totalOrphanCount > 0"
          variant="outline"
          size="sm"
          class="h-7 px-2.5 text-xs text-rose-600 hover:bg-rose-500/10 dark:text-rose-400"
          :disabled="cleaning"
          @click="handleOpenCleanupModal"
        >
          <Loader2 v-if="cleaning" class="mr-1 h-3.5 w-3.5 animate-spin" />
          <Trash2 v-else class="mr-1 h-3.5 w-3.5" />
          清理孤儿 ({{ totalOrphanCount }})
        </Button>
      </div>
    </template>

    <div class="space-y-3 text-xs">
      <!-- KPI 摘要 -->
      <div class="grid grid-cols-2 gap-2 sm:grid-cols-4">
        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">总 CAS 清单</div>
          <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
            {{ summary?.total_manifests ?? 0 }}
          </div>
        </div>
        <div class="rounded-xl border border-emerald-500/30 bg-emerald-500/8 px-3 py-2">
          <div class="text-[11px] text-emerald-700 dark:text-emerald-300">多源灾备覆盖率</div>
          <div class="mt-0.5 font-mono text-sm font-semibold text-emerald-700 dark:text-emerald-300">
            {{ coveragePct }}（{{ summary?.multi_source_count ?? 0 }} 份）
          </div>
        </div>
        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">单源清单</div>
          <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
            {{ summary?.single_source_count ?? 0 }}
          </div>
        </div>
        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">孤儿清单 / 远端孤儿</div>
          <div
            class="mt-0.5 font-mono text-sm font-semibold"
            :class="totalOrphanCount > 0 ? 'text-amber-600 dark:text-amber-400' : 'text-[hsl(var(--foreground))]'"
          >
            {{ summary?.orphan_count ?? 0 }}
            <span v-if="(summary?.remote_orphan_count || 0) > 0" class="text-xs font-normal text-amber-600 dark:text-amber-400">
              / 远端 {{ summary?.remote_orphan_count }}
            </span>
          </div>
        </div>
      </div>

      <!-- 各盘秒传副本分布 -->
      <div v-if="replicaDriveEntries.length" class="flex flex-wrap items-center gap-1.5 text-[11px]">
        <span class="text-[hsl(var(--muted-foreground))]">跨盘秒传备源分布：</span>
        <span
          v-for="[drv, cnt] in replicaDriveEntries"
          :key="drv"
          class="inline-flex items-center gap-1 rounded-full border border-emerald-500/30 bg-emerald-500/10 px-2 py-0.5 font-medium text-emerald-700 dark:text-emerald-300"
        >
          <Database class="h-3 w-3" />
          {{ drv }} · {{ cnt }}
        </span>
      </div>

      <!-- 筛选条 -->
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex flex-wrap items-center gap-1">
          <button
            v-for="tab in [
              { k: 'all', l: '全部' },
              { k: 'multi', l: '多源灾备' },
              { k: 'single', l: '单源待补' },
              { k: 'orphan', l: '孤儿清单' },
            ]"
            :key="tab.k"
            type="button"
            class="rounded-lg px-2.5 py-1 text-[11px] font-medium transition cursor-pointer"
            :class="
              filterMode === tab.k
                ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]'
                : 'bg-[hsl(var(--muted)/0.45)] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
            "
            @click="filterMode = tab.k as any; loadAssets()"
          >
            {{ tab.l }}
          </button>
        </div>
        <div class="flex items-center gap-1.5">
          <Input
            v-model="query"
            placeholder="按片名/路径筛选..."
            class="h-8 w-44 text-xs sm:w-56"
            @keydown.enter="loadAssets"
          />
          <Button size="sm" variant="outline" class="h-8 text-xs" @click="loadAssets">搜索</Button>
        </div>
      </div>

      <!-- 明细列表 -->
      <div v-if="loading && !items.length" class="space-y-1.5">
        <div v-for="i in 3" :key="i" class="h-9 animate-pulse rounded-lg bg-[hsl(var(--muted)/0.55)]" />
      </div>
      <div
        v-else-if="!items.length"
        class="rounded-xl border border-dashed border-[hsl(var(--border))] py-8 text-center text-[11.5px] text-[hsl(var(--muted-foreground))]"
      >
        当前筛选下暂无 CAS 清单；在下方对任意网盘触发「生成 CAS 数据」或开启自动化增量即可积累多源灾备。
      </div>
      <div v-else class="max-h-64 overflow-auto rounded-xl border border-[hsl(var(--border))]">
        <table class="w-full text-left text-[11.5px]">
          <thead class="sticky top-0 bg-[hsl(var(--muted)/0.7)] text-[hsl(var(--muted-foreground))] backdrop-blur-sm">
            <tr>
              <th class="px-3 py-2 font-medium">影片 / 相对路径</th>
              <th class="px-3 py-2 font-medium">体积</th>
              <th class="px-3 py-2 font-medium">可用源 / 秒传备盘</th>
              <th class="px-3 py-2 font-medium">状态</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-[hsl(var(--border)/0.7)]">
            <tr v-for="item in items" :key="item.store_rel_path" class="hover:bg-[hsl(var(--muted)/0.25)]">
              <td class="max-w-[260px] px-3 py-2">
                <div class="truncate font-medium text-[hsl(var(--foreground))]" :title="item.name">{{ item.name }}</div>
                <div class="truncate font-mono text-[10px] text-[hsl(var(--muted-foreground))]" :title="item.rel_path">{{ item.rel_path }}</div>
              </td>
              <td class="whitespace-nowrap px-3 py-2 font-mono text-[hsl(var(--muted-foreground))]">
                {{ item.size > 0 ? formatBytes(item.size) : '—' }}
              </td>
              <td class="px-3 py-2">
                <div class="flex flex-wrap gap-1">
                  <span
                    v-for="drv in item.drives"
                    :key="drv"
                    class="rounded px-1.5 py-0.5 text-[10px] font-medium"
                    :class="
                      item.replica_drives.includes(drv)
                        ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                        : 'bg-[hsl(var(--muted))] text-[hsl(var(--foreground))]'
                    "
                  >
                    {{ drv }}{{ item.replica_drives.includes(drv) ? ' (备)' : '' }}
                  </span>
                </div>
              </td>
              <td class="whitespace-nowrap px-3 py-2">
                <span
                  v-if="item.is_orphan"
                  class="inline-flex items-center gap-1 rounded-full bg-rose-500/15 px-2 py-0.5 text-[10px] font-medium text-rose-600 dark:text-rose-400"
                >
                  <AlertTriangle class="h-3 w-3" />
                  {{ item.orphan_reason || '孤儿' }}
                </span>
                <span
                  v-else-if="item.active_source_count >= 2"
                  class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-300"
                >
                  {{ item.active_source_count }} 源灾备
                </span>
                <span
                  v-else
                  class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300"
                >
                  单源
                </span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <Teleport to="body">
      <div
        v-if="cleanupModalOpen"
        class="fixed inset-0 z-[85] flex items-end justify-center p-2 sm:items-center sm:p-5"
      >
        <div class="absolute inset-0 modal-backdrop" @click="handleCloseCleanupModal" />
        <div class="modal-surface relative z-10 flex max-h-[90dvh] w-full max-w-xl flex-col overflow-hidden rounded-[24px] sm:rounded-[28px]">
          <div class="flex items-center justify-between border-b border-[hsl(var(--border))] px-5 py-4">
            <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">
              清理孤儿 CAS 清单与副本预览
            </h3>
            <button
              type="button"
              class="rounded-md p-1 transition-colors hover:bg-[hsl(var(--muted))]"
              :disabled="cleaning"
              @click="handleCloseCleanupModal"
            >
              <X class="h-4 w-4 text-[hsl(var(--muted-foreground))]" />
            </button>
          </div>

          <div class="flex-1 space-y-3 overflow-y-auto px-5 py-4 text-xs">
            <p class="leading-relaxed text-[hsl(var(--muted-foreground))]">
              默认仅清理本地 <code class="rounded bg-[hsl(var(--muted))] px-1">cas_store</code> 中所有源账号已删除/禁用或清单损坏的
              <code class="rounded bg-[hsl(var(--muted))] px-1">.cas</code> 描述文件。
            </p>

            <label class="flex items-start gap-2.5 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] px-3 py-2.5 cursor-pointer select-none">
              <input
                v-model="includeRemoteReplicas"
                type="checkbox"
                class="mt-0.5 rounded border-[hsl(var(--border))]"
                :disabled="cleaning || previewingCleanup"
                @change="runCleanupPreview"
              />
              <span class="space-y-0.5">
                <span class="block font-medium text-[hsl(var(--foreground))]">
                  同步清理云盘 /cas/ 目录下已失联的孤儿副本（include_remote_replicas）
                </span>
                <span class="block text-[11px] text-[hsl(var(--muted-foreground))]">
                  仅清理严格位于受管 <code class="rounded bg-[hsl(var(--muted))] px-1">cas_root_dir</code> 目录内且源视频已失联的副本；自动阻断迅雷/光鸭物理强删。
                </span>
              </span>
            </label>

            <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] p-3 space-y-1.5">
              <div v-if="previewingCleanup" class="flex items-center gap-2 text-[hsl(var(--muted-foreground))]">
                <Loader2 class="h-3.5 w-3.5 animate-spin" />
                正在执行 dry_run 预览...
              </div>
              <template v-else-if="cleanupPreview">
                <div class="font-medium text-[hsl(var(--foreground))]">
                  {{ cleanupPreview.message || `发现 ${cleanupPreview.orphan_count ?? 0} 份本地孤儿清单` }}
                </div>
                <div class="flex flex-wrap gap-3 text-[11px] text-[hsl(var(--muted-foreground))]">
                  <span>本地孤儿 .cas：<b>{{ cleanupPreview.orphan_count ?? 0 }}</b> 份</span>
                  <span v-if="includeRemoteReplicas">
                    远端待回收副本：<b>{{ cleanupPreview.remote_candidate_count ?? 0 }}</b> 个（{{ formatBytes(cleanupPreview.remote_reclaimable_bytes || 0) }}）
                  </span>
                  <span v-if="cleanupPreview.remote_blocked?.length" class="text-amber-600 dark:text-amber-400">
                    安全拦截：<b>{{ cleanupPreview.remote_blocked.length }}</b> 个
                  </span>
                </div>
                <div
                  v-if="cleanupPreview.paths?.length"
                  class="mt-1 max-h-36 overflow-auto rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--background))] p-2 font-mono text-[10.5px] text-[hsl(var(--muted-foreground))] space-y-0.5"
                >
                  <div v-for="p in cleanupPreview.paths" :key="p" class="truncate" :title="p">{{ p }}</div>
                </div>
                <div
                  v-if="cleanupPreview.remote_candidates?.length"
                  class="mt-1 max-h-32 overflow-auto rounded-lg border border-amber-500/30 bg-amber-500/5 p-2 font-mono text-[10.5px] text-amber-700 dark:text-amber-300 space-y-0.5"
                >
                  <div class="font-sans font-medium">待清理远端副本（/cas/）：</div>
                  <div
                    v-for="rc in cleanupPreview.remote_candidates"
                    :key="rc.replica_id"
                    class="flex items-center justify-between gap-2"
                    :title="rc.replica_path"
                  >
                    <span class="truncate">[{{ rc.replica_drive_type }}] {{ rc.replica_path }}</span>
                    <span class="shrink-0 text-[10px]">{{ formatBytes(rc.file_size || 0) }}</span>
                  </div>
                </div>
                <div
                  v-if="cleanupPreview.remote_blocked?.length"
                  class="mt-1 max-h-24 overflow-auto rounded-lg border border-rose-500/30 bg-rose-500/5 p-2 text-[10.5px] text-rose-700 dark:text-rose-300 space-y-0.5"
                >
                  <div class="font-medium">已自动阻断物理强删（需手动处理）：</div>
                  <div v-for="rb in cleanupPreview.remote_blocked" :key="rb.replica_id" class="truncate" :title="rb.reason">
                    [{{ rb.drive_type }}] {{ rb.replica_path }} — {{ rb.reason }}
                  </div>
                </div>
              </template>
            </div>
          </div>

          <div class="flex items-center justify-end gap-2 border-t border-[hsl(var(--border))] px-5 py-3">
            <Button variant="outline" size="sm" :disabled="cleaning" @click="handleCloseCleanupModal">取消</Button>
            <Button
              size="sm"
              class="bg-rose-600 text-white hover:bg-rose-700"
              :disabled="!canConfirmCleanup"
              @click="handleCleanupOrphans"
            >
              <Loader2 v-if="cleaning" class="mr-1 h-3.5 w-3.5 animate-spin" />
              <Trash2 v-else class="mr-1 h-3.5 w-3.5" />
              {{ cleaning ? '清理中...' : '确认清理' }}
            </Button>
          </div>
        </div>
      </div>
    </Teleport>
  </SettingCard>
</template>
