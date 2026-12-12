import type { OrganizeTaskItem, OrganizeTaskPayload } from '@/types/monitorOrganize'
import type { DramaQualityPolicyConfig, DramaQualityProfileKey } from '@/types/systemSettings'

const ALL_PROFILE_KEYS: DramaQualityProfileKey[] = ['tv', 'movie', 'anime', 'variety']
const QUALITY_TOKEN_RE = /\{(resolution|quality|video_codec|codec)\}/i

function isProfileActiveUnderScope(
  cfg: DramaQualityPolicyConfig,
  key: DramaQualityProfileKey,
): boolean {
  if (!cfg.enabled) return false
  const prof = cfg.profiles?.[key]
  if (!prof) return false
  if (cfg.scope === 'movie_only') {
    return key === 'movie'
  }
  if (cfg.scope === 'tv_only') {
    if (key === 'movie') return false
    if (key === 'tv') return true
    return Boolean(prof.enabled)
  }
  if (cfg.scope === 'all') {
    if (key === 'tv' || key === 'movie') return true
    return Boolean(prof.enabled)
  }
  return Boolean(prof.enabled)
}

/**
 * 判断全站画质等待与洗版策略是否已实际激活洗版模式（upgrade / wait_then_upgrade）。
 */
export function isDramaWashActive(cfg: DramaQualityPolicyConfig | null | undefined): boolean {
  if (!cfg || !cfg.enabled || !cfg.profiles) return false
  return ALL_PROFILE_KEYS.some((key) => {
    if (!isProfileActiveUnderScope(cfg, key)) return false
    const mode = cfg.profiles[key]?.mode
    return mode === 'upgrade' || mode === 'wait_then_upgrade'
  })
}

/**
 * 找出启用中、但冲突策略仍为 skip / redundant 的监控整理任务。
 * 严格排除 coexist（多版本共存）、replace（覆盖）与 upgrade（已是智能洗版），绝不误改用户刻意配置的多版本共存任务。
 */
export function findMismatchedWashOrganizeTasks(tasks: OrganizeTaskItem[]): OrganizeTaskItem[] {
  return (tasks || []).filter((t) => {
    if (!t || !t.enabled) return false
    const pol = String(t.conflict_policy || '').trim().toLowerCase()
    return pol === 'skip' || pol === 'redundant'
  })
}

/**
 * 检测启用中的智能洗版（upgrade）任务是否在自定义文件名模板中显式嵌入画质/编码变量。
 */
export function findUpgradeTasksWithQualityTokens(tasks: OrganizeTaskItem[]): OrganizeTaskItem[] {
  return (tasks || []).filter((t) => {
    if (!t || !t.enabled) return false
    if (String(t.conflict_policy || '').trim().toLowerCase() !== 'upgrade') return false
    const legacy = t as OrganizeTaskItem & { tv_name_tpl?: string | null; movie_name_tpl?: string | null }
    const tvTpl = String(t.tv_rename_template || legacy.tv_name_tpl || '')
    const movieTpl = String(t.movie_rename_template || legacy.movie_name_tpl || '')
    return QUALITY_TOKEN_RE.test(tvTpl) || QUALITY_TOKEN_RE.test(movieTpl)
  })
}

/**
 * 构造一键升级为「智能洗版」的 PATCH 载荷，完整保留存量 redundant_config 字段并保证 root 非空。
 */
export function buildUpgradeAlignPayload(task: OrganizeTaskItem): Partial<OrganizeTaskPayload> {
  const existing = (task.redundant_config && typeof task.redundant_config === 'object')
    ? task.redundant_config
    : {}
  const existingRoot = String(existing.root || '').trim()
  return {
    conflict_policy: 'upgrade',
    dedupe_policy: 'keep_best',
    redundant_config: {
      ...existing,
      root: existingRoot || '/冗余',
      layout: existing.layout || 'month',
      keep_days: existing.keep_days ?? 30,
      redundant_on_dedupe: true,
    },
  }
}
