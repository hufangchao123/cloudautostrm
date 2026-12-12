import fs from 'node:fs'
import path from 'node:path'
import { describe, expect, it } from 'vitest'

const PAGE_PATH = path.resolve(__dirname, '..', 'OrganizeRecordsPage.vue')

describe('OrganizeRecordsPage v3.3.1 WP-B2 guards', () => {
  const source = fs.readFileSync(PAGE_PATH, 'utf8')

  it('adds skipped status chip and full work-items reorganize flow', () => {
    expect(source).toContain("{ key: 'skipped', label: '已跳过'")
    expect(source).toContain('fetchOrganizeWorkItems')
    expect(source).toContain('reorganizeWork(w)')
    expect(source).not.toContain('openBatchManualOrganize(w.sample_items)')
  })

  it('blocks mixed-account and cloud+local batch reorganize', () => {
    expect(source).toContain('hasMixedBatchSelection')
    expect(source).toContain('批量重整不支持跨网盘账号或云盘与本地混选')
  })
})
