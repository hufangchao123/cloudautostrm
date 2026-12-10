export interface SyncFileEvent {
  ts?: string
  action?: string
  status: string
  path: string
  rel_path?: string
  size?: number | null
  done_bytes?: number | null
  progress_percent?: number | null
  speed_bps?: number | null
  elapsed_s?: number | null
  transfer_mode?: string
  stage?: string
  stage_label?: string
  message?: string | null
}

export interface TransferModeMeta {
  label: string
  className: string
}

const TERMINAL_STATUSES = new Set(['success', 'done', 'copied', 'skipped', 'failed', 'aborted'])
const ACTIVE_STATUSES = new Set(['syncing', 'running', 'pending'])

export function isTerminalSyncStatus(status: string | null | undefined): boolean {
  return TERMINAL_STATUSES.has(String(status || '').trim().toLowerCase())
}

export function isActiveSyncStatus(status: string | null | undefined): boolean {
  return ACTIVE_STATUSES.has(String(status || '').trim().toLowerCase())
}

export function displayFilePath(ev: Pick<SyncFileEvent, 'path' | 'rel_path'> | null | undefined): string {
  if (!ev) return ''
  const rel = String(ev.rel_path || '').trim()
  if (rel) return rel
  return String(ev.path || '').trim()
}

export function formatSize(bytes: number): string {
  const n = Number(bytes) || 0
  if (n < 0) return '0B'
  if (n < 1024) return `${Math.round(n)}B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)}KB`
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)}MB`
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)}GB`
}

export function formatSpeed(bps: number | null | undefined): string {
  const n = Number(bps) || 0
  if (!Number.isFinite(n) || n <= 0) return ''
  if (n < 1024) return `${Math.round(n)} B/s`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB/s`
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB/s`
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB/s`
}

export function formatElapsed(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(Number(seconds))) return ''
  const s = Math.max(0, Number(seconds))
  if (s < 0.05) return ''
  if (s < 1) return '<1s'
  if (s < 60) return s < 10 ? `${s.toFixed(1)}s` : `${Math.round(s)}s`
  const totalSec = Math.floor(s)
  const mins = Math.floor(totalSec / 60)
  const rem = totalSec % 60
  if (mins < 60) return `${mins}m ${rem}s`
  const hrs = Math.floor(mins / 60)
  return `${hrs}h ${mins % 60}m`
}

export function transferModeMeta(
  mode?: string | null,
  action?: string | null,
  status?: string | null,
): TransferModeMeta {
  const normAction = String(action || '').trim().toLowerCase()
  const normMode = String(mode || '').trim().toLowerCase()
  const normStatus = String(status || '').trim().toLowerCase()

  if (normAction === 'delete') {
    return {
      label: '删除',
      className: 'border-rose-500/30 bg-rose-500/10 text-rose-600 dark:text-rose-400',
    }
  }
  if (normMode === 'rapid') {
    return {
      label: '秒传',
      className: 'border-amber-500/35 bg-amber-500/12 text-amber-700 dark:text-amber-300',
    }
  }
  if (normMode === 'probe') {
    return {
      label: '预检',
      className: 'border-sky-500/35 bg-sky-500/12 text-sky-700 dark:text-sky-300',
    }
  }
  if (normMode === 'stream') {
    return {
      label: '流式',
      className: 'border-blue-500/35 bg-blue-500/12 text-blue-700 dark:text-blue-300',
    }
  }
  if (normMode === 'skip' || normStatus === 'skipped') {
    return {
      label: '跳过',
      className: 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.65)] text-[hsl(var(--muted-foreground))]',
    }
  }
  if (normMode === 'error' || normStatus === 'failed') {
    return {
      label: '失败',
      className: 'border-rose-500/35 bg-rose-500/12 text-rose-700 dark:text-rose-300',
    }
  }
  return {
    label: '复制',
    className: 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.5)] text-[hsl(var(--muted-foreground))]',
  }
}

export function statusLabel(s: string): string {
  const norm = String(s || '').toLowerCase()
  const map: Record<string, string> = {
    success: '完成',
    copied: '完成',
    done: '完成',
    syncing: '传输中',
    running: '传输中',
    pending: '排队中',
    skipped: '跳过',
    aborted: '已停止',
  }
  return map[norm] || '失败'
}

export function statusColorClass(s: string): string {
  const norm = String(s || '').toLowerCase()
  if (norm === 'syncing' || norm === 'running' || norm === 'pending') {
    return 'text-sky-700 dark:text-sky-300 border-sky-500/35 bg-sky-500/12'
  }
  if (norm === 'success' || norm === 'copied' || norm === 'done') {
    return 'text-emerald-700 dark:text-emerald-300 border-emerald-500/35 bg-emerald-500/12'
  }
  if (norm === 'skipped' || norm === 'aborted') {
    return 'text-[hsl(var(--muted-foreground))] border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.6)]'
  }
  return 'text-rose-700 dark:text-rose-300 border-rose-500/35 bg-rose-500/12'
}

export function fileProgressPercent(
  ev: Pick<SyncFileEvent, 'status' | 'message' | 'progress_percent' | 'size' | 'done_bytes'> | null | undefined,
): number | null {
  if (!ev) return null
  const norm = String(ev.status || '').toLowerCase()
  if (norm !== 'syncing' && norm !== 'running' && norm !== 'pending') return null
  const raw = ev.progress_percent
  if (typeof raw === 'number' && Number.isFinite(raw)) {
    return Math.max(0, Math.min(100, raw))
  }
  if (ev.size && ev.size > 0 && ev.done_bytes != null && Number.isFinite(ev.done_bytes)) {
    return Math.max(0, Math.min(100, (Number(ev.done_bytes) / Number(ev.size)) * 100))
  }
  const msg = String(ev.message || '')
  const m = msg.match(/(\d+(?:\.\d+)?)\s*%/)
  if (m) {
    const v = parseFloat(m[1])
    if (Number.isFinite(v)) return Math.max(0, Math.min(100, v))
  }
  return null
}
