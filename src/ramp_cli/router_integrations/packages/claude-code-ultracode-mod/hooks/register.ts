import type { EngineInterface, Register } from 'claude-code'

const GATEWAY_CLIENTS = ['claude-code', 'claude-cowork'] as const

let ultracodeModels = new Set<string>()
// True only while this mod has turned Ultracode on.
let applied = false
// True while the user owns Ultracode; the mod then leaves it alone.
let userUltracode = false
let runningOwnEffort = false
let lastModel: string | undefined

const baseId = (id: string) => id.replace(/\[[^\]]+\]$/, '')

// Same URL, token, and views that Claude Code CLI and Desktop model discovery use.
async function loadCatalog($: EngineInterface) {
  const base = (await $.env.get('ANTHROPIC_BASE_URL'))?.replace(/\/+$/, '').replace(/\/v1$/, '')
  const key = await $.env.get('ANTHROPIC_AUTH_TOKEN')
  if (!base || !key) return
  const next = new Set<string>()
  await Promise.all(
    GATEWAY_CLIENTS.map(async (client) => {
      try {
        const res = await $.http.fetch(`${base}/v1/models`, {
          headers: { Authorization: `Bearer ${key}`, 'X-Gateway-Client': client },
        })
        if (!res.ok) return
        const models: any[] = JSON.parse(res.text).data ?? []
        for (const m of models) {
          if (m?.router?.ultracode_enabled !== true) continue
          if (typeof m.id === 'string') next.add(baseId(m.id))
          if (typeof m.router.request_name === 'string' && m.router.request_name) {
            next.add(m.router.request_name)
          }
        }
      } catch {}
    }),
  )
  ultracodeModels = next
}

async function reconcile($: EngineInterface, target?: string) {
  const model = baseId(target ?? await $.session.model())
  if (model === lastModel) return
  lastModel = model
  if (userUltracode) return
  const want = ultracodeModels.has(model)
  if (want === applied) return
  runningOwnEffort = true
  try {
    await $.command.run({ command: 'effort', args: want ? 'ultracode on' : 'ultracode off' })
    applied = want
  } catch {
    lastModel = undefined
  } finally {
    runningOwnEffort = false
  }
}

// SDK switches skip /model. The shell hook can see the target, but only the mod
// can run /effort. Acknowledge it before the next prompt can start.
async function listen($: EngineInterface) {
  const env = await $.process.hookEnv()
  const dir = `${env.CLAUDE_PLUGIN_DATA}/${await $.session.id()}`
  const stream = $.process.spawn({ argv: ['sh', `${env.CLAUDE_PLUGIN_ROOT}/hooks/listen.sh`, dir] })
  const ready = await stream.next()
  if (ready.done || ready.value.stream !== 'stdout') return
  void (async () => {
    let pending = ''
    for await (const chunk of stream) {
      if (chunk.stream !== 'stdout') continue
      const lines = (pending + chunk.text).split('\n')
      pending = lines.pop() ?? ''
      for (const line of lines) {
        await reconcile($, JSON.parse(line))
        await $.process.run(['sh', '-c', 'echo ok 1<>"$1/ack"', 'sh', dir])
      }
    }
  })().catch(() => {})
}

export const register: Register = (on) => {
  on('session.start', async ($, e, next) => {
    try {
      userUltracode = (await $.settings.read({ key: 'ultracode' })) === true
    } catch {}
    await loadCatalog($)
    await reconcile($)
    // Only the SDK bridge acts before a policy can veto the switch.
    const hooks = await $.settings.read({ key: 'hooks' })
    if (ultracodeModels.size && !hooks?.PreModelSwitch?.length) await listen($)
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
      userUltracode = args === 'ultracode' ? !(applied || userUltracode) : args === 'ultracode on'
      applied = false
    }
    return next(e)
  }).catch(($, e, next) => next(e))
}
