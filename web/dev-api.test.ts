import { createServer as createHttpServer, type Server } from 'node:http'
import type { AddressInfo } from 'node:net'
import { createServer, resolveConfig, type ViteDevServer } from 'vite'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { azArgs, devApiTarget, LOOPBACK, proxyFor, serverOptions, type Lookup } from './dev-api.ts'

const HOST = 'ca-spa-api.purplesky-1a2b3c4d.uksouth.azurecontainerapps.io'
const ORIGIN = `https://${HOST}`
const SUBSCRIPTION = '00000000-0000-4000-8000-0000000000aa'
const HOSTED = {
  SPA_DEV_API: ORIGIN,
  SPA_DEV_AZURE_SUBSCRIPTION: SUBSCRIPTION,
  SPA_DEV_RESOURCE_GROUP: 'rg-spa',
  SPA_DEV_API_APP: 'ca-spa-api',
}
const ingress = (fqdn = HOST, external = true): Lookup => async () => ({ fqdn, external })

describe('the dev server API target', () => {
  it('is the local API when nothing is set', async () => {
    expect(await devApiTarget({}, ingress())).toBe(LOOPBACK)
  })

  it('is the hosted API only when it is the verified ingress of the named app', async () => {
    expect(await devApiTarget(HOSTED, ingress())).toBe(ORIGIN)
  })

  it.each([
    ['a partial override', { SPA_DEV_API: ORIGIN }],
    ['no verification at all', { ...HOSTED, SPA_DEV_API_APP: '' }],
    ['http', { ...HOSTED, SPA_DEV_API: `http://${HOST}` }],
    ['a trailing slash', { ...HOSTED, SPA_DEV_API: `${ORIGIN}/` }],
    ['a path', { ...HOSTED, SPA_DEV_API: `${ORIGIN}/api` }],
    ['a port', { ...HOSTED, SPA_DEV_API: `${ORIGIN}:443` }],
    ['userinfo', { ...HOSTED, SPA_DEV_API: `https://user@${HOST}` }],
    ['a query', { ...HOSTED, SPA_DEV_API: `${ORIGIN}?x=1` }],
    ['a suffix spoof', { ...HOSTED, SPA_DEV_API: 'https://azurecontainerapps.io.evil.test' }],
    ['a path spoof', { ...HOSTED, SPA_DEV_API: 'https://evil.test/azurecontainerapps.io' }],
  ])('refuses %s', async (_, env) => {
    await expect(devApiTarget(env, ingress())).rejects.toThrow()
  })

  it('refuses another valid Container Apps host than the verified one', async () => {
    const sibling = { ...HOSTED, SPA_DEV_API: 'https://ca-other.purplesky-1a2b3c4d.uksouth.azurecontainerapps.io' }
    await expect(devApiTarget(sibling, ingress())).rejects.toThrow(/verified ingress/)
  })

  it('passes az exactly these arguments, with nothing a shell would split', () => {
    const args = azArgs(SUBSCRIPTION, 'rg-spa', 'ca-spa-api')
    expect(args).toEqual([
      'containerapp', 'show', '--subscription', SUBSCRIPTION, '--resource-group', 'rg-spa',
      '--name', 'ca-spa-api', '--query',
      '{fqdn:properties.configuration.ingress.fqdn,external:properties.configuration.ingress.external}',
      '-o', 'json',
    ])
    expect(args.some((a) => /[\s&|<>^%"]/.test(a))).toBe(false)
  })

  it.each([
    ['a subscription that is not a GUID', { ...HOSTED, SPA_DEV_AZURE_SUBSCRIPTION: 'sub & calc' }],
    ['a resource group with shell characters', { ...HOSTED, SPA_DEV_RESOURCE_GROUP: 'rg&calc' }],
    ['an app name with shell characters', { ...HOSTED, SPA_DEV_API_APP: 'ca-spa-api|calc' }],
  ])('refuses %s before any lookup', async (_, env) => {
    let looked = false
    const lookup: Lookup = async () => {
      looked = true
      return { fqdn: HOST, external: true }
    }
    await expect(devApiTarget(env, lookup)).rejects.toThrow()
    expect(looked).toBe(false)
  })

  it('refuses a failed lookup and an app without external ingress', async () => {
    const failing: Lookup = async () => {
      throw new Error('az failed')
    }
    await expect(devApiTarget(HOSTED, failing)).rejects.toThrow()
    await expect(devApiTarget(HOSTED, ingress(HOST, false))).rejects.toThrow(/external/)
  })
})

// The actual dev server, started through serverOptions, in front of a local upstream.
const open: Array<{ close: () => unknown }> = []
afterEach(async () => {
  for (const s of open.splice(0)) await s.close()
})

async function listen(handler: Parameters<typeof createHttpServer>[1]): Promise<Server> {
  const server = createHttpServer(handler)
  await new Promise<void>((done) => server.listen(0, '127.0.0.1', done))
  open.push({ close: () => new Promise((done) => server.close(done)) })
  return server
}

const port = (server: Server): number => (server.address() as AddressInfo).port

async function devServer(target: string): Promise<string> {
  const options = { ...(await serverOptions({}, ingress())), port: 0, strictPort: false, host: '127.0.0.1' }
  const vite: ViteDevServer = await createServer({
    configFile: false,
    logLevel: 'silent',
    server: { ...options, proxy: proxyFor(target) },
  })
  await vite.listen()
  open.push(vite)
  const address = vite.httpServer?.address()
  if (!address || typeof address === 'string') throw new Error('the dev server did not listen')
  return `http://127.0.0.1:${address.port}`
}

describe('the dev proxy in front of a hosted API', () => {
  it('passes an ordinary response through', async () => {
    const upstream = await listen((_, res) => {
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end('{"ok":true}')
    })
    const base = await devServer(`http://127.0.0.1:${port(upstream)}`)
    const response = await fetch(`${base}/api/v1/ping`)
    expect(response.status).toBe(200)
    expect(await response.json()).toEqual({ ok: true })
  })

  it('refuses a redirect, so nothing goes onward and the browser sees no Location', async () => {
    let onward = 0
    const elsewhere = await listen((_, res) => {
      onward += 1
      res.end('should never be reached')
    })
    const upstream = await listen((_, res) => {
      res.writeHead(302, { location: `http://127.0.0.1:${port(elsewhere)}/steal` })
      res.end()
    })
    const base = await devServer(`http://127.0.0.1:${port(upstream)}`)
    const response = await fetch(`${base}/api/v1/cases`, {
      redirect: 'manual',
      headers: { authorization: 'Bearer synthetic' },
    })
    expect(response.status).toBe(502)
    expect(response.headers.get('location')).toBeNull()
    expect(onward).toBe(0)
  })

  it('does not start when the hosted target is not verified', async () => {
    await expect(serverOptions({ ...HOSTED, SPA_DEV_API: 'https://other.azurecontainerapps.io' }, ingress()))
      .rejects.toThrow()
  })
})

// Started the way `npm run dev` starts it: through vite.config.ts, not serverOptions alone.
describe('the dev server started through vite.config.ts', () => {
  const start = () => resolveConfig({ configFile: 'vite.config.ts', logLevel: 'silent' }, 'serve')
  afterEach(() => vi.unstubAllEnvs())

  it('proxies the local API when nothing is set', async () => {
    for (const name of Object.keys(HOSTED)) vi.stubEnv(name, undefined)
    const { server } = await start()
    expect(server.proxy).toEqual(proxyFor(LOOPBACK))
    expect([server.port, server.strictPort]).toEqual([5174, true])
  })

  it('refuses to start on a partial hosted override', async () => {
    vi.stubEnv('SPA_DEV_API', ORIGIN)
    await expect(start()).rejects.toThrow()
  })
})
