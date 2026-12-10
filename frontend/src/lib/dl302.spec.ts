import { describe, expect, it } from 'vitest'
import {
  buildCasSummary,
  canCancelTask,
  canPauseTask,
  canResumeTask,
  casStatusText,
  isTaskActive,
} from './dl302'
import type { DL302CASTask, DL302SupportedAccount } from '@/types/dl302'

function makeTask(status: DL302CASTask['status'] | string, extra?: Partial<DL302CASTask>): DL302CASTask {
  return {
    id: 1,
    task_id: 'task-12345678',
    drive_type: '115',
    account: 'main-115',
    base_path: '/媒体库',
    status: status as DL302CASTask['status'],
    total_items: 10,
    done_items: 2,
    failed_items: 1,
    skipped_items: 0,
    total_bytes: 1024,
    done_bytes: 256,
    current_item_id: 3,
    last_error: '',
    ...extra,
  }
}

describe('dl302 CAS task action visibility (v2.62.0 WP-C.3)', () => {
  it('never allows Resume or Cancel (or Pause) buttons on failed tasks', () => {
    const failedTask = makeTask('failed', { last_error: '启动中断' })
    const failedUpperTask = makeTask('FAILED')

    expect(canResumeTask(failedTask)).toBe(false)
    expect(canCancelTask(failedTask)).toBe(false)
    expect(canPauseTask(failedTask)).toBe(false)
    expect(isTaskActive(failedTask.status)).toBe(false)

    expect(canResumeTask(failedUpperTask)).toBe(false)
    expect(canCancelTask(failedUpperTask)).toBe(false)
    expect(canPauseTask(failedUpperTask)).toBe(false)
  })

  it('enforces exact button visibility across all CAS task lifecycle statuses', () => {
    const cases: Array<{
      status: DL302CASTask['status']
      active: boolean
      pause: boolean
      resume: boolean
      cancel: boolean
    }> = [
      { status: 'pending', active: true, pause: true, resume: false, cancel: true },
      { status: 'running', active: true, pause: true, resume: false, cancel: true },
      { status: 'pausing', active: true, pause: false, resume: false, cancel: true },
      { status: 'paused', active: false, pause: false, resume: true, cancel: true },
      { status: 'done', active: false, pause: false, resume: false, cancel: false },
      { status: 'failed', active: false, pause: false, resume: false, cancel: false },
      { status: 'cancelled', active: false, pause: false, resume: false, cancel: false },
    ]

    for (const c of cases) {
      const task = makeTask(c.status)
      expect(isTaskActive(task.status)).toBe(c.active)
      expect(canPauseTask(task)).toBe(c.pause)
      expect(canResumeTask(task)).toBe(c.resume)
      expect(canCancelTask(task)).toBe(c.cancel)
    }
  })

  it('handles null/undefined tasks safely', () => {
    expect(canPauseTask(null)).toBe(false)
    expect(canResumeTask(null)).toBe(false)
    expect(canCancelTask(null)).toBe(false)
    expect(canPauseTask(undefined)).toBe(false)
    expect(canResumeTask(undefined)).toBe(false)
    expect(canCancelTask(undefined)).toBe(false)
    expect(isTaskActive(null)).toBe(false)
    expect(isTaskActive(undefined)).toBe(false)
  })

  it('keeps failed summary and status text informative', () => {
    expect(casStatusText('failed')).toBe('失败')
    const account: DL302SupportedAccount = {
      account_id: 1,
      account_name: 'main-115',
      drive_type: '115',
      drive_name: '115 网盘',
      enabled: true,
      is_default: true,
      has_302_path: true,
      strm_scan_base_path: '/媒体库',
      supports_302: true,
      supports_cas: true,
    }
    expect(buildCasSummary(account, makeTask('failed', { last_error: '服务重启中断' }))).toBe('服务重启中断')
  })
})
