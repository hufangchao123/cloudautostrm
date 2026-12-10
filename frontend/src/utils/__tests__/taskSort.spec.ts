import { describe, expect, it } from 'vitest'
import {
  DEFAULT_TASK_SORT_MODE,
  TASKS_SORT_MODE_KEY,
  readInitialTaskSortMode,
  sortDramaTasks,
  type SortableTaskItem,
} from '../taskSort'

describe('taskSort (v2.61.3 WP-2.1)', () => {
  it('defaults to created (fixed ID descending) when no saved preference exists', () => {
    const emptyStorage = { getItem: () => null }
    expect(DEFAULT_TASK_SORT_MODE).toBe('created')
    expect(readInitialTaskSortMode(emptyStorage)).toBe('created')
  })

  it('reads persisted valid sort preferences including id_asc and falls back on invalid value', () => {
    expect(
      readInitialTaskSortMode({
        getItem: (k: string) => (k === TASKS_SORT_MODE_KEY ? 'id_asc' : null),
      }),
    ).toBe('id_asc')
    expect(
      readInitialTaskSortMode({
        getItem: (k: string) => (k === TASKS_SORT_MODE_KEY ? 'recent' : null),
      }),
    ).toBe('recent')
    expect(
      readInitialTaskSortMode({
        getItem: () => 'unknown_mode',
      }),
    ).toBe('created')
  })

  it('keeps task positions 100% stable in created and id_asc modes after execution timestamps update', () => {
    const baseTasks: SortableTaskItem[] = [
      { id: 10, taskname: '剧集A', updated_at: '2026-12-01T08:00:00Z', executions: [{ started_at: '2026-12-01T08:00:00Z' }] },
      { id: 30, taskname: '剧集C', updated_at: '2026-12-02T08:00:00Z', executions: [{ started_at: '2026-12-02T08:00:00Z' }] },
      { id: 20, taskname: '剧集B', updated_at: '2026-12-03T08:00:00Z', executions: [{ started_at: '2026-12-03T08:00:00Z' }] },
    ]
    const activeCat = () => 'active' as const

    const createdBefore = sortDramaTasks(baseTasks, 'created', activeCat).map((t) => t.id)
    const ascBefore = sortDramaTasks(baseTasks, 'id_asc', activeCat).map((t) => t.id)
    expect(createdBefore).toEqual([30, 20, 10])
    expect(ascBefore).toEqual([10, 20, 30])

    // Simulate executing task 10 so its updated_at & executions[0].started_at jump ahead
    const afterRun: SortableTaskItem[] = baseTasks.map((t) =>
      t.id === 10
        ? {
            ...t,
            updated_at: '2026-12-10T18:00:00Z',
            executions: [{ started_at: '2026-12-10T18:00:00Z' }],
          }
        : t,
    )

    expect(sortDramaTasks(afterRun, 'created', activeCat).map((t) => t.id)).toEqual(createdBefore)
    expect(sortDramaTasks(afterRun, 'id_asc', activeCat).map((t) => t.id)).toEqual(ascBefore)
    // Contrast: recent mode intentionally moves task 10 to the top
    expect(sortDramaTasks(afterRun, 'recent', activeCat).map((t) => t.id)).toEqual([10, 20, 30])
  })
})
