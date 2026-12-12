import { onBeforeUnmount } from 'vue'
import { useConfirmDialog } from '@/composables/useConfirmDialog'

type DirtyChecker = () => boolean
type DirtyDiscardHandler = () => void

interface DirtyEntry {
  isDirty: DirtyChecker
  onDiscard?: DirtyDiscardHandler
}

const activeCheckers = new Map<symbol, DirtyEntry>()

export function registerSettingsDirtyChecker(checker: DirtyChecker, onDiscard?: DirtyDiscardHandler) {
  const token = Symbol('settings-dirty')
  activeCheckers.set(token, { isDirty: checker, onDiscard })
  onBeforeUnmount(() => {
    activeCheckers.delete(token)
  })
  return () => {
    activeCheckers.delete(token)
  }
}

export function hasAnyDirtySettings(): boolean {
  for (const entry of activeCheckers.values()) {
    try {
      if (entry.isDirty()) return true
    } catch {
      // ignore
    }
  }
  return false
}

export function discardAllDirtySettings(): void {
  for (const entry of activeCheckers.values()) {
    try {
      if (entry.isDirty()) {
        entry.onDiscard?.()
      }
    } catch {
      // ignore
    }
  }
}

export function useSettingsDirtyGuard() {
  const { confirm } = useConfirmDialog()

  async function confirmLeaveIfDirty(customDesc?: string): Promise<boolean> {
    if (!hasAnyDirtySettings()) return true
    const ok = await confirm({
      title: '当前页面有未保存的配置改动',
      description: customDesc || '切换分区或离开页面将丢失尚未保存的修改，确认继续吗？',
      confirmText: '放弃改动并继续',
      cancelText: '留下继续编辑',
      variant: 'destructive',
    })
    if (ok) {
      discardAllDirtySettings()
    }
    return ok
  }

  return {
    hasAnyDirtySettings,
    discardAllDirtySettings,
    confirmLeaveIfDirty,
  }
}
