import fs from 'node:fs'
import path from 'node:path'
import { describe, expect, it } from 'vitest'

const DIALOG_PATH = path.resolve(__dirname, '..', 'ResourceSearchDialog.vue')
const SHARE_SECTION_PATH = path.resolve(__dirname, '..', 'createTask', 'ShareAndAccountSection.vue')

describe('WP-1 ResourceSearchDialog & ShareAndAccountSection (v3.3.0)', () => {
  it('ShareAndAccountSection 已移除冗余三格引导条并采用中文网盘名', () => {
    const src = fs.readFileSync(SHARE_SECTION_PATH, 'utf8')
    expect(src).not.toContain('F-064: 显眼三选一资源来源引导条')
    expect(src).not.toContain('已开自动搜源')
    expect(src).toContain('getDriveTypeLabel')
    expect(src).not.toContain('{{ acc.drive_type }}')
  })

  it('ResourceSearchDialog 实现 Top 8 预验、静态待验徽章、所见即所验证与 (priority, -rank_score) 主序', () => {
    const src = fs.readFileSync(DIALOG_PATH, 'utf8')
    expect(src).toContain('const PREVERIFY_TOP_N = 8')
    expect(src).toContain("verifyStatus === 'verifying'")
    expect(src).toContain('待验')
    expect(src).toContain('验证剩余')
    expect(src).toContain('verifyRemainingFiltered')
    expect(src).toContain('filteredItems.value.filter')
    expect(src).toContain('rank_score')
    expect(src).toContain('tmdb_id: props.tmdbId')
    expect(src).toContain('getDriveTypeLabel')
  })
})
