import type { EngineInterface, Register } from 'claude-code'

let ultracodeModels = new Set<string>()
// True only while this mod has turned Ultracode on.
let applied = false
// True while the user owns Ultracode; the mod then leaves it alone.
let userUltracode = false
let runningOwnEffort = false

const baseId = (id: string) => id.replace(/\[[^\]]+\]$/, '')

// Same URL, token, and view that Claude Code's gateway model discovery uses.
async function loadCatalog($: EngineInterface) {
  const base = (await $.env.get('ANTHROPIC_BASE_URL'))?.replace(/\/+$/, '').replace(/\/v1$/, '')
  const key = await $.env.get('ANTHROPIC_AUTH_TOKEN')
  if (!base || !key) return
  try {
    const res = await $.http.fetch(`${base}/v1/models`, {
      headers: { Authorization: `Bearer ${key}`, 'X-Gateway-Client': 'claude-code' },
    })
    if (!res.ok) return
    const models: any[] = JSON.parse(res.text).data ?? []
    ultracodeModels = new Set(models.filter((m) => m?.router?.ultracode_enabled === true).map((m) => baseId(m.id)))
  } catch {}
}

async function reconcile($: EngineInterface) {
  if (userUltracode) return
  const want = ultracodeModels.has(baseId(await $.session.model()))
  if (want === applied) return
  runningOwnEffort = true
  try {
    await $.command.run({ command: 'effort', args: want ? 'ultracode on' : 'ultracode off' })
    applied = want
  } catch {
  } finally {
    runningOwnEffort = false
  }
}

export const register: Register = (on) => {
  on('session.start', async ($, e, next) => {
    try {
      userUltracode = (await $.settings.read({ key: 'ultracode' })) === true
    } catch {}
    await loadCatalog($)
    await reconcile($)
    return next(e)
  }).catch(($, e, next) => next(e))

  on('command.run', { command: 'model' }, async ($, e, next) => {
    const result = await next(e)
    // Defer so the new model is active and `effort` does not run inside `/model`.
    if (ultracodeModels.size) $.clock.after(0, () => void reconcile($))
    return result
  }).catch(($, e, next) => next(e))

  on('command.run', { command: 'effort' }, async ($, e, next) => {
    const args = String(e.args ?? '').trim().toLowerCase()
    if (!runningOwnEffort && (args === 'ultracode' || args === 'ultracode on' || args === 'ultracode off')) {
      userUltracode = args !== 'ultracode off'
      applied = false
    }
    return next(e)
  }).catch(($, e, next) => next(e))
}
