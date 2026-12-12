<script setup lang="ts">
import { ref, watch } from 'vue'
import { CheckCircle2, Film, Loader2, PlusCircle, RefreshCw, X } from 'lucide-vue-next'
import BaseModal from '@/components/ui/BaseModal.vue'
import { Button } from '@/components/ui/button'
import {
  createTaskFromDoubanItem,
  fetchDoubanSubItems,
  type DoubanSub,
} from '@/api/extensionsHub'
import {
  createTaskFromExtendedSubItem,
  fetchRssSubItems,
  type KeywordSubscriptionItem,
  type RssSubscriptionItem,
  type TmdbSubscriptionItem,
} from '@/api/opsCenter'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'

export type PreviewSubTarget =
  | { source: 'douban'; item: DoubanSub }
  | { source: 'keyword'; item: KeywordSubscriptionItem }
  | { source: 'rss'; item: RssSubscriptionItem }
  | { source: 'tmdb'; item: TmdbSubscriptionItem }

interface PreviewEntry {
  key: string
  title: string
  subtitle: string
  statusText: string
  taskId: number | null
  doubanItemId?: number
  rssItemId?: number
  tmdbId?: number | null
  mediaType?: string
  shareurl?: string | null
  matchIndex?: number
}

const props = defineProps<{
  open: boolean
  target: PreviewSubTarget | null
  canWrite: boolean
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'updated'): void
}>()

const { toast } = useToast()
const loading = ref(false)
const busyKey = ref<string | null>(null)
const entries = ref<PreviewEntry[]>([])

async function loadEntries() {
  const t = props.target
  if (!t) {
    entries.value = []
    return
  }
  loading.value = true
  try {
    if (t.source === 'douban') {
      const list = await fetchDoubanSubItems(t.item.id)
      entries.value = (list || []).map((it) => ({
        key: `douban:${it.id}`,
        title: it.title,
        subtitle: [
          it.year ? `${it.year} 年` : '',
          it.rating ? `评分 ${it.rating}` : '',
          it.media_type === 'movie' ? '电影' : it.media_type === 'tv' ? '剧集' : '',
        ].filter(Boolean).join(' · '),
        statusText: it.linked_task_id ? `已关联任务 #${it.linked_task_id}` : it.status || '待转追剧',
        taskId: it.linked_task_id ?? null,
        doubanItemId: it.id,
        tmdbId: it.tmdb_id,
        mediaType: it.media_type || 'tv',
      }))
    } else if (t.source === 'rss') {
      const list = await fetchRssSubItems(t.item.id, 80)
      entries.value = (list || []).map((it) => ({
        key: `rss:${it.id}`,
        title: it.title,
        subtitle: [it.published_at || '', it.link || ''].filter(Boolean).join(' · '),
        statusText: it.task_id ? `已关联任务 #${it.task_id}` : it.error_message || it.status || '待转追剧',
        taskId: it.task_id ?? null,
        rssItemId: it.id,
        mediaType: 'tv',
      }))
    } else if (t.source === 'keyword') {
      const list = Array.isArray(t.item.last_matches) ? t.item.last_matches : []
      entries.value = list.map((it, idx) => ({
        key: `kw:${idx}:${it.shareurl || it.taskname}`,
        title: String(it.taskname || '未命名资源'),
        subtitle: [it.source ? `来源 ${it.source}` : '', it.datetime || '', it.shareurl || ''].filter(Boolean).join(' · '),
        statusText: it.task_id ? `已关联任务 #${it.task_id}` : '未建任务',
        taskId: it.task_id ? Number(it.task_id) : null,
        shareurl: it.shareurl || null,
        mediaType: 'tv',
        matchIndex: idx,
      }))
    } else if (t.source === 'tmdb') {
      const list = Array.isArray(t.item.last_items) ? t.item.last_items : []
      entries.value = list.map((it, idx) => ({
        key: `tmdb:${it.tmdb_id || idx}`,
        title: String(it.title || '未命名影片'),
        subtitle: [
          it.year ? `${it.year} 年` : '',
          it.vote_average ? `TMDB ${Number(it.vote_average).toFixed(1)} 分` : '',
          it.media_type === 'movie' ? '电影' : '剧集',
        ].filter(Boolean).join(' · '),
        statusText: it.task_id ? `已关联任务 #${it.task_id}` : '未建任务',
        taskId: it.task_id ? Number(it.task_id) : null,
        tmdbId: it.tmdb_id ? Number(it.tmdb_id) : null,
        mediaType: String(it.media_type || 'tv'),
      }))
    }
  } catch (e) {
    toast.error(extractErrorMessage(e, '加载已匹配剧集失败'))
  } finally {
    loading.value = false
  }
}

