import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { describe, expect, it, vi } from 'vitest'
import * as realVue from 'vue'
import { createSSRApp, defineComponent, h, nextTick } from 'vue'
import { renderToString } from 'vue/server-renderer'

const SFC_PATH = path.resolve(__dirname, '..', 'TaskCard.vue')

function loadTaskCard() {
  const source = fs.readFileSync(SFC_PATH, 'utf8')
  const { descriptor } = parse(source, { filename: SFC_PATH })
  const compiled = compileScript(descriptor, { id: 'task-card-test', inlineTemplate: true })
  const { outputText } = ts.transpileModule(compiled.content, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
      allowSyntheticDefaultImports: true,
    },
  })
  const iconProxy = new Proxy(
    {},
    {
      get: (_t, prop) => {
        if (prop === '__esModule') return true
        return defineComponent({ name: String(prop), render: () => h('svg', { 'data-icon': String(prop) }) })
      },
    },
  )
  const mocks: Record<string, unknown> = {
    vue: realVue,
    'lucide-vue-next': iconProxy,
    '@/components/ui/BaseModal.vue': defineComponent({
      name: 'BaseModalStub',
      props: { open: Boolean },
      render() {
        return this.open ? h('div', { class: 'base-modal-stub' }, this.$slots.default?.()) : null
      },
    }),
    '@/utils/driveType': { getDriveTypeLabel: (t: string) => t || '115' },
    '@/api/opsCenter': { previewTaskTransferPlan: vi.fn(), triggerTaskAutoSearch: vi.fn() },
    '@/api/tasks': { flushTaskPendingQualityWait: vi.fn() },
    '@/lib/capacity': { formatBytes: (n: number) => `${n} B` },
    '@/lib/datetime': { parseServerDate: () => null },
    '@/composables/useToast': { useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) },
    '@/constants/permissions': { TASK_RUN: 'task:run', TASK_WRITE: 'task:write' },
    '@/stores/auth': { useAuthStore: () => ({ permissions: ['task:run', 'task:write'] }) },
    '@tanstack/vue-query': { useQueryClient: () => ({ invalidateQueries: vi.fn() }) },
  }
  const mod: { exports: any } = { exports: {} }
  const fn = new Function('require', 'exports', 'module', outputText)
  fn((id: string) => {
    if (id in mocks) return mocks[id]
    throw new Error(`Unmocked import in TaskCard test: ${id}`)
  }, mod.exports, mod)
  return mod.exports.default
}

describe('TaskCard footer declutter (v3.2.0 WP-3)', () => {
  it('keeps high-frequency actions on footer and collapses clone/delete into more menu', async () => {
    const TaskCard = loadTaskCard()
    const props = {
      task: {
        id: 1,
        task_uid: 'uid-1',
        taskname: '庆余年第二季',
        enabled: true,
        shareurl: 'https://115cdn.com/s/test',
        savepath: '/剧集/庆余年',
        shareurl_ban: false,
        extra: {},
      },
    }
    const renderFn = TaskCard.setup(props, { expose: () => {}, emit: () => {}, attrs: {}, slots: {} })
    const renderHtml = () => renderToString(createSSRApp(defineComponent({ render: () => renderFn({}, []) })))

    const htmlClosed = await renderHtml()
    expect(htmlClosed).toContain('运行')
    expect(htmlClosed).toContain('转存预演')
    expect(htmlClosed).toContain('暂停')
    expect(htmlClosed).toContain('编辑')
    expect(htmlClosed).toContain('aria-label="更多操作"')
    // 默认收起状态不平铺克隆与删除菜单项
    expect(htmlClosed).not.toContain('role="menu"')
    expect(htmlClosed).not.toContain('克隆副本</span>')
    expect(htmlClosed).not.toContain('删除任务</span>')

    // 点击更多操作按钮后展开菜单
    const vtree = renderFn({}, [])
    let moreBtnOnClick: ((e: any) => void) | null = null
    const walk = (n: any) => {
      if (!n || typeof n !== 'object') return
      if (n.props?.['aria-label'] === '更多操作' && typeof n.props?.onClick === 'function') {
        moreBtnOnClick = n.props.onClick
      }
      if (Array.isArray(n.children)) n.children.forEach(walk)
    }
    walk(vtree)
    expect(moreBtnOnClick).not.toBeNull()
    moreBtnOnClick!({ stopPropagation: () => {} })
    await nextTick()

    const htmlOpen = await renderHtml()
    expect(htmlOpen).toContain('role="menu"')
    expect(htmlOpen).toContain('克隆副本')
    expect(htmlOpen).toContain('删除任务')
  })
})
