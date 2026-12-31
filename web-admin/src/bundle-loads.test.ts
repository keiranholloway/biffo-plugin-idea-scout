// @vitest-environment node
import { join } from 'node:path'

// @ts-expect-error -- jsdom ships no type declarations (it is Vitest's DOM environment here).
import { JSDOM, VirtualConsole } from 'jsdom'
import { build, type Rollup } from 'vite'
import { afterEach, describe, expect, it, vi } from 'vitest'

/**
 * The BUILT admin bundle must start in a browser.
 *
 * `amazon-cognito-identity-js`'s `buffer` dependency references Node's `global`.
 * Without `define: { global: 'globalThis' }` the deployed page died on load with
 * `ReferenceError: global is not defined` and an empty `#root`, while every other
 * test passed: under Vitest, `global` exists.
 *
 * So this builds with the real config and runs the output in a jsdom window,
 * which has no Node globals. It builds in memory, so it does not depend on
 * `dist/` (CI runs `test` before `build`).
 */
const ROOT = join(__dirname, '..')

describe('built bundle', () => {
  afterEach(() => {
    vi.unstubAllEnvs()
  })

  it('renders into #root in a window without Node globals', async () => {
    vi.stubEnv('NODE_ENV', 'production')
    const result = (await build({
      root: ROOT,
      configFile: join(ROOT, 'vite.config.ts'),
      logLevel: 'silent',
      build: { write: false },
    })) as Rollup.RollupOutput
    const chunks = result.output.filter((o) => o.type === 'chunk')
    // One self-contained chunk, so it can be evaluated as a classic script.
    expect(chunks).toHaveLength(1)

    const errors: string[] = []
    const virtualConsole = new VirtualConsole()
    virtualConsole.on('jsdomError', (e: Error) => errors.push(e.message))
    const dom = new JSDOM('<!doctype html><div id="root"></div>', {
      url: 'https://example.test/api/v1/plugins/idea-scout/admin/',
      runScripts: 'outside-only',
      virtualConsole,
    })
    try {
      dom.window.eval(chunks[0].code)
      await vi.waitFor(() => {
        expect(errors).toEqual([])
        expect(dom.window.document.getElementById('root')!.childElementCount).toBeGreaterThan(0)
      })
    } finally {
      dom.window.close()
    }
  }, 60_000)
})