async function handleCreateTask(entry: PreviewEntry) {
  const t = props.target
  if (!t || !props.canWrite || busyKey.value) return
  busyKey.value = entry.key
  try {
    let res: { ok: boolean; task_id: number | null; message: string }
    if (t.source === 'douban' && entry.doubanItemId) {
      res = await createTaskFromDoubanItem(entry.doubanItemId)
    } else if (t.source === 'keyword' || t.source === 'rss' || t.source === 'tmdb') {
      res = await createTaskFromExtendedSubItem({
        source: t.source,
        subscription_id: t.item.id,
        title: entry.title,
        media_type: entry.mediaType || 'tv',
        tmdb_id: entry.tmdbId ?? null,
        shareurl: entry.shareurl ?? null,
        rss_item_id: entry.rssItemId ?? null,
        match_index: entry.matchIndex ?? null,
      })
    } else {
      return
    }
    if (res.ok && res.task_id) {
      entry.taskId = res.task_id
      entry.statusText = `已关联任务 #${res.task_id}`
      toast.success(res.message || `已转为追剧任务 #${res.task_id}`)
      emit('updated')
    } else {
      toast.error(res.message || '未能转为追剧任务')
    }
  } catch (e) {
    toast.error(extractErrorMessage(e, '转为追剧任务失败'))
  } finally {
    busyKey.value = null
  }
}

watch(
  () => [props.open, props.target] as const,
  ([isOpen]) => {
    if (isOpen) void loadEntries()
  },
  { immediate: true },
)
</script>

<template>
  <BaseModal
    :open="open"
    hide-header
    width="max-w-2xl"
    z-class="z-[86]"
    aria-label="已匹配剧集预览"
    @close="emit('close')"
  >
    <div class="modal-header flex items-center justify-between gap-3 px-5 py-4 sm:px-6">
      <div class="flex min-w-0 items-center gap-2.5">
        <span class="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-[hsl(var(--primary)/0.12)] text-[hsl(var(--primary))]">
          <Film class="h-4 w-4" />
        </span>
        <div class="min-w-0">
          <h3 class="truncate text-base font-semibold text-[hsl(var(--foreground))]">
            已匹配剧集预览 · {{ target?.item.name || '' }}
          </h3>
          <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
            共 {{ entries.length }} 条记录；未建任务的条目可一键转为追剧任务
          </p>
        </div>
      </div>
      <div class="flex items-center gap-1">
        <Button size="sm" variant="ghost" class="h-8 w-8 p-0" :disabled="loading" @click="loadEntries">
          <RefreshCw class="h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
        </Button>
        <button
          type="button"
          class="flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] cursor-pointer"
          aria-label="关闭"
          @click="emit('close')"
        >
          <X class="h-4 w-4" />
        </button>
      </div>
    </div>

    <div class="flex-1 overflow-y-auto px-5 py-4 sm:px-6">
      <div v-if="loading" class="flex items-center justify-center py-12 text-xs text-[hsl(var(--muted-foreground))]">
        <Loader2 class="mr-2 h-4 w-4 animate-spin" />
        正在加载已匹配剧集...
      </div>
      <div v-else-if="!entries.length" class="py-12 text-center text-xs text-[hsl(var(--muted-foreground))]">
        暂无已匹配记录，请先点击该订阅右侧「立即同步 / 搜索 / 抓取」。
      </div>
      <div v-else class="divide-y divide-[hsl(var(--border)/0.65)] rounded-xl border border-[hsl(var(--border)/0.75)] overflow-hidden">
        <div
          v-for="entry in entries"
          :key="entry.key"
          class="flex flex-wrap items-center justify-between gap-3 px-3.5 py-2.5 text-xs hover:bg-[hsl(var(--muted)/0.22)]"
        >
          <div class="min-w-0 flex-1">
            <div class="truncate font-medium text-[hsl(var(--foreground))]" :title="entry.title">{{ entry.title }}</div>
            <div v-if="entry.subtitle" class="mt-0.5 truncate text-[11px] text-[hsl(var(--muted-foreground))]" :title="entry.subtitle">
              {{ entry.subtitle }}
            </div>
          </div>
          <div class="flex shrink-0 items-center gap-2">
            <span
              v-if="entry.taskId"
              class="inline-flex items-center gap-1 rounded-full bg-emerald-500/12 px-2.5 py-0.5 text-[11px] font-medium text-emerald-700 dark:text-emerald-300"
            >
              <CheckCircle2 class="h-3 w-3" />
              已建任务 #{{ entry.taskId }}
            </span>
            <Button
              v-else-if="canWrite"
              size="sm"
              variant="outline"
              class="h-7 rounded-full px-2.5 text-[11px]"
              :disabled="busyKey === entry.key"
              @click="handleCreateTask(entry)"
            >
              <Loader2 v-if="busyKey === entry.key" class="mr-1 h-3 w-3 animate-spin" />
              <PlusCircle v-else class="mr-1 h-3 w-3" />
              转为追剧任务
            </Button>
            <span v-else class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ entry.statusText }}</span>
          </div>
        </div>
      </div>
    </div>

    <div class="modal-footer flex items-center justify-end px-5 py-3 sm:px-6">
      <Button variant="outline" size="sm" class="rounded-full" @click="emit('close')">关闭</Button>
    </div>
  </BaseModal>
</template>
