<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { CornerDownLeft, Search, X } from 'lucide-vue-next'
import { TASK_READ } from '@/constants/permissions'
import { filterQuickCommands, type QuickCommandEntry } from '@/constants/quickCommands'
import { hasPermission } from '@/lib/permission'
import { useAuthStore } from '@/stores/auth'

const router = useRouter()
const authStore = useAuthStore()

const open = ref(false)
const query = ref('')
const activeIndex = ref(0)
const inputRef = ref<HTMLInputElement | null>(null)
const canReadTasks = computed(() => hasPermission(TASK_READ, authStore.permissions))

const filteredCommands = computed(() => filterQuickCommands(query.value, authStore.permissions))

const groupedCommands = computed(() => {
  const groups: Array<{ name: string; items: Array<{ item: QuickCommandEntry; flatIndex: number }> }> = []
  const map = new Map<string, Array<{ item: QuickCommandEntry; flatIndex: number }>>()
  filteredCommands.value.forEach((item, flatIndex) => {
    let arr = map.get(item.group)
    if (!arr) {
      arr = []
      map.set(item.group, arr)
      groups.push({ name: item.group, items: arr })
    }
    arr.push({ item, flatIndex })
  })
  return groups
})

watch(filteredCommands, () => {
  activeIndex.value = 0
})

function openPalette() {
  open.value = true
  query.value = ''
  activeIndex.value = 0
  // Desktop auto-focuses for instant keyboard navigation; mobile avoids forced keyboard/zoom jump
  if (typeof window !== 'undefined' && window.innerWidth >= 640) {
    nextTick(() => inputRef.value?.focus())
  }
}

function closePalette() {
  open.value = false
}

function selectCommand(item: QuickCommandEntry) {
  closePalette()
  void router.push(item.to)
}

function searchDiscoverFallback() {
  if (!canReadTasks.value) return
  const q = query.value.trim()
  closePalette()
  if (q) {
    void router.push({ path: '/discover', query: { q } })
  } else {
    void router.push('/discover')
  }
}

function handlePaletteKeydown(e: KeyboardEvent) {
  if (e.isComposing || e.keyCode === 229) return
  if (e.key === 'Escape') {
    e.preventDefault()
    closePalette()
    return
  }
  const total = filteredCommands.value.length
  if (e.key === 'ArrowDown') {
    e.preventDefault()
    if (total > 0) activeIndex.value = (activeIndex.value + 1) % total
  } else if (e.key === 'ArrowUp') {
    e.preventDefault()
    if (total > 0) activeIndex.value = (activeIndex.value - 1 + total) % total
  } else if (e.key === 'Enter') {
    e.preventDefault()
    const picked = filteredCommands.value[activeIndex.value]
    if (picked) selectCommand(picked)
    else if (query.value.trim() && canReadTasks.value) searchDiscoverFallback()
  }
}

function handleGlobalKeydown(e: KeyboardEvent) {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault()
    if (open.value) closePalette()
    else openPalette()
  }
}

function handleCustomOpen() {
  openPalette()
}

