import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { describe, expect, it, vi } from 'vitest'
import * as realVue from 'vue'
import { createSSRApp, defineComponent, h } from 'vue'
import { renderToString } from 'vue/server-renderer'

const SFC_PATH = path.resolve(__dirname, '..', 'ThoroughDeleteDialog.vue')

describe('ThoroughDeleteDialog v3.3.1 WP-A 6 protections', () => {
  const source = fs.readFileSync(SFC_PATH, 'utf8')

  it('implements AbortController + reqSeq + onBeforeUnmount cleanup', () => {
    expect(source).toContain('previewReqSeq')
    expect(source).toContain('AbortController')
    expect(source).toContain('onBeforeUnmount')
  })

  it('gates submission on protected conflicts, batch limit, non-empty dir, and permanent confirm', () => {
    expect(source).toContain('blocked_by_protection')
    expect(source).toContain('exceeds_batch_limit')
    expect(source).toContain('has_non_empty_dir')
    expect(source).toContain('requires_permanent_confirm')
    expect(source).toContain('will_soft_delete')
    expect(source).toContain('allow_permanent_delete: allowPermanentDelete.value')
    // Mode 2 (record_and_media) displays real STRM count (only mode === 'record_only' shows 0)
    expect(source).toContain("mode === 'record_only' ? 0 : preview.strm_file_count")
  })

  it('compiles and renders SSR shell cleanly without runtime errors', async () => {
    const { descriptor } = parse(source, { filename: SFC_PATH })
    const compiled = compileScript(descriptor, { id: 'thorough-delete-test', inlineTemplate: true })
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
          return defineComponent({ name: String(prop), render: () => h('svg') })
        },
      },
    )
    const mocks: Record<string, unknown> = {
      vue: realVue,
      'lucide-vue-next': iconProxy,
      '@/components/ui/BaseModal.vue': defineComponent({
        props: { open: Boolean },
        render() {
          return this.open ? h('div', { class: 'modal-stub' }, this.$slots.default?.()) : null
        },
      }),
      '@/components/ui/button': {
        Button: defineComponent({
          props: { disabled: Boolean, variant: String, size: String, type: String },
          render() {
            return h('button', { disabled: this.disabled }, this.$slots.default?.())
          },
        }),
      },
      '@/api/organizeHub': {
        previewRecordDelete: vi.fn(),
        executeRecordDelete: vi.fn(),
        previewStorageDelete: vi.fn(),
        executeStorageDelete: vi.fn(),
      },
      '@/composables/useToast': { useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) },
      '@/lib/driveAuth': { extractErrorMessage: (e: unknown, fb: string) => fb || String(e) },
    }
    const mod: { exports: { default?: unknown } } = { exports: {} }
    const fn = new Function('require', 'module', 'exports', outputText)
    fn((id: string) => {
      if (!(id in mocks)) throw new Error(`Unmocked import: ${id}`)
      return mocks[id]
    }, mod, mod.exports)

    const Comp = mod.exports.default as ReturnType<typeof defineComponent>
    const html = await renderToString(
      createSSRApp(Comp, {
        open: true,
        target: { kind: 'files', source_key: 'cloud:1', files: [{ path: '/a.mkv', is_dir: false }], title: 'a.mkv' },
      }),
    )
    expect(html).toContain('选择清理档位')
    expect(html).toContain('影响范围预览')
  })
})
