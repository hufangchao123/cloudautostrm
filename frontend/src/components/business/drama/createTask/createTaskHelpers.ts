import { getDriveTypeLabel } from '@/utils/driveType'
import type { TMDBBrief } from '@/types/media'

export function statusLabel(status: string): string {
  if (status === 'ok') return '可用'
  if (status === 'invalid') return '失效'
  return '未验证'
}

export function statusClass(status: string): string {
  if (status === 'ok') return 'border-green-200 bg-green-50 text-green-600'
  if (status === 'invalid') return 'border-red-200 bg-red-50 text-red-500'
  return 'text-[hsl(var(--muted-foreground))]'
}

export function extractRunweekFromTmdbDetail(detail: any): number[] {
  const raw: any[] =
    Array.isArray(detail?.episode_weekdays) && detail.episode_weekdays.length
      ? detail.episode_weekdays
      : Array.isArray(detail?.update_weekdays)
        ? detail.update_weekdays
        : []
  const normalized = raw
    .map((x) => Number(x))
    .filter((x): x is number => Number.isFinite(x) && x >= 1 && x <= 7)
  return Array.from(new Set<number>(normalized)).sort((a, b) => a - b)
}

/** 将提取码安全写入分享链接（兼容带 # hash 的 139/夸克链接及 ?link_id 裸查询链接） */
export function mergeShareurlPasscode(rawUrl: string, passcode: string): string {
  const url = String(rawUrl || '').trim()
  const code = String(passcode || '').trim()
  if (!url || !code) return url
  const existing = url.match(/(?:[?&#](?:pwd|passwd|passcode|accessCode|access_code|code)=)([A-Za-z0-9]{2,16})/i)
  if (existing && existing[1].toLowerCase() === code.toLowerCase()) return url
  const hashIdx = url.indexOf('#')
  const beforeHash = hashIdx >= 0 ? url.slice(0, hashIdx) : url
  const hashPart = hashIdx >= 0 ? url.slice(hashIdx) : ''
  const replaced = beforeHash.replace(
    /([?&])(pwd|passwd|passcode|accessCode|access_code|code)=[^&#]*/i,
    `$1pwd=${encodeURIComponent(code)}`,
  )
  if (replaced !== beforeHash) return `${replaced}${hashPart}`
  const sep = beforeHash.includes('?') ? '&' : '?'
  return `${beforeHash}${sep}pwd=${encodeURIComponent(code)}${hashPart}`
}

/** 剥除分享链接上的子目录定位（#/list/share/xxx、fid= 参数），得到分享根链接 */
export function stripShareurlSubdir(shareurl: string): string {
  const baseUrl = String(shareurl || '').trim()
  if (!baseUrl) return baseUrl
  try {
    const url = new URL(baseUrl.startsWith('http') ? baseUrl : `https://x.com/${baseUrl}`)
    url.searchParams.delete('fid')
    url.hash = ''
    return baseUrl.startsWith('http') ? url.toString() : `${url.pathname.slice(1)}${url.search}`
  } catch {
    return baseUrl.replace(/#\/list\/share\/[^?]*/g, '').replace(/([?&])fid=[^&]*&?/g, '$1').replace(/[?&]$/, '')
  }
}

export function getTmdbTitle(item: TMDBBrief): string {
  return item.title || item.name || item.original_title || item.original_name || ''
}

export function getTmdbYear(item: TMDBBrief): string {
  const d = item.release_date || item.first_air_date
  return d ? d.slice(0, 4) : ''
}

export function getTmdbPoster(item: TMDBBrief): string {
  return item.poster_path ? `https://image.tmdb.org/t/p/w92${item.poster_path}` : ''
}

export interface EffectiveDriveOrderPill {
  key: string
  label: string
  driveType: string
  accountName: string
}

/** v3.3.1 (ROI-1 / INV-54): 0ms 纯函数按全局账号 priority 计算生效网盘与 115 磁力离线顺位胶囊。 */
export function computeEffectiveDriveOrderPills(
  accounts: Array<{
    id?: number
    name?: string
    drive_type?: string
    enabled?: boolean
    priority?: number
    is_default?: boolean
    account_role?: string | null
  }>,
  magnetFallbackEnabled: boolean,
): EffectiveDriveOrderPill[] {
  const usable = (accounts || [])
    .filter((a) => a && a.enabled !== false && String(a.account_role || 'standalone') !== 'sub_player')
    .slice()
    .sort((a, b) => {
      const pa = Number(a.priority ?? 100) || 100
      const pb = Number(b.priority ?? 100) || 100
      if (pa !== pb) return pa - pb
      const da = a.is_default ? 0 : 1
      const db = b.is_default ? 0 : 1
      if (da !== db) return da - db
      return (Number(a.id ?? 0) || 0) - (Number(b.id ?? 0) || 0)
    })
  const pills: EffectiveDriveOrderPill[] = []
  const seenDrives = new Set<string>()
  for (const acc of usable) {
    const dt = String(acc.drive_type || '').trim().toLowerCase()
    if (!dt || seenDrives.has(dt)) continue
    seenDrives.add(dt)
    const name = String(acc.name || '').trim()
    if (dt === '115') {
      pills.push({ key: '115-share', label: '115 分享', driveType: '115', accountName: name })
      if (magnetFallbackEnabled) {
        pills.push({ key: '115-magnet', label: '115 磁力离线', driveType: 'magnet', accountName: name })
      }
    } else {
      pills.push({ key: dt, label: getDriveTypeLabel(dt), driveType: dt, accountName: name })
    }
  }
  return pills
}
