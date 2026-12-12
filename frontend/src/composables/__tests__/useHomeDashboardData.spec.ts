import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { effectScope, ref } from 'vue'
import type { TaskItem } from '@/types/tasks'

const mockTasksRef = ref<TaskItem[]>([])
const mockFetchDramaOverview = vi.fn()
const mockFetchCapacityOverview = vi.fn()
const mockFetchSystemOverview = vi.fn()
const mockFetchTMDBDetail = vi.fn()
const mockRefreshDriveAccountProfiles = vi.fn()

vi.mock('@/api/dashboard', () => ({
  fetchDramaOverview: mockFetchDramaOverview,
  fetchCapacityOverview: mockFetchCapacityOverview,
  fetchSystemOverview: mockFetchSystemOverview,
}))

vi.mock('@/api/extensions', () => ({
  refreshDriveAccountProfiles: mockRefreshDriveAccountProfiles,
}))

vi.mock('@/api/media', () => ({
  fetchTMDBDetail: mockFetchTMDBDetail,
}))

vi.mock('@/hooks/queries/tasks', () => ({
  useTasksQuery: () => ({ data: mockTasksRef }),
}))

vi.mock('@/stores/auth', () => ({
  useAuthStore: () => ({ permissions: ['task:read'] }),
}))

function todayBeijing(): string {
  return new Intl.DateTimeFormat('en-CA', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).format(new Date())
}

function makeTask(id: number, extra: Partial<TaskItem> = {}): TaskItem {
  return {
    id,
    taskname: `剧集-${id}`,
    task_type: 'drama',
    enabled: true,
    tmdb_id: 1000 + id,
    tmdb_media_type: 'tv',
    tmdb_poster_path: null,
    tmdb_next_air_date: null,
    ...extra,
  } as TaskItem
}

describe('useHomeDashboardData (v2.63.0 WP-2.1)', () => {
  beforeEach(() => {
    vi.resetModules()
    mockTasksRef.value = []
    mockFetchDramaOverview.mockReset().mockResolvedValue({
      summary: { monthly_success_count: 5, success_rate: 0.9 },
      recent_failures: [],
    })
    mockFetchCapacityOverview.mockReset().mockResolvedValue({
      summary: { usage_ratio: 0.5, total_used_space: 1024 },
    })
    mockFetchSystemOverview.mockReset().mockResolvedValue({ ok: true })
    mockFetchTMDBDetail.mockReset()
    mockRefreshDriveAccountProfiles.mockReset().mockResolvedValue({})
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('reads cached tmdb_poster_path and tmdb_next_air_date without triggering fetchTMDBDetail waterfall', async () => {
    const today = todayBeijing()
    mockTasksRef.value = [
      makeTask(1, {
        tmdb_id: 101,
        tmdb_poster_path: '/cached-poster-1.jpg',
        tmdb_next_air_date: today,
      }),
      makeTask(2, {
        tmdb_id: 102,
        tmdb_poster_path: '/cached-poster-2.jpg',
        tmdb_next_air_date: '2099-01-01',
      }),
      makeTask(3, {
        tmdb_id: 103,
        tmdb_poster_path: null,
        tmdb_next_air_date: today,
      }),
    ]

    const { useHomeDashboardData } = await import('../useHomeDashboardData')
    const scope = effectScope()
    const dash = scope.run(() => useHomeDashboardData())!

    await dash.ensureLoaded()
    // Repeated ensureLoaded should be idempotent and not duplicate /api/overview calls
    await dash.ensureLoaded()

    expect(mockFetchTMDBDetail).not.toHaveBeenCalled()
    expect(mockFetchSystemOverview).toHaveBeenCalledTimes(1)
    expect(dash.posterUrlForTask(mockTasksRef.value[0])).toBe(
      'https://image.tmdb.org/t/p/w154/cached-poster-1.jpg',
    )
    expect(dash.posterUrlForTask(mockTasksRef.value[1])).toBe(
      'https://image.tmdb.org/t/p/w154/cached-poster-2.jpg',
    )
    expect(dash.posterUrlForTask(mockTasksRef.value[2])).toBe('')
    expect(dash.todayUpdateCount.value).toBe(2)

    scope.stop()
  })

  it('falls back to fetchTMDBDetail only for tv tasks missing both cached poster and next_air_date', async () => {
    const today = todayBeijing()
    mockTasksRef.value = [
      makeTask(1, {
        tmdb_id: 201,
        tmdb_poster_path: '/already-cached.jpg',
        tmdb_next_air_date: null,
      }),
      makeTask(2, {
        tmdb_id: 202,
        tmdb_media_type: 'tv',
        tmdb_poster_path: null,
        tmdb_next_air_date: null,
      }),
      makeTask(3, {
        tmdb_id: 203,
        tmdb_media_type: 'movie',
        tmdb_poster_path: null,
        tmdb_next_air_date: null,
      }),
    ]

    mockFetchTMDBDetail.mockResolvedValueOnce({
      data: {
        poster_path: '/fallback-poster.jpg',
        next_episode_to_air: { air_date: today },
      },
    })

    const { useHomeDashboardData } = await import('../useHomeDashboardData')
    const scope = effectScope()
    const dash = scope.run(() => useHomeDashboardData())!

    await dash.ensureLoaded()

    expect(mockFetchTMDBDetail).toHaveBeenCalledTimes(1)
    expect(mockFetchTMDBDetail).toHaveBeenCalledWith('tv', 202)
    expect(dash.posterUrlForTask(mockTasksRef.value[0])).toBe(
      'https://image.tmdb.org/t/p/w154/already-cached.jpg',
    )
    expect(dash.posterUrlForTask(mockTasksRef.value[1])).toBe(
      'https://image.tmdb.org/t/p/w154/fallback-poster.jpg',
    )
    expect(dash.todayUpdateCount.value).toBe(1)

    scope.stop()
  })
})
