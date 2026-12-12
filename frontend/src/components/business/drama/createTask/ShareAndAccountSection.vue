<script setup lang="ts">
import { computed, ref } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { X, Eye, Loader2, ChevronDown, ChevronUp, FolderOpen, ArrowUp, ArrowDown, Sparkles, SlidersHorizontal, Trash2 } from 'lucide-vue-next'
import { useDriveTopologyMode } from '@/composables/useDriveTopologyMode'
import { getDriveTypeLabel } from '@/utils/driveType'
import { useCreateTaskFormContext } from './useCreateTaskForm'

const {
  activeAccounts,
  isEditing,
  state,
  previewing,
  previewError,
  previewItems,
  previewTotal,
  showPreviewModal,
  previewHint,
  preferredAccountPicker,
  backupLinks,
  fixedShareLinkOpen,
  hasEnabled115Account,
  effectiveDriveOrderPills,
  qualitySummaryPillText,
  openQualityPolicyPanel,
  clearLegacyShareLinks,
  mainLinkStatus,
  mainLinkReason,
  savepathCandidates,
  openBackupPreview,
  statusLabel,
  statusClass,
  availablePreferredAccounts,
  accountDriveType,
  addPreferredAccount,
  movePreferredAccount,
  removePreferredAccount,
  normalizeSavepath,
  applySavepathCandidate,
  triggerAutoFillSavepath,
  handlePreview,
  openPathBrowser,
} = useCreateTaskFormContext()

const topology = useDriveTopologyMode()
const accountAdvancedExpanded = ref(false)

const isDanglingAccountChoice = computed(() => {
  const chosen = String(state.account_choice || '').trim()
  if (!chosen || chosen === '__AUTO__') return false
  return !activeAccounts.value.some((acc) => acc.name === chosen)
})

const isSingleDriveCollapsedAccount = computed(
  () =>
    topology.isReady.value
    && topology.mode.value === 'single'
    && state.account_choice === '__AUTO__'
    && state.preferred_accounts.length === 0
    && !isDanglingAccountChoice.value
    && !accountAdvancedExpanded.value,
)
</script>

