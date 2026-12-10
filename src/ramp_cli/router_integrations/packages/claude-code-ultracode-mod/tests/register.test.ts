import { expect, mock, test } from 'claude-code/testing'

const WORKLOAD = 'claude-router-model-f4883b[1m]'
const OVERDRIVE = 'claude-router-overdrive-abc123[1m]'
const OVERDRIVE_DESKTOP = 'claude-router-model-abc1234567890def[1m]'

const MODELS_BY_CLIENT: Record<string, unknown> = {
  'claude-code': {
    data: [
      { id: WORKLOAD, router: { request_name: 'subagent-router' } },
      { id: OVERDRIVE, router: { request_name: 'overdrive', ultracode_enabled: true } },
      { id: 'claude-sonnet[1m]', router: { provider_model: 'claude-sonnet-4-6' } },
    ],
  },
  'claude-cowork': {
    data: [
      { id: OVERDRIVE_DESKTOP, router: { request_name: 'overdrive', ultracode_enabled: true } },
      { id: 'claude-sonnet[1m]', router: { provider_model: 'claude-sonnet-4-6' } },
    ],
  },
}

async function startSession($: any, on: any, initialModel: string, settings: Record<string, unknown> = {}, failFirst = false) {
  let activeModel = initialModel
  const clock = mock.clock(on)
  on('settings.read', () => ({ value: settings }))
  mock.env(on, { ANTHROPIC_BASE_URL: 'https://api.router.com/v1', ANTHROPIC_AUTH_TOKEN: 'sk-ramp-test' })
  on('session.start', () => ({ cwd: '/work' }))
  on('session.model', () => ({ value: activeModel }))
  const fetched: { url: string; auth?: string; client?: string }[] = []
  on('http.fetch', (_$: any, e: any) => {
    const headers = e.headers ?? e.init?.headers ?? {}
    const client = headers['X-Gateway-Client']
    fetched.push({ url: e.url, auth: headers.Authorization, client })
    const payload = MODELS_BY_CLIENT[client] ?? MODELS_BY_CLIENT['claude-code']
    return { value: { status: 200, ok: true, headers: {}, text: JSON.stringify(payload) } }
  })
  const commands: string[] = []
  on('command.run', (_$: any, e: any) => {
    if (e.command === 'model') activeModel = e.args || activeModel
    else if (failFirst) {
      failFirst = false
      throw new Error('command unavailable')
    } else commands.push(e.args ? `${e.command} ${e.args}` : e.command)
    return { text: '' }
  })
  await $.session.start({ cwd: '/work' })
  await clock.settle()
  return { commands, clock, fetched }
}

test('reads both CLI and Desktop catalogs from Claude Code gateway with its own token', async ($, on) => {
  const { fetched } = await startSession($, on, OVERDRIVE)
  expect(fetched).toEqual([
    { url: 'https://api.router.com/v1/models', auth: 'Bearer sk-ramp-test', client: 'claude-code' },
    { url: 'https://api.router.com/v1/models', auth: 'Bearer sk-ramp-test', client: 'claude-cowork' },
  ])
})

test('reselecting a workload retries a failed toggle', async ($, on) => {
  const { commands, clock } = await startSession($, on, OVERDRIVE, {}, true)
  expect(commands).toEqual([])
  await $.command.run({ command: 'model', args: OVERDRIVE })
  await clock.settle()
  expect(commands).toEqual(['effort ultracode on'])
})

test('a switch policy still allows startup and confirmed CLI model changes', async ($, on) => {
  const { commands, clock } = await startSession($, on, OVERDRIVE, { hooks: { PreModelSwitch: [{}] } })
  expect(commands).toEqual(['effort ultracode on'])

  await $.command.run({ command: 'model', args: 'claude-sonnet[1m]' })
  await clock.settle()
  expect(commands).toEqual(['effort ultracode on', 'effort ultracode off'])
})

test('matches Desktop cowork alias and raw request_name', async ($, on) => {
  const { commands, clock } = await startSession($, on, OVERDRIVE_DESKTOP)
  expect(commands).toEqual(['effort ultracode on'])

  await $.command.run({ command: 'model', args: 'overdrive' })
  await clock.settle()
  expect(commands).toEqual(['effort ultracode on'])

  await $.command.run({ command: 'model', args: 'claude-sonnet[1m]' })
  await clock.settle()
  expect(commands).toEqual(['effort ultracode on', 'effort ultracode off'])
})

test('switching into an ultracode workload via /model turns ultracode on', async ($, on) => {
  const { commands, clock } = await startSession($, on, 'claude-sonnet[1m]')
  expect(commands).toEqual([])

  await $.command.run({ command: 'model', args: OVERDRIVE })
  await clock.settle()
  expect(commands).toEqual(['effort ultracode on'])
})

test('non-ultracode models never toggle ultracode', async ($, on) => {
  const { commands, clock } = await startSession($, on, WORKLOAD)
  await $.command.run({ command: 'model', args: 'claude-sonnet[1m]' })
  await clock.settle()
  expect(commands).toEqual([])
})

test('leaves Ultracode alone after the user turns it on with /effort', async ($, on) => {
  const { commands, clock } = await startSession($, on, 'claude-sonnet[1m]')
  await $.command.run({ command: 'effort', args: 'ultracode on' })
  await $.command.run({ command: 'model', args: OVERDRIVE })
  await clock.settle()
  await $.command.run({ command: 'model', args: 'claude-sonnet[1m]' })
  await clock.settle()
  expect(commands).toEqual(['effort ultracode on'])
})

test('leaves Ultracode alone when settings turn it on', async ($, on) => {
  const { commands, clock } = await startSession($, on, OVERDRIVE, { ultracode: true })
  await $.command.run({ command: 'model', args: 'claude-sonnet[1m]' })
  await clock.settle()
  expect(commands).toEqual([])
})

test('canceling /model preserves manual off until the user re-enters the workload', async ($, on) => {
  const { commands, clock } = await startSession($, on, OVERDRIVE)
  await $.command.run({ command: 'effort', args: 'ultracode off' })
  await $.command.run({ command: 'model', args: '' })
  await clock.settle()
  expect(commands).toEqual(['effort ultracode on', 'effort ultracode off'])
  await $.command.run({ command: 'model', args: WORKLOAD })
  await clock.settle()
  await $.command.run({ command: 'model', args: OVERDRIVE })
  await clock.settle()
  expect(commands).toEqual(['effort ultracode on', 'effort ultracode off', 'effort ultracode on'])
})