onMounted(() => {
  window.addEventListener('keydown', handleGlobalKeydown)
  window.addEventListener('cloudautostrm:open-command-palette', handleCustomOpen)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleGlobalKeydown)
  window.removeEventListener('cloudautostrm:open-command-palette', handleCustomOpen)
})
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="fixed inset-0 z-[90] flex items-start justify-center bg-black/55 px-3 pt-[max(1rem,env(safe-area-inset-top))] backdrop-blur-xs sm:px-4 sm:pt-[10vh]"
      @click.self="closePalette"
    >
      <div
        class="glass-dock-sheet w-full max-w-[92vw] overflow-hidden rounded-[20px] sm:max-w-xl sm:rounded-[22px]"
        @keydown="handlePaletteKeydown"
      >
        <!-- Search bar -->
        <div class="flex items-center gap-2 border-b border-[hsl(var(--border))] px-3.5 py-2.5 sm:gap-2.5 sm:px-4 sm:py-3">
          <Search class="h-4 w-4 shrink-0 text-[hsl(var(--primary))]" />
          <input
            ref="inputRef"
            v-model="query"
            type="text"
            inputmode="search"
            enterkeyhint="go"
            placeholder="搜功能、设置或影视（如：刮削、夸克、企微）"
            class="min-w-0 flex-1 bg-transparent text-[16px] leading-snug text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground))] focus:outline-none sm:text-sm"
          />
          <button
            v-if="query"
            type="button"
            class="rounded-full p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
            aria-label="清空搜索"
            @click="query = ''"
          >
            <X class="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            class="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-[hsl(var(--foreground)/0.08)] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] sm:hidden"
            aria-label="关闭快捷搜索"
            @click="closePalette"
          >
            <X class="h-4 w-4" />
          </button>
          <kbd class="hidden rounded border border-[hsl(var(--border))] bg-[hsl(var(--muted))] px-1.5 py-0.5 font-mono text-[10px] text-[hsl(var(--muted-foreground))] sm:inline">
            ESC
          </kbd>
        </div>

        <!-- Results -->
        <div class="max-h-[46dvh] overflow-y-auto overscroll-contain p-1.5 space-y-2 sm:max-h-[58vh] sm:p-2 sm:space-y-2.5">
          <template v-if="groupedCommands.length">
            <div v-for="grp in groupedCommands" :key="grp.name" class="space-y-0.5">
              <div class="px-2.5 py-0.5 text-[10.5px] font-semibold tracking-wider text-[hsl(var(--muted-foreground))] sm:py-1">
                {{ grp.name }}
              </div>
              <button
                v-for="{ item, flatIndex } in grp.items"
                :key="item.id"
                type="button"
                class="flex w-full items-center gap-2.5 rounded-xl px-2.5 py-1.5 text-left transition-colors cursor-pointer sm:gap-3 sm:px-3 sm:py-2"
                :class="
                  flatIndex === activeIndex
                    ? 'bg-[hsl(var(--primary)/0.14)] text-[hsl(var(--foreground))]'
                    : 'text-[hsl(var(--foreground)/0.88)] hover:bg-[hsl(var(--accent)/0.7)]'
                "
                @mouseenter="activeIndex = flatIndex"
                @click="selectCommand(item)"
              >
                <span
                  class="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg border sm:h-8 sm:w-8"
                  :class="
                    flatIndex === activeIndex
                      ? 'border-[hsl(var(--primary)/0.4)] bg-[hsl(var(--primary)/0.15)] text-[hsl(var(--primary))]'
                      : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.45)] text-[hsl(var(--muted-foreground))]'
                  "
                >
                  <component :is="item.icon" class="h-3.5 w-3.5 sm:h-4 sm:w-4" />
                </span>
                <div class="min-w-0 flex-1">
                  <div class="truncate text-xs font-medium">{{ item.label }}</div>
                  <div class="truncate text-[11px] text-[hsl(var(--muted-foreground))]">{{ item.desc }}</div>
                </div>
                <CornerDownLeft
                  v-if="flatIndex === activeIndex"
                  class="hidden h-3.5 w-3.5 shrink-0 text-[hsl(var(--primary))] sm:inline"
                />
              </button>
            </div>
          </template>

          <div v-else class="px-4 py-6 text-center space-y-3 sm:py-8">
            <div class="text-xs text-[hsl(var(--muted-foreground))]">
              未找到匹配「{{ query }}」的功能入口
            </div>
            <button
              type="button"
              class="inline-flex items-center gap-1.5 rounded-lg border border-[hsl(var(--primary)/0.4)] bg-[hsl(var(--primary)/0.1)] px-3 py-1.5 text-xs font-medium text-[hsl(var(--primary))] hover:bg-[hsl(var(--primary)/0.18)] cursor-pointer"
              @click="searchDiscoverFallback"
            >
              <Search class="h-3.5 w-3.5" />
              在「影视发现」中搜索「{{ query }}」
            </button>
          </div>
        </div>

        <!-- Footer hint (desktop keyboard hints; mobile stays compact) -->
        <div class="hidden flex-wrap items-center justify-between gap-2 border-t border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] px-4 py-2 text-[11px] text-[hsl(var(--muted-foreground))] sm:flex">
          <div class="flex items-center gap-3">
            <span><kbd class="font-mono">↑↓</kbd> 切换</span>
            <span><kbd class="font-mono">Enter</kbd> 直达</span>
            <span><kbd class="font-mono">Ctrl+K</kbd> 随时呼出</span>
          </div>
          <span>共 {{ filteredCommands.length }} 项直达入口</span>
        </div>
      </div>
    </div>
  </Teleport>
</template>