<template>
  <!-- ===== 卡片 1：智能搜源与画质策略（物理分卡，独立于下方账号选择区） ===== -->
  <section class="space-y-3 rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.22)] p-3.5">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <h3 class="section-heading !mb-0">
        智能搜源与画质策略
      </h3>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-full border border-[hsl(var(--primary)/0.35)] bg-[hsl(var(--primary)/0.1)] px-2.5 py-1 text-[11px] font-medium text-[hsl(var(--primary))] transition hover:bg-[hsl(var(--primary)/0.18)] cursor-pointer"
        title="点击展开并调整画质与自动洗版策略"
        @click="openQualityPolicyPanel"
      >
        <SlidersHorizontal class="h-3 w-3 shrink-0" />
        <span>{{ qualitySummaryPillText }}</span>
      </button>
    </div>

    <div class="space-y-2.5">
      <label class="flex items-start gap-2.5 text-sm font-medium text-[hsl(var(--foreground))] cursor-pointer">
        <input
          v-model="state.dynamic_search_each_run"
          type="checkbox"
          class="mt-0.5 h-4 w-4 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]"
        />
        <span class="min-w-0">
          <span class="block">动态按缺集搜源并真校验</span>
          <span class="block text-[11px] font-normal text-[hsl(var(--muted-foreground))]">
            每次追更先核对本地与媒体库进度：已追平直接 0 请求秒过；仅缺集或待洗版时自动跨盘搜源并校验真包内容。
          </span>
        </span>
      </label>

      <label
        v-if="hasEnabled115Account"
        class="flex items-start gap-2.5 text-sm font-medium text-[hsl(var(--foreground))] cursor-pointer"
      >
        <input
          v-model="state.magnet_fallback_enabled"
          type="checkbox"
          class="mt-0.5 h-4 w-4 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]"
        />
        <span class="min-w-0">
          <span class="block">115 磁力 / RSS 离线兜底</span>
          <span class="block text-[11px] font-normal text-[hsl(var(--muted-foreground))]">
            当全网盘分享链暂未命中新集或高画质源时，自动经 115 离线下载落盘至受监控离线目录并衔接整理入库（单剧并发上限 1 个）。
          </span>
        </span>
      </label>

      <div class="space-y-2 border-t border-[hsl(var(--border)/0.75)] pt-2.5">
        <label class="flex items-center gap-2 text-xs font-medium text-[hsl(var(--foreground))] cursor-pointer">
          <input v-model="state.auto_search_enabled" type="checkbox" class="h-3.5 w-3.5 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]" />
          定时后台巡检补源（与上方动态搜源协同）
        </label>
        <div v-if="state.auto_search_enabled" class="flex flex-wrap items-center gap-2 pl-5 text-xs text-[hsl(var(--muted-foreground))]">
          <select
            v-model="state.auto_search_trigger"
            class="h-7 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
          >
            <option value="when_outdated">落后新集时触发（推荐 · 对比 TMDB）</option>
            <option value="both">定时 + 缺源/封禁时均触发</option>
            <option value="on_missing">仅缺源或封禁时触发（最省配额）</option>
            <option value="scheduled">按周期定时巡检新集</option>
          </select>
          <select
            v-if="state.auto_search_trigger !== 'on_missing'"
            v-model.number="state.auto_search_min_interval_minutes"
            title="已有正常链接时的最小巡检冷却间隔"
            class="h-7 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
          >
            <option :value="0">冷却：15 分钟</option>
            <option :value="60">冷却：1 小时</option>
            <option :value="180">冷却：3 小时（推荐）</option>
            <option :value="360">冷却：6 小时</option>
            <option :value="720">冷却：12 小时</option>
            <option :value="1440">冷却：24 小时</option>
          </select>
        </div>
      </div>

      <!-- 按集/期比对媒体库判重 + 仅转存此集之后 -->
      <div class="space-y-2 border-t border-[hsl(var(--border)/0.75)] pt-2.5">
        <label class="flex items-center gap-2 text-xs font-medium text-[hsl(var(--foreground))] cursor-pointer">
          <input v-model="state.dedup_library_episodes" type="checkbox" class="h-3.5 w-3.5 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]" />
          按「作品 + 集/期号」比对媒体库跳过已有集（含关联同步目标盘/本地目录，防删源重存）
        </label>
        <div class="flex flex-wrap items-center gap-2 pl-5 text-xs text-[hsl(var(--muted-foreground))]">
          <span class="shrink-0">仅转存此集之后</span>
          <span class="inline-flex items-center gap-1">
            <span class="font-mono text-[11px] font-medium">S</span>
            <Input
              :model-value="state.only_after_season ?? ''"
              type="number"
              min="1"
              placeholder="季(可选)"
              class="h-7 w-20 text-xs"
              @update:model-value="state.only_after_season = $event && Number($event) > 0 ? Number($event) : null"
            />
          </span>
          <span class="inline-flex items-center gap-1">
            <span class="font-mono text-[11px] font-medium">E</span>
            <Input
              :model-value="state.only_after_episode ?? ''"
              type="number"
              min="1"
              placeholder="留空不限，如 32"
              class="h-7 w-32 text-xs"
              @update:model-value="state.only_after_episode = $event && Number($event) > 0 ? Number($event) : null"
            />
          </span>
        </div>
        <div class="space-y-0.5 pt-1">
          <label class="flex items-center gap-2 text-xs font-medium text-[hsl(var(--foreground))] cursor-pointer">
            <input
              v-model="state.auto_delete_on_complete"
              type="checkbox"
              class="h-3.5 w-3.5 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]"
            />
            订阅完成后自动删除追剧任务
          </label>
          <p class="pl-5 text-[11px] text-[hsl(var(--muted-foreground))]">
            剧集已完结且追至最新集（或电影转存完成）并在联动同步结束后自动移除本任务，保留网盘文件与 STRM。
          </p>
        </div>
      </div>
    </div>
  </section>

  <!-- ===== 卡片 2：账号选择与保存路径 ===== -->
  <section class="space-y-4 rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card)/0.5)] p-3.5">
    <h3 class="section-heading !mb-0">
      账号选择与保存路径
    </h3>

    <!-- 单盘极简态：卡片 1 永远常驻不折，仅对卡片 2 账号选择区做单盘极简折叠（UNI-INV-2 防藏死） -->
    <div
      v-if="isSingleDriveCollapsedAccount && topology.singleStorageAccount.value"
      data-testid="single-drive-account-bar"
      class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] px-3 py-2 text-xs"
    >
      <span class="text-[hsl(var(--foreground))]">
        落盘网盘：自动匹配（当前：<strong>{{ topology.singleStorageAccount.value.name }}</strong> · {{ getDriveTypeLabel(topology.singleStorageAccount.value.drive_type) }}）
      </span>
      <button
        type="button"
        class="text-[11px] font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
        @click="accountAdvancedExpanded = true"
      >
        高级指定
      </button>
    </div>

    <div v-else class="space-y-2">
      <div
        v-if="isDanglingAccountChoice"
        data-testid="dangling-account-warning"
        class="rounded-xl border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-800 dark:text-amber-200"
      >
        原指定账号「{{ state.account_choice }}」已删除或已停用，建议切回「自动选择」或改选下方可用网盘账号。
      </div>
      <label class="block text-sm font-medium text-[hsl(var(--foreground))]">账号选择</label>
      <select v-model="state.account_choice" class="field-input">
        <option value="__AUTO__">自动选择（按全局网盘优先级或下方队列匹配）</option>
        <option v-for="acc in activeAccounts" :key="acc.name" :value="acc.name">
          {{ acc.name }}（{{ getDriveTypeLabel(acc.drive_type) }}）
        </option>
      </select>

      <!-- v3.3.1 (ROI-1): 自动选择时 0ms 渲染当前生效的全局网盘顺位胶囊 -->
      <div
        v-if="state.account_choice === '__AUTO__' && state.preferred_accounts.length === 0 && effectiveDriveOrderPills.length > 0"
        class="rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.25)] px-2.5 py-2 space-y-1.5"
      >
        <div class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
          当前自动生效顺位（继承网盘账号优先级）：
        </div>
        <div class="flex flex-wrap items-center gap-1.5">
          <template v-for="(pill, idx) in effectiveDriveOrderPills" :key="pill.key">
            <span
              class="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-medium"
              :class="
                pill.driveType === 'magnet'
                  ? 'border-amber-500/35 bg-amber-500/10 text-amber-700 dark:text-amber-300'
                  : 'border-[hsl(var(--primary)/0.3)] bg-[hsl(var(--primary)/0.08)] text-[hsl(var(--foreground))]'
              "
              :title="pill.accountName ? `账号：${pill.accountName}` : pill.label"
            >
              <span class="text-[10px] opacity-70">#{{ idx + 1 }}</span>
              <span>{{ pill.label }}</span>
            </span>
            <span v-if="idx < effectiveDriveOrderPills.length - 1" class="text-[10px] text-[hsl(var(--muted-foreground))]">→</span>
          </template>
        </div>
      </div>

      <!-- 多网盘优先队列（可选覆盖全局顺位） -->
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.18)] p-2.5 space-y-2">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <span class="text-xs font-medium text-[hsl(var(--foreground))]">
            单任务覆盖优先账号（可选）
          </span>
          <div v-if="availablePreferredAccounts.length > 0" class="flex items-center gap-1.5">
            <select
              v-model="preferredAccountPicker"
              class="h-7 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
              @change="addPreferredAccount()"
            >
              <option value="">+ 添加优先账号...</option>
              <option v-for="acc in availablePreferredAccounts" :key="acc.name" :value="acc.name">
                {{ acc.name }}（{{ getDriveTypeLabel(acc.drive_type) }}）
              </option>
            </select>
          </div>
        </div>
        <div v-if="state.preferred_accounts.length > 0" class="space-y-1.5">
          <div
            v-for="(accName, idx) in state.preferred_accounts"
            :key="accName"
            class="flex items-center justify-between gap-2 rounded-lg border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--background))] px-2.5 py-1.5 text-xs"
          >
            <div class="flex min-w-0 items-center gap-2">
              <span class="inline-flex h-5 min-w-5 items-center justify-center rounded-full bg-[hsl(var(--primary)/0.14)] px-1.5 text-[10px] font-semibold text-[hsl(var(--primary))]">
                #{{ idx + 1 }}
              </span>
              <span class="truncate font-medium text-[hsl(var(--foreground))]">{{ accName }}</span>
              <span v-if="accountDriveType(accName)" class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
                {{ getDriveTypeLabel(accountDriveType(accName)) }}
              </span>
            </div>
            <div class="flex shrink-0 items-center gap-0.5">
              <button
                type="button"
                class="rounded p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] disabled:opacity-35 cursor-pointer"
                :disabled="idx === 0"
                title="上移优先级"
                @click="movePreferredAccount(idx, -1)"
              >
                <ArrowUp class="h-3 w-3" />
              </button>
              <button
                type="button"
                class="rounded p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] disabled:opacity-35 cursor-pointer"
                :disabled="idx === state.preferred_accounts.length - 1"
                title="下移优先级"
                @click="movePreferredAccount(idx, 1)"
              >
                <ArrowDown class="h-3 w-3" />
              </button>
              <button
                type="button"
                class="rounded p-1 text-[hsl(var(--muted-foreground))] hover:bg-red-500/15 hover:text-red-500 cursor-pointer"
                title="移除"
                @click="removePreferredAccount(idx)"
              >
                <X class="h-3 w-3" />
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 保存路径 -->
    <div>
      <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">
        保存路径 <span class="text-red-500">*</span>
      </label>
      <div class="flex gap-2">
        <Input v-model="state.savepath" placeholder="网盘保存路径，如 /转存目录/作品名(年份)" class="flex-1" />
        <Button
          v-if="state.tmdb_id || state.taskname.trim()"
          variant="outline"
          size="sm"
          title="根据账号默认目录 / 监控源与 TMDB 分类重新推荐保存路径"
          @click="triggerAutoFillSavepath(true)"
        >
          <Sparkles class="h-3.5 w-3.5 mr-1 text-amber-500" />
          推荐路径
        </Button>
        <Button variant="outline" size="sm" @click="openPathBrowser">
          <FolderOpen class="h-4 w-4 mr-1" />
          浏览
        </Button>
      </div>
      <div
        v-if="savepathCandidates.transfer || savepathCandidates.library"
        class="mt-2 flex flex-wrap gap-1.5"
      >
        <button
          v-if="savepathCandidates.transfer"
          type="button"
          class="inline-flex max-w-full items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11px] transition cursor-pointer"
          :class="
            normalizeSavepath(state.savepath) === savepathCandidates.transfer.path
              ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.1)] text-[hsl(var(--primary))] font-medium'
              : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] text-[hsl(var(--muted-foreground))] hover:border-[hsl(var(--primary)/0.5)] hover:text-[hsl(var(--foreground))]'
          "
          :title="`来源：${savepathCandidates.transfer.source}（点击切换并记住偏好）`"
          @click="applySavepathCandidate('transfer', true)"
        >
          <span class="shrink-0">📥 落转存目录</span>
          <span class="truncate font-mono opacity-85">{{ savepathCandidates.transfer.path }}</span>
          <span class="shrink-0 rounded bg-black/5 px-1 text-[10px] dark:bg-white/10">
            {{ savepathCandidates.transfer.source }}
          </span>
        </button>
        <button
          v-if="savepathCandidates.library"
          type="button"
          class="inline-flex max-w-full items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11px] transition cursor-pointer"
          :class="
            normalizeSavepath(state.savepath) === savepathCandidates.library.path
              ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.1)] text-[hsl(var(--primary))] font-medium'
              : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] text-[hsl(var(--muted-foreground))] hover:border-[hsl(var(--primary)/0.5)] hover:text-[hsl(var(--foreground))]'
          "
          :title="`来源：${savepathCandidates.library.source}（点击切换并记住偏好）`"
          @click="applySavepathCandidate('library', true)"
        >
          <span class="shrink-0">🎬 直达媒体库</span>
          <span class="truncate font-mono opacity-85">{{ savepathCandidates.library.path }}</span>
          <span class="shrink-0 rounded bg-black/5 px-1 text-[10px] dark:bg-white/10">
            {{ savepathCandidates.library.source }}
          </span>
        </button>
      </div>
    </div>
  </section>

  <!-- ===== 底部默认折叠：高级手动指定 1 条固定分享链接（可选） ===== -->
  <section class="modal-inset rounded-2xl px-3.5 py-2.5 space-y-2.5">
    <button
      type="button"
      class="flex w-full items-center justify-between gap-2 text-left text-xs font-medium text-[hsl(var(--foreground))] cursor-pointer"
      @click="fixedShareLinkOpen = !fixedShareLinkOpen"
    >
      <span class="flex items-center gap-1.5">
        <component :is="fixedShareLinkOpen ? ChevronUp : ChevronDown" class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
        高级：手动指定 1 条固定分享链接（可选）
      </span>
      <span v-if="state.shareurl.trim()" class="rounded-full bg-[hsl(var(--primary)/0.12)] px-2 py-0.5 text-[10px] text-[hsl(var(--primary))]">
        已指定
      </span>
    </button>

    <div v-if="fixedShareLinkOpen" class="space-y-2.5 pt-1">
      <div>
        <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">
          分享链接（留空则完全依赖智能搜源自动匹配）
          <span
            v-if="state.shareurl.trim() && mainLinkStatus !== 'unknown'"
            class="ml-1.5 rounded-full border px-1.5 py-0.5 text-[10px] font-normal"
            :class="statusClass(mainLinkStatus)"
            :title="mainLinkReason || ''"
          >
            {{ statusLabel(mainLinkStatus) }}
          </span>
        </label>
        <div class="flex gap-2">
          <Input v-model="state.shareurl" placeholder="粘贴单条分享链接，或留空交由智能搜源..." class="flex-1 text-xs" />
          <Button variant="outline" size="sm" :disabled="!state.shareurl.trim() || previewing" title="预览分享内容" @click="handlePreview">
            <Loader2 v-if="previewing" class="h-4 w-4 animate-spin" />
            <Eye v-else class="h-4 w-4" />
          </Button>
        </div>
      </div>

      <div v-if="previewError" class="rounded-md bg-red-50 p-2.5 text-xs text-red-600 dark:bg-red-950/30 dark:text-red-400">
        {{ previewError }}
      </div>
      <div v-if="previewHint || previewItems.length > 0" class="flex items-center gap-2">
        <p class="text-xs text-[hsl(var(--muted-foreground))]">
          {{ previewHint || `已预览 ${previewTotal} 个文件` }}
        </p>
        <button type="button" class="text-xs text-[hsl(var(--primary))] hover:underline cursor-pointer" @click="showPreviewModal = true">
          查看详情
        </button>
      </div>

      <!-- 仅编辑老多源任务时只读回显存量备链 + 一键清空 -->
      <div v-if="isEditing && backupLinks.length > 0" class="space-y-1.5 rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--background)/0.6)] p-2.5">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <span class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
            存量历史备链（只读 · {{ backupLinks.length }} 条）
          </span>
          <Button size="sm" variant="ghost" class="h-6 px-2 text-[11px] text-rose-600 hover:text-rose-700" @click="clearLegacyShareLinks">
            <Trash2 class="mr-1 h-3 w-3" />
            一键清空旧备链
          </Button>
        </div>
        <div
          v-for="(row, idx) in backupLinks"
          :key="idx"
          class="flex items-center justify-between gap-2 rounded-lg border border-[hsl(var(--border)/0.6)] px-2 py-1 text-[11px]"
        >
          <span class="truncate font-mono text-[hsl(var(--muted-foreground))]" :title="row.url">{{ row.url }}</span>
          <button type="button" class="shrink-0 rounded p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer" title="预览内容" @click="openBackupPreview(row)">
            <Eye class="h-3 w-3" />
          </button>
        </div>
      </div>
    </div>
  </section>
</template>
