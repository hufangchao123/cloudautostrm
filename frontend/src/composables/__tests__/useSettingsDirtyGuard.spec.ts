import { describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

const confirmMock = vi.fn()
const unmountHooks: Array<() => void> = []

vi.mock('vue', async () => {
  const actual = await vi.importActual<typeof import('vue')>('vue')
  return {
    ...actual,
    onBeforeUnmount: (fn: () => void) => {
      unmountHooks.push(fn)
    },
  }
})

vi.mock('@/composables/useConfirmDialog', () => ({
  useConfirmDialog: () => ({
    confirm: confirmMock,
  }),
}))

import {
  hasAnyDirtySettings,
  registerSettingsDirtyChecker,
  useSettingsDirtyGuard,
} from '@/composables/useSettingsDirtyGuard'

describe('useSettingsDirtyGuard', () => {
  it('blocks navigation when a registered checker is dirty and runs onDiscard on confirm', async () => {
    confirmMock.mockReset()
    unmountHooks.length = 0

    const dirty = ref(false)
    const discarded = vi.fn(() => {
      dirty.value = false
    })

    const unregister = registerSettingsDirtyChecker(() => dirty.value, discarded)
    const { confirmLeaveIfDirty } = useSettingsDirtyGuard()

    expect(hasAnyDirtySettings()).toBe(false)
    expect(await confirmLeaveIfDirty()).toBe(true)
    expect(confirmMock).not.toHaveBeenCalled()

    dirty.value = true
    expect(hasAnyDirtySettings()).toBe(true)

    confirmMock.mockResolvedValueOnce(false)
    expect(await confirmLeaveIfDirty()).toBe(false)
    expect(discarded).not.toHaveBeenCalled()
    expect(dirty.value).toBe(true)

    confirmMock.mockResolvedValueOnce(true)
    expect(await confirmLeaveIfDirty()).toBe(true)
    expect(discarded).toHaveBeenCalledTimes(1)
    expect(dirty.value).toBe(false)
    expect(hasAnyDirtySettings()).toBe(false)

    // Unmount cleanup removes checker
    dirty.value = true
    expect(hasAnyDirtySettings()).toBe(true)
    for (const hook of unmountHooks) hook()
    unregister()
    expect(hasAnyDirtySettings()).toBe(false)
  })
})
