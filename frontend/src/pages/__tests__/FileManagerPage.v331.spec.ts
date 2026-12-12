import fs from 'node:fs'
import path from 'node:path'
import { describe, expect, it } from 'vitest'

const PAGE_PATH = path.resolve(__dirname, '..', 'FileManagerPage.vue')

describe('FileManagerPage v3.3.1 WP-B2 UI guards', () => {
  const source = fs.readFileSync(PAGE_PATH, 'utf8')

  it('uses softened risk badge wording and clickable cache info popover', () => {
    expect(source).not.toContain('严防风控')
    expect(source).not.toContain('高速直览')
    expect(source).toContain('防风控保护')
    expect(source).toContain('cacheInfoPopoverOpen')
    expect(source).toContain('liveCacheAgeSeconds')
    expect(source).toContain('15000')
  })

  it('resets live/search modes on source switch and guards floating write buttons', () => {
    expect(source).toContain('deepSearchAbort')
    expect(source).toContain('liveBrowseMode.value = false')
    expect(source).toContain('redundantRoots')
    expect(source).toContain(':disabled="isDirWriteLocked"')
  })
})
