<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { Archive, ChevronLeft, ChevronRight, FolderOpen, Ghost, Loader2, RefreshCw, RotateCcw, Save, Trash2, X } from 'lucide-vue-next'
import {
  fetchRedundantItems,
  fetchRedundantSettings,
  fetchRedundantStats,
  purgeRedundantItems,
  restoreRedundantItem,
  updateRedundantSettings,
  type RedundantAccountItem,
  type RedundantAccountSettingsResult,
  type RedundantItem,
  type RedundantPurgeResult,
  type RedundantStatsResult,
} from '@/api/opsCenter'
import Cloud115DirPickerDialog from '@/components/business/drive/Cloud115DirPickerDialog.vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { useToast } from '@/composables/useToast'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { TASK_WRITE } from '@/constants/permissions'
import { formatBytes } from '@/lib/capacity'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'
import { hasPermission } from '@/lib/permission'
import { useAuthStore } from '@/stores/auth'

const emit = defineEmits<{
  (e: 'settings-updated'): void
}>()

const auth = useAuthStore()
const canWrite = computed(() => hasPermission(TASK_WRITE, auth.permissions))
const { toast } = useToast()
const { confirm: confirmDialog } = useConfirmDialog()

const loading = ref(false)
const stats = ref<RedundantStatsResult | null>(null)
const items = ref<RedundantItem[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = 20
const keepDays = ref(30)
const actionId = ref<number | null>(null)
const purging = ref(false)
const selectedIds = ref<number[]>([])
const purgePreview = ref<RedundantPurgeResult | null>(null)
const permanentConfirm = reactive({
  open: false,
  checked: false,
  itemIds: undefined as number[] | undefined,
  accounts: [] as string[],
  desc: '',
})
const PERMANENT_DELETE_DRIVES = new Set(['xunlei', 'guangya'])
const permanentDriveAccountSet = computed(() => {
  const s = new Set<string>()
  for (const acc of accountItems.value) {
    if (PERMANENT_DELETE_DRIVES.has(String(acc.drive_type || '').toLowerCase()) && acc.account_name) {
      s.add(acc.account_name)
    }
  }
  return s
})

function detectPermanentAccounts(targetIds?: number[]): string[] {
  const found = new Set<string>()
  if (targetIds?.length) {
    const idSet = new Set(targetIds)
    for (const row of items.value) {
      if (idSet.has(row.id) && row.account_name && permanentDriveAccountSet.value.has(row.account_name)) {
        found.add(row.account_name)
      }
    }
    return Array.from(found)
  }
  if (purgePreview.value?.permanent_drive_accounts?.length) {
    return [...purgePreview.value.permanent_drive_accounts]
  }
  for (const row of activePageItems.value) {
    if (row.account_name && permanentDriveAccountSet.value.has(row.account_name)) {
      found.add(row.account_name)
    }
  }
  return Array.from(found)
}

function openPermanentConfirm(opts: { itemIds?: number[]; accounts: string[]; desc: string }) {
  permanentConfirm.itemIds = opts.itemIds
  permanentConfirm.accounts = opts.accounts
  permanentConfirm.desc = opts.desc
  permanentConfirm.checked = false
  permanentConfirm.open = true
}

function closePermanentConfirm() {
  permanentConfirm.open = false
  permanentConfirm.checked = false
}

async function submitPermanentConfirm() {
  if (!permanentConfirm.checked || purging.value) return
  const targetIds = permanentConfirm.itemIds
  closePermanentConfirm()
  await handlePurge(false, { itemIds: targetIds, allowPermanentDelete: true })
}

const totalPages = computed(() => Math.max(1, Math.ceil(total.value / pageSize)))
const activePageItems = computed(() => items.value.filter((it) => !it.restored && !it.purged))
const selectedSet = computed(() => new Set(selectedIds.value))
const allActiveSelected = computed(
  () => activePageItems.value.length > 0 && activePageItems.value.every((it) => selectedSet.value.has(it.id)),
)

function toggleSelectRow(id: number) {
  const next = new Set(selectedIds.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  selectedIds.value = Array.from(next)
}

function toggleSelectAllActive() {
  selectedIds.value = allActiveSelected.value ? [] : activePageItems.value.map((it) => it.id)
}

function goPage(nextPage: number) {
  const safe = Math.max(1, Math.min(totalPages.value, nextPage))
  if (safe === page.value) return
  page.value = safe
  selectedIds.value = []
  void loadData()
}

// v2.60.0: 按云盘账号自定义整理冗余区目录配置
const settingsSnapshot = ref<RedundantAccountSettingsResult | null>(null)
const customEnabled = ref(false)
const accountItems = ref<RedundantAccountItem[]>([])
const draftPaths = reactive<Record<string, string>>({})
const savingSettings = ref(false)

const dirPicker = reactive({
  open: false,
  accountId: null as number | null,
  accountName: '',
  initialPath: '/',
})

function syncSettingsState(res: RedundantAccountSettingsResult) {
  settingsSnapshot.value = res
  customEnabled.value = Boolean(res.custom_enabled)
  accountItems.value = Array.isArray(res.account_items) ? res.account_items : []
  for (const key of Object.keys(draftPaths)) {
    delete draftPaths[key]
  }
  for (const [k, v] of Object.entries(res.accounts || {})) {
    draftPaths[k] = String(v || '')
  }
  for (const acc of accountItems.value) {
    const k = String(acc.account_id)
    if (!(k in draftPaths)) {
      draftPaths[k] = String(acc.custom_root || '')
    }
  }
}

const configuredCount = computed(() =>
  accountItems.value.filter((acc) => String(draftPaths[String(acc.account_id)] || '').trim().length > 0).length,
)

function openDirPicker(acc: RedundantAccountItem) {
  if (!canWrite.value) return
  dirPicker.accountId = acc.account_id
  dirPicker.accountName = acc.account_name
  dirPicker.initialPath = String(draftPaths[String(acc.account_id)] || '').trim() || '/'
  dirPicker.open = true
}

function handleDirSelected(path: string) {
  if (dirPicker.accountId === null) return
  const clean = String(path || '').trim()
  if (!clean || clean === '/') {
    toast.info('请选择具体的子目录（不能选择网盘根目录 /）')
    return
  }
  draftPaths[String(dirPicker.accountId)] = clean
}

function clearAccountPath(accountId: number) {
  if (!canWrite.value) return
  draftPaths[String(accountId)] = ''
}

async function handleSaveSettings() {
  if (!canWrite.value || !settingsSnapshot.value) return
  savingSettings.value = true
  try {
    // 严格保留后端快照中未在本视图展示的存量账号映射键，仅覆盖本次表单编辑的账号项
    const mergedAccounts: Record<string, string> = { ...(settingsSnapshot.value.accounts || {}) }
    for (const acc of accountItems.value) {
      const k = String(acc.account_id)
      const val = String(draftPaths[k] || '').trim()
      if (val) {
        mergedAccounts[k] = val
      } else {
        delete mergedAccounts[k]
      }
    }
    const res = await updateRedundantSettings({
      custom_enabled: Boolean(customEnabled.value),
      accounts: mergedAccounts,
    })
    syncSettingsState(res)
    stats.value = await fetchRedundantStats()
    emit('settings-updated')
    toast.success(
      res.custom_enabled
        ? '已保存按云盘账号自定义冗余目录配置'
        : '已关闭自定义冗余目录，全部账号回退默认 /冗余',
    )
  } catch (err) {
    toast.error(extractErrorMessage(err, '保存冗余目录配置失败'))
  } finally {
    savingSettings.value = false
  }
}

async function loadData() {
  loading.value = true
  try {
    const [st, list, cfg] = await Promise.all([
      fetchRedundantStats(),
      fetchRedundantItems(page.value, 20),
      fetchRedundantSettings(),
    ])
    stats.value = st
    items.value = list.items
    total.value = list.total
    selectedIds.value = []
    syncSettingsState(cfg)
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载冗余区台账失败'))
  } finally {
    loading.value = false
  }
}

async function handleRestore(item: RedundantItem) {
  actionId.value = item.id
  try {
    const res = await restoreRedundantItem(item.id)
    toast.success(res.message || '已还原至原路径')
    await loadData()
  } catch (err) {
    toast.error(extractErrorMessage(err, '还原失败'))
  } finally {
    actionId.value = null
  }
}

async function handlePurge(
  dryRun: boolean,
  opts?: { itemIds?: number[]; cleanupGhosts?: boolean; allowPermanentDelete?: boolean },
) {
  const targetIds = opts?.itemIds
  const cleanupGhosts = Boolean(opts?.cleanupGhosts)
  const allowPermanent = Boolean(opts?.allowPermanentDelete)
  const desc = cleanupGhosts
    ? '仅对经网盘实时目录列举确认已彻底不存在的失联冗余记录执行销账（遇限流/网络异常自动跳过不销账），不会删除任何仍存文件。'
    : targetIds?.length
      ? `将清理已勾选的 ${targetIds.length} 条冗余记录对应的云盘/本地旧版本文件，请确认不再需要还原。`
      : `将清理冗余区中超过 ${Number(keepDays.value) || 0} 天的旧版本媒体文件。建议先点击「预览可清理」核对清单。`
  if (!dryRun && !allowPermanent) {
    const permAccs = cleanupGhosts ? [] : detectPermanentAccounts(targetIds)
    if (permAccs.length > 0) {
      openPermanentConfirm({ itemIds: targetIds, accounts: permAccs, desc })
      return
    }
    const ok = await confirmDialog({
      title: cleanupGhosts ? '确认清理失联幽灵台账' : '确认清理冗余区文件',
      description: desc,
      confirmText: cleanupGhosts ? '确认核验并销账' : '确认清理',
      variant: cleanupGhosts ? 'default' : 'destructive',
    })
    if (!ok) return
  }
  purging.value = true
  try {
    const res = await purgeRedundantItems({
      keep_days: Number(keepDays.value) || 0,
      dry_run: dryRun,
      item_ids: targetIds ?? null,
      allow_permanent_delete: allowPermanent,
      cleanup_missing_ghosts: cleanupGhosts,
    })
    if (dryRun) {
      purgePreview.value = res
      toast.info(res.message)
    } else {
      const needPermRetry =
        !allowPermanent &&
        !cleanupGhosts &&
        !res.ok &&
        (Boolean(res.requires_permanent_confirm) ||
          (res.errors || []).some((e) => /无回收站|不可恢复|allow_permanent_delete|DRIVE_TRASH_UNSUPPORTED/i.test(e)))
      if (needPermRetry) {
        openPermanentConfirm({
          itemIds: targetIds,
          accounts: res.permanent_drive_accounts?.length ? res.permanent_drive_accounts : ['无回收站网盘'],
          desc,
        })
        return
      }
      purgePreview.value = null
      if (res.ok) toast.success(res.message)
      else toast.info(res.message, { description: res.errors?.[0] })
      await loadData()
      emit('settings-updated')
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, '清理冗余区失败'))
  } finally {
    purging.value = false
  }
}

onMounted(() => void loadData())
</script>

<template>
  <div class="space-y-4">
    <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] px-3.5 py-2 text-xs text-[hsl(var(--muted-foreground))]">
      <span class="font-medium text-[hsl(var(--foreground))]">用途说明：</span>
      「冗余区」集中展示监控整理在<strong>洗版替换或重复判定</strong>时自动移入的旧版本文件（{{
        customEnabled
          ? '当前已开启按云盘账号自定义隔离目录，未配置账号自动回退 /冗余'
          : '默认隔离在 /冗余 防止直接误删'
      }}），确认无用后可在此批量清理释放网盘空间。
    </div>

    <!-- v2.60.0: 按云盘账号自定义整理冗余区目录（顶部常驻总开关，默认关闭） -->
    <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3.5 space-y-3">
      <div class="flex flex-wrap items-center justify-between gap-3">
        <div class="min-w-[min(14rem,100%)] flex-1">
          <div class="flex flex-wrap items-center gap-2">
            <span class="text-xs font-semibold text-[hsl(var(--foreground))]">按云盘账号自定义冗余目录</span>
            <span
              class="rounded-full px-2 py-0.5 text-[11px] font-medium"
              :class="
                customEnabled
                  ? 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400'
                  : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'
              "
            >
              {{ customEnabled ? `已开启（已配置 ${configuredCount} 个账号）` : '已关闭（使用默认 /冗余）' }}
            </span>
          </div>
          <p class="mt-1 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
            开启后，为指定云盘账号设置的路径将<strong>强制接管</strong>该账号下全部监控整理任务的冗余根目录；未配置的账号继续沿用默认 <code class="rounded bg-[hsl(var(--muted))] px-1">/冗余</code>（首次移入时按需自动创建目录，不会预先建空文件夹）。
          </p>
        </div>
        <div class="flex flex-wrap items-center gap-2.5">
          <ToggleSwitch
            :model-value="customEnabled"
            :disabled="!canWrite || savingSettings || !settingsSnapshot"
            @update:model-value="customEnabled = Boolean($event)"
          />
          <Button
            size="sm"
            :disabled="!canWrite || savingSettings || !settingsSnapshot"
            @click="handleSaveSettings"
          >
            <Loader2 v-if="savingSettings" class="mr-1 h-3.5 w-3.5 animate-spin" />
            <Save v-else class="mr-1 h-3.5 w-3.5" />
            保存配置
          </Button>
        </div>
      </div>

      <div v-if="customEnabled" class="space-y-2 border-t border-[hsl(var(--border)/0.7)] pt-3">
        <div
          v-if="!accountItems.length"
          class="rounded-lg border border-dashed border-[hsl(var(--border))] px-3 py-4 text-center text-xs text-[hsl(var(--muted-foreground))]"
        >
          暂无已配置的云盘账号
        </div>
        <div
          v-for="acc in accountItems"
          :key="acc.account_id"
          class="flex flex-wrap items-center gap-2 rounded-lg border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.18)] px-3 py-2"
        >
          <div class="flex min-w-[140px] items-center gap-2">
            <span class="rounded-md bg-[hsl(var(--primary)/0.14)] px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase text-[hsl(var(--primary))]">
              {{ acc.drive_type }}
            </span>
            <span class="truncate text-xs font-medium text-[hsl(var(--foreground))]">{{ acc.account_name }}</span>
            <span v-if="!acc.enabled" class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
              停用
            </span>
          </div>
          <div class="flex min-w-[min(14rem,100%)] flex-1 flex-wrap items-center gap-2">
            <Input
              v-model="draftPaths[String(acc.account_id)]"
              :disabled="!canWrite || savingSettings"
              placeholder="留空默认 /冗余（例如 /隔离区/洗版冗余）"
              class="h-8 min-w-[180px] flex-1 font-mono text-xs"
            />
            <Button
              size="sm"
              variant="outline"
              class="h-8 text-xs"
              :disabled="!canWrite || savingSettings || !acc.enabled"
              @click="openDirPicker(acc)"
            >
              <FolderOpen class="mr-1 h-3.5 w-3.5" />
              选择目录
            </Button>
            <Button
              v-if="String(draftPaths[String(acc.account_id)] || '').trim()"
              size="sm"
              variant="ghost"
              class="h-8 px-2 text-xs text-[hsl(var(--muted-foreground))]"
              :disabled="!canWrite || savingSettings"
              title="清空并回退默认 /冗余"
              @click="clearAccountPath(acc.account_id)"
            >
              <X class="h-3.5 w-3.5" />
            </Button>
          </div>
        </div>
        <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
          安全护栏：禁止设为根目录 <code class="rounded bg-[hsl(var(--muted))] px-1">/</code>、包含 <code class="rounded bg-[hsl(var(--muted))] px-1">..</code>、系统保留目录或与该账号监控源/目标媒体库重叠；回收站防误删、精准去重及追剧自动洗版将同步感知自定义隔离目录。
        </p>
      </div>
    </div>

    <div class="grid grid-cols-2 gap-3 sm:grid-cols-4">
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3.5">
        <div class="text-xs text-[hsl(var(--muted-foreground))]">生效冗余根目录</div>
        <div class="mt-1 truncate font-mono text-sm font-semibold text-[hsl(var(--foreground))]" :title="(stats?.roots || ['/冗余']).join(', ')">
          {{ (stats?.roots?.length || 0) > 1 ? `${stats?.roots?.length} 个隔离根目录` : (stats?.root || '/冗余') }}
        </div>
      </div>
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3.5">
        <div class="text-xs text-[hsl(var(--muted-foreground))]">待处理冗余文件</div>
        <div class="mt-1 text-lg font-bold text-[hsl(var(--foreground))]">{{ stats?.files ?? 0 }}</div>
      </div>
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3.5">
        <div class="text-xs text-[hsl(var(--muted-foreground))]">累计占用容量</div>
        <div class="mt-1 text-lg font-bold text-[hsl(var(--primary))]">{{ formatBytes(stats?.size_bytes ?? 0) }}</div>
      </div>
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3.5">
        <div class="text-xs text-[hsl(var(--muted-foreground))]">台账总记录</div>
        <div class="mt-1 text-lg font-bold text-[hsl(var(--foreground))]">{{ total }}</div>
      </div>
    </div>

    <div class="space-y-2.5 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3.5">
      <div class="flex flex-wrap items-center justify-between gap-3">
        <div class="flex flex-wrap items-center gap-2 text-xs">
          <span class="text-[hsl(var(--muted-foreground))]">按保留天数清理（天）：</span>
          <Input v-model.number="keepDays" type="number" min="0" max="3650" class="h-8 w-24" />
          <Button size="sm" variant="outline" :disabled="!canWrite || purging" @click="handlePurge(true)">
            预览可清理
          </Button>
          <Button size="sm" variant="destructive" :disabled="!canWrite || purging" @click="handlePurge(false)">
            <Trash2 class="mr-1 h-3.5 w-3.5" />
            按天数清理
          </Button>
          <Button
            v-if="selectedIds.length > 0"
            size="sm"
            variant="destructive"
            :disabled="!canWrite || purging"
            @click="handlePurge(false, { itemIds: selectedIds })"
          >
            <Trash2 class="mr-1 h-3.5 w-3.5" />
            清理已选（{{ selectedIds.length }}）
          </Button>
          <Button
            size="sm"
            variant="outline"
            :disabled="!canWrite || purging"
            @click="handlePurge(false, { itemIds: selectedIds.length ? selectedIds : undefined, cleanupGhosts: true })"
          >
            <Ghost class="mr-1 h-3.5 w-3.5" />
            清理失联幽灵台账
          </Button>
        </div>
        <Button size="sm" variant="outline" :disabled="loading" @click="loadData">
          <RefreshCw class="mr-1 h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
          刷新
        </Button>
      </div>

      <div
        v-if="purgePreview"
        class="rounded-lg border border-amber-500/30 bg-amber-500/8 p-3 text-xs space-y-2"
      >
        <div class="flex flex-wrap items-center justify-between gap-2">
          <span class="font-semibold text-amber-800 dark:text-amber-300">
            清理预览：命中 {{ purgePreview.candidates_count }} 个文件 · 预计释放 {{ formatBytes(purgePreview.total_bytes || 0) }}
          </span>
          <button
            type="button"
            class="rounded p-0.5 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer"
            @click="purgePreview = null"
          >
            <X class="h-3.5 w-3.5" />
          </button>
        </div>
        <div
          v-if="purgePreview.requires_permanent_confirm"
          class="rounded-md border border-rose-500/35 bg-rose-500/10 px-2.5 py-1.5 text-[11px] text-rose-700 dark:text-rose-300"
        >
          高危提示：包含无回收站网盘（{{ (purgePreview.permanent_drive_accounts || []).join('、') || '迅雷/光鸭' }}），执行清理时需勾选二次彻底删除确认。
        </div>
        <div v-if="purgePreview.candidates?.length" class="max-h-36 overflow-y-auto space-y-1 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
          <div v-for="c in purgePreview.candidates" :key="c.id" class="flex items-center justify-between gap-2">
            <span class="truncate">#{{ c.id }} {{ c.account_name ? `[${c.account_name}] ` : '' }}{{ c.dst_path }}</span>
            <span class="shrink-0">{{ formatBytes(c.size) }}</span>
          </div>
        </div>
        <div v-else class="text-[11px] text-[hsl(var(--muted-foreground))]">当前保留天数条件下暂无可清理条目</div>
      </div>
    </div>

    <div class="overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
      <div v-if="!items.length && !loading" class="px-4 py-14 text-center text-sm text-[hsl(var(--muted-foreground))]">
        <Archive class="mx-auto mb-2 h-8 w-8 opacity-60" />
        暂无冗余区移动记录（在整理任务中选择「冲突策略 = 移入冗余区」后自动记录）
      </div>
      <div v-else class="overflow-x-auto">
        <table class="mp-table min-w-[740px] w-full text-left text-xs">
          <thead class="bg-[hsl(var(--muted)/0.55)] text-[hsl(var(--muted-foreground))]">
            <tr>
              <th class="w-8 px-3 py-2.5">
                <input
                  type="checkbox"
                  class="h-3.5 w-3.5 rounded accent-[hsl(var(--primary))] cursor-pointer"
                  :checked="allActiveSelected"
                  :disabled="!activePageItems.length"
                  @change="toggleSelectAllActive"
                />
              </th>
              <th class="px-3 py-2.5">时间</th>
              <th class="px-3 py-2.5">所属账号</th>
              <th class="px-3 py-2.5">原文件 / 源路径</th>
              <th class="px-3 py-2.5">冗余目标路径</th>
              <th class="px-3 py-2.5">体积</th>
              <th class="px-3 py-2.5">状态</th>
              <th class="px-3 py-2.5 text-right">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-[hsl(var(--border)/0.6)]">
            <tr v-for="row in items" :key="row.id" class="hover:bg-[hsl(var(--accent)/0.35)]">
              <td class="px-3 py-2.5">
                <input
                  v-if="!row.restored && !row.purged"
                  type="checkbox"
                  class="h-3.5 w-3.5 rounded accent-[hsl(var(--primary))] cursor-pointer"
                  :checked="selectedSet.has(row.id)"
                  @change="toggleSelectRow(row.id)"
                />
              </td>
              <td class="whitespace-nowrap px-3 py-2.5 text-[hsl(var(--muted-foreground))]">{{ formatTime(row.created_at) }}</td>
              <td class="whitespace-nowrap px-3 py-2.5 font-medium text-[hsl(var(--foreground))]">{{ row.account_name || '本地目录' }}</td>
              <td class="max-w-[240px] px-3 py-2.5">
                <div class="truncate font-medium text-[hsl(var(--foreground))]">{{ row.origin_name }}</div>
                <div class="truncate font-mono text-[11px] text-[hsl(var(--muted-foreground))]">{{ row.src_path }}</div>
              </td>
              <td class="max-w-[260px] px-3 py-2.5 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
                <div class="truncate">{{ row.dst_path }}</div>
              </td>
              <td class="whitespace-nowrap px-3 py-2.5">{{ formatBytes(row.size) }}</td>
              <td class="whitespace-nowrap px-3 py-2.5">
                <span v-if="row.restored" class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[11px] text-emerald-500">已还原</span>
                <span v-else-if="row.purged" class="rounded-full bg-slate-500/15 px-2 py-0.5 text-[11px] text-slate-400">已清理</span>
                <span v-else class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[11px] text-amber-500">在冗余区</span>
              </td>
              <td class="whitespace-nowrap px-3 py-2.5 text-right space-x-1">
                <Button
                  v-if="!row.restored && !row.purged"
                  size="sm"
                  variant="outline"
                  class="h-7 px-2 text-[11px]"
                  :disabled="!canWrite || actionId === row.id || purging"
                  @click="handleRestore(row)"
                >
                  <Loader2 v-if="actionId === row.id" class="mr-1 h-3 w-3 animate-spin" />
                  <RotateCcw v-else class="mr-1 h-3 w-3" />
                  还原
                </Button>
                <Button
                  v-if="!row.restored && !row.purged"
                  size="sm"
                  variant="ghost"
                  class="h-7 px-2 text-[11px] text-rose-500 hover:bg-rose-500/10 hover:text-rose-600"
                  :disabled="!canWrite || actionId === row.id || purging"
                  @click="handlePurge(false, { itemIds: [row.id] })"
                >
                  <Trash2 class="h-3 w-3" />
                </Button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div
        v-if="total > pageSize"
        class="flex items-center justify-between border-t border-[hsl(var(--border)/0.6)] px-3.5 py-2 text-xs text-[hsl(var(--muted-foreground))]"
      >
        <span>共 {{ total }} 条 · 第 {{ page }} / {{ totalPages }} 页</span>
        <div class="flex items-center gap-1.5">
          <Button size="sm" variant="outline" class="h-7 px-2" :disabled="loading || page <= 1" @click="goPage(page - 1)">
            <ChevronLeft class="h-3.5 w-3.5" />
          </Button>
          <Button size="sm" variant="outline" class="h-7 px-2" :disabled="loading || page >= totalPages" @click="goPage(page + 1)">
            <ChevronRight class="h-3.5 w-3.5" />
          </Button>
        </div>
      </div>
    </div>

    <Cloud115DirPickerDialog
      v-model:open="dirPicker.open"
      :account-id="dirPicker.accountId"
      :account-name="dirPicker.accountName"
      :initial-path="dirPicker.initialPath"
      title="选择该账号的整理冗余区目录"
      @select="handleDirSelected"
    />

    <Teleport to="body">
      <div
        v-if="permanentConfirm.open"
        class="fixed inset-0 z-50 flex items-center justify-center bg-black/55 p-4 backdrop-blur-sm"
        @click.self="closePermanentConfirm"
      >
        <div class="modal-surface w-full max-w-md rounded-[24px] sm:rounded-[28px] border border-[hsl(var(--border))] p-5 shadow-2xl space-y-4">
          <div class="space-y-1">
            <h3 class="text-base font-semibold text-rose-600 dark:text-rose-400">高危彻底删除二次确认</h3>
            <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">{{ permanentConfirm.desc }}</p>
          </div>
          <div class="rounded-xl border border-rose-500/35 bg-rose-500/10 p-3 text-xs text-rose-700 dark:text-rose-300 space-y-1">
            <div class="font-semibold">涉及无回收站网盘账号：{{ permanentConfirm.accounts.join('、') }}</div>
            <div>迅雷/光鸭等开放接口不支持移入云端回收站，清理后文件将直接彻底删除且无法恢复。</div>
          </div>
          <label class="flex items-start gap-2 rounded-lg border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] px-3 py-2.5 text-xs cursor-pointer select-none">
            <input
              v-model="permanentConfirm.checked"
              type="checkbox"
              class="mt-0.5 h-4 w-4 rounded accent-rose-600 cursor-pointer"
            />
            <span class="leading-relaxed text-[hsl(var(--foreground))]">
              我已确认以上无回收站网盘冗余文件不再需要，知晓清理后将<strong>彻底删除且不可恢复</strong>
            </span>
          </label>
          <div class="flex items-center justify-end gap-2 pt-1">
            <Button size="sm" variant="outline" :disabled="purging" @click="closePermanentConfirm">取消</Button>
            <Button
              size="sm"
              variant="destructive"
              :disabled="!permanentConfirm.checked || purging"
              @click="submitPermanentConfirm"
            >
              <Loader2 v-if="purging" class="mr-1 h-3.5 w-3.5 animate-spin" />
              确认彻底清理
            </Button>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>
