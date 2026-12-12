import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createSSRApp, defineComponent, h, nextTick } from 'vue'
import { renderToString } from 'vue/server-renderer'
import * as realVue from 'vue'

const SFC_PATH = path.resolve(__dirname, '..', 'BaseModal.vue')

function loadBaseModalModule() {
  const source = fs.readFileSync(SFC_PATH, 'utf8')
  const { descriptor } = parse(source, { filename: SFC_PATH })
  const compiled = compileScript(descriptor, {
    id: 'base-modal-test',
    inlineTemplate: true,
  })
  const { outputText } = ts.transpileModule(compiled.content, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
      allowSyntheticDefaultImports: true,
    },
  })

  const iconStub = defineComponent({
    name: 'X',
    render() {
      return h('svg', { 'data-icon': 'X' })
    },
  })

  const customRequire = (id: string): unknown => {
    if (id === 'vue') return realVue
    if (id === 'lucide-vue-next') return { X: iconStub }
    throw new Error(`Unmocked import in BaseModal test: ${id}`)
  }

  const mod: { exports: any } = { exports: {} }
  const fn = new Function('require', 'exports', 'module', outputText)
  fn(customRequire, mod.exports, mod)
  return mod.exports
}

describe('BaseModal (v3.2.0 WP-3 · INV-42)', () => {
  const listeners: Record<string, Array<(e: any) => void>> = {}
  const origWindow = (globalThis as any).window
  const origDocument = (globalThis as any).document

  beforeEach(() => {
    for (const k of Object.keys(listeners)) delete listeners[k]
    const bodyStyle: Record<string, string> = { overflow: '' }
    ;(globalThis as any).document = {
      body: { style: bodyStyle },
      activeElement: null,
    }
    ;(globalThis as any).window = {
      addEventListener: vi.fn((type: string, cb: (e: any) => void) => {
        ;(listeners[type] ||= []).push(cb)
      }),
      removeEventListener: vi.fn((type: string, cb: (e: any) => void) => {
        if (!listeners[type]) return
        listeners[type] = listeners[type].filter((fn) => fn !== cb)
      }),
    }
  })

  afterEach(() => {
    if (origWindow === undefined) delete (globalThis as any).window
    else (globalThis as any).window = origWindow
    if (origDocument === undefined) delete (globalThis as any).document
    else (globalThis as any).document = origDocument
  })

  it('renders modal-surface, rounded-[24px], max-h-[90dvh], role=dialog and aria-modal=true', async () => {
    const mod = loadBaseModalModule()
    mod.resetModalLockStateForTest()
    const BaseModal = mod.default

    const app = createSSRApp(
      defineComponent({
        render() {
          return h(
            BaseModal,
            { open: true, title: '测试弹窗', subtitle: '副标题', size: 'lg' },
            {
              default: () => h('div', '弹窗正文'),
              footer: () => h('button', '确定'),
            },
          )
        },
      }),
    )
    const ctx: { teleports?: Record<string, string> } = {}
    await renderToString(app, ctx)
    const html = ctx.teleports?.body || ''
    expect(html).toContain('role="dialog"')
    expect(html).toContain('aria-modal="true"')
    expect(html).toContain('modal-surface')
    expect(html).toContain('rounded-[24px]')
    expect(html).toContain('max-h-[90dvh]')
    expect(html).toContain('max-w-3xl')
    expect(html).toContain('测试弹窗')
    expect(html).toContain('弹窗正文')
  })

  it('maintains reference-counted body scroll lock for nested modals and blocks ESC when dirty', async () => {
    const mod = loadBaseModalModule()
    mod.resetModalLockStateForTest()
    const BaseModal = mod.default

    const props1 = realVue.reactive({ open: true, title: '母弹窗', dirty: false, closeOnEsc: true, closeOnBackdrop: true, size: 'md', zClass: 'z-[80]', bodyClass: '', hideHeader: false, showClose: true })
    const emitted1: string[] = []
    BaseModal.setup(props1, {
      expose: () => {},
      attrs: {},
      slots: {},
      emit: (ev: string) => emitted1.push(ev),
    })

    expect(mod.getActiveModalLockCount()).toBe(1)
    expect((globalThis as any).document.body.style.overflow).toBe('hidden')

    // 打开嵌套子弹窗（dirty=true）
    const props2 = realVue.reactive({ open: true, title: '子弹窗', dirty: true, closeOnEsc: true, closeOnBackdrop: true, size: 'sm', zClass: 'z-[90]', bodyClass: '', hideHeader: false, showClose: true })
    const emitted2: Array<[string, ...any[]]> = []
    BaseModal.setup(props2, {
      expose: () => {},
      attrs: {},
      slots: {},
      emit: (ev: string, ...args: any[]) => emitted2.push([ev, ...args]),
    })

    expect(mod.getActiveModalLockCount()).toBe(2)
    expect((globalThis as any).document.body.style.overflow).toBe('hidden')

    // 按 ESC：仅顶层子弹窗响应，因为 dirty=true 触发 blocked-close 而不关闭母弹窗
    const keyEvent = { key: 'Escape', preventDefault: vi.fn() }
    for (const cb of [...(listeners.keydown || [])]) cb(keyEvent)
    await nextTick()
    expect(emitted2.some(([ev, reason]) => ev === 'blocked-close' && reason === 'esc')).toBe(true)
    expect(emitted1).toHaveLength(0)

    // 关闭子弹窗：引用计数 2 -> 1，Body 仍保持 hidden 不提前解锁
    props2.open = false
    await nextTick()
    expect(mod.getActiveModalLockCount()).toBe(1)
    expect((globalThis as any).document.body.style.overflow).toBe('hidden')

    // 关闭母弹窗：引用计数 1 -> 0，恢复 Body overflow
    props1.open = false
    await nextTick()
    expect(mod.getActiveModalLockCount()).toBe(0)
    expect((globalThis as any).document.body.style.overflow).toBe('')
  })
})
