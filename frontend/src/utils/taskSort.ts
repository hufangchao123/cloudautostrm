export const TASKS_SORT_MODE_KEY = 'cloudautostrm_tasks_sort_mode_v1'

export type TaskSortMode = 'created' | 'id_asc' | 'recent' | 'broken_first' | 'name'

export const DEFAULT_TASK_SORT_MODE: TaskSortMode = 'created'

export const VALID_TASK_SORT_MODES: readonly TaskSortMode[] = [
  'created',
  'id_asc',
  'recent',
  'broken_first',
  'name',
]

export type SortableTaskCategory = 'active' | 'ended' | 'disabled'

export interface SortableTaskItem {
  id: number
  taskname: string
  shareurl_ban?: string | null
  updated_at?: string | null
  executions?: Array<{ started_at?: string | null }> | null
}

const CATEGORY_ORDER: Record<SortableTaskCategory, number> = {
  active: 0,
  ended: 1,
  disabled: 2,
}

export function isValidTaskSortMode(value: unknown): value is TaskSortMode {
  return typeof value === 'string' && (VALID_TASK_SORT_MODES as readonly string[]).includes(value)
}

export function readInitialTaskSortMode(
  storage?: Pick<Storage, 'getItem'> | null,
): TaskSortMode {
  try {
    const store = storage === undefined ? (typeof localStorage !== 'undefined' ? localStorage : null) : storage
    const v = store?.getItem(TASKS_SORT_MODE_KEY)
    if (isValidTaskSortMode(v)) return v
  } catch {
    // 忽略隐私模式存储限制
  }
  return DEFAULT_TASK_SORT_MODE
}

function getLastActivityTs(t: SortableTaskItem): number {
  const execTs = t.executions?.[0]?.started_at ? Date.parse(t.executions[0].started_at) : 0
  const updTs = t.updated_at ? Date.parse(t.updated_at) : 0
  return Math.max(Number.isFinite(execTs) ? execTs : 0, Number.isFinite(updTs) ? updTs : 0, t.id)
}

export function sortDramaTasks<T extends SortableTaskItem>(
  tasks: readonly T[],
  mode: TaskSortMode,
  getCategory: (task: T) => SortableTaskCategory,
): T[] {
  return [...tasks].sort((a, b) => {
    if (mode === 'broken_first') {
      const ba = a.shareurl_ban ? 0 : 1
      const bb = b.shareurl_ban ? 0 : 1
      if (ba !== bb) return ba - bb
    }
    const catDiff = CATEGORY_ORDER[getCategory(a)] - CATEGORY_ORDER[getCategory(b)]
    if (catDiff !== 0) return catDiff
    if (mode === 'created') return b.id - a.id
    if (mode === 'id_asc') return a.id - b.id
    if (mode === 'name') return a.taskname.localeCompare(b.taskname, 'zh-CN')
    const actDiff = getLastActivityTs(b) - getLastActivityTs(a)
    if (actDiff !== 0) return actDiff
    return b.id - a.id
  })
}
