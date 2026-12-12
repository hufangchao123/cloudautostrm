import fs from 'node:fs'
import path from 'node:path'
import { describe, expect, it } from 'vitest'
import { computeEffectiveDriveOrderPills } from '../createTask/createTaskHelpers'

describe('v3.3.1 WP-D CreateTaskSheet & ShareAndAccountSection contracts', () => {
  it('computes effective drive order pills with 115 magnet immediately after 115 share (ROI-1 / INV-54)', () => {
    const accounts = [
      { id: 3, name: '夸克主号', drive_type: 'quark', enabled: true, priority: 20, is_default: false },
      { id: 1, name: '115主号', drive_type: '115', enabled: true, priority: 10, is_default: true },
      { id: 2, name: '子播115', drive_type: '115', enabled: true, priority: 1, is_default: true, account_role: 'sub_player' },
      { id: 4, name: '停用天翼', drive_type: 'cloud189', enabled: false, priority: 5, is_default: false },
      { id: 5, name: '百度号', drive_type: 'baidu', enabled: true, priority: 30, is_default: false },
    ]

    const withMagnet = computeEffectiveDriveOrderPills(accounts, true)
    expect(withMagnet.map((p) => p.label)).toEqual(['115 分享', '115 磁力离线', '夸克', '百度网盘'])
    expect(withMagnet[0]?.accountName).toBe('115主号')

    const withoutMagnet = computeEffectiveDriveOrderPills(accounts, false)
    expect(withoutMagnet.map((p) => p.label)).toEqual(['115 分享', '夸克', '百度网盘'])
  })

  it('orders TMDB/title at top, decouples smart search card from account card, and removes 6/9 multi-source table', () => {
    const sheetSrc = fs.readFileSync(path.resolve(__dirname, '../CreateTaskSheet.vue'), 'utf8')
    const shareSrc = fs.readFileSync(path.resolve(__dirname, '../createTask/ShareAndAccountSection.vue'), 'utf8')
    const formSrc = fs.readFileSync(path.resolve(__dirname, '../createTask/useCreateTaskForm.ts'), 'utf8')
    const cardSrc = fs.readFileSync(path.resolve(__dirname, '../TaskCard.vue'), 'utf8')

    expect(sheetSrc.indexOf('<TmdbAndNamingSection />')).toBeLessThan(sheetSrc.indexOf('<ShareAndAccountSection />'))
    expect(shareSrc).toContain('智能搜源与画质策略')
    expect(shareSrc).toContain('账号选择与保存路径')
    expect(shareSrc).toContain('动态按缺集搜源并真校验')
    expect(shareSrc).toContain('115 磁力 / RSS 离线兜底')
    expect(shareSrc).toContain('高级：手动指定 1 条固定分享链接（可选）')
    expect(shareSrc).toContain('一键清空旧备链')
    expect(shareSrc).not.toContain('MAX_BACKUP_LINKS')

    expect(formSrc).toContain('dynamic_search_each_run: state.dynamic_search_each_run')
    expect(formSrc).toContain('magnet_fallback_enabled: state.magnet_fallback_enabled')

    expect(cardSrc).toContain('动态搜源追更')
    expect(cardSrc).not.toContain('v-if="!isZeroLinkPending"')

    for (const src of [sheetSrc, shareSrc, cardSrc]) {
      expect(src).not.toContain('永久')
      expect(src).not.toContain('免费')
      expect(src).not.toContain('备胎')
    }
  })
})
