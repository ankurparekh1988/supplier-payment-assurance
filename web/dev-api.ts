// The dev server's API target: the local API by default, or exactly the verified hosted one.
// The client sends the analyst's bearer token to /api, so the hosted origin is never just a
// well-formed name: it must equal the ingress Azure reports for the named API app.
import { execFile } from 'node:child_process'
import type { IncomingMessage, ServerResponse } from 'node:http'
import type { ProxyOptions, ServerOptions } from 'vite'

export const LOOPBACK = 'http://127.0.0.1:8000'
const HOSTED = ['SPA_DEV_API', 'SPA_DEV_AZURE_SUBSCRIPTION', 'SPA_DEV_RESOURCE_GROUP', 'SPA_DEV_API_APP'] as const
const ORIGIN = /^https:\/\/[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*\.azurecontainerapps\.io$/

export interface Ingress {
  fqdn: string
  external: boolean
}
export type Lookup = (subscription: string, group: string, app: string) => Promise<Ingress>

const SUBSCRIPTION = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
const GROUP = /^[A-Za-z0-9_.-]{1,90}$/
const APP = /^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$/

// The lookup's arguments: no space or shell character, since Windows runs az through cmd.
export function azArgs(subscription: string, group: string, app: string): string[] {
  return ['containerapp', 'show', '--subscription', subscription, '--resource-group', group,
    '--name', app, '--query',
    '{fqdn:properties.configuration.ingress.fqdn,external:properties.configuration.ingress.external}',
    '-o', 'json']
}

// Read only: the app's ingress, as Azure reports it, through the owner's own az sign-in.
export const azureIngress: Lookup = (subscription, group, app) =>
  new Promise((resolve, reject) => {
    execFile(
      'az',
      azArgs(subscription, group, app),
      { shell: process.platform === 'win32', timeout: 60_000 },
      (error, stdout) => {
        if (error) return reject(new Error('the hosted API lookup failed'))
        try {
          const found = JSON.parse(stdout) as Partial<Ingress>
          resolve({ fqdn: String(found.fqdn ?? ''), external: found.external === true })
        } catch {
          reject(new Error('the hosted API lookup returned nothing usable'))
        }
      },
    )
  })

// The target, or an error that stops the dev server before anything is proxied.
export async function devApiTarget(
  env: Record<string, string | undefined>,
  lookup: Lookup = azureIngress,
): Promise<string> {
  const given = HOSTED.filter((name) => env[name])
  if (given.length === 0) return LOOPBACK
  if (given.length !== HOSTED.length) throw new Error(`set all of ${HOSTED.join(', ')}, or none`)
  const requested = env.SPA_DEV_API as string
  if (!ORIGIN.test(requested)) throw new Error('SPA_DEV_API must be exactly https://<host>.azurecontainerapps.io')
  const [subscription, group, app] = [
    env.SPA_DEV_AZURE_SUBSCRIPTION as string, env.SPA_DEV_RESOURCE_GROUP as string, env.SPA_DEV_API_APP as string,
  ]
  // Checked before anything runs: these reach a command line.
  if (!SUBSCRIPTION.test(subscription) || !GROUP.test(group) || !APP.test(app)) {
    throw new Error('SPA_DEV_AZURE_SUBSCRIPTION, SPA_DEV_RESOURCE_GROUP or SPA_DEV_API_APP is malformed')
  }
  const ingress = await lookup(subscription, group, app)
  if (!ingress.external) throw new Error('the hosted API has no external ingress')
  const verified = `https://${ingress.fqdn}`
  if (!ORIGIN.test(verified) || verified !== requested) {
    throw new Error('SPA_DEV_API is not the verified ingress of the named API app')
  }
  return verified
}

// A redirect from the hosted API is never followed, by the proxy or by the browser.
const refuseRedirects: NonNullable<ProxyOptions['configure']> = (proxy) => {
  proxy.on('proxyRes', (upstream: IncomingMessage, _req: IncomingMessage, res: ServerResponse) => {
    const status = upstream.statusCode ?? 502
    if (status >= 300 && status < 400) {
      upstream.resume()
      res.writeHead(502, { 'content-type': 'text/plain' })
      res.end('redirect refused by the dev proxy')
      return
    }
    res.writeHead(status, upstream.headers)
    upstream.pipe(res)
  })
}

// The proxy for one target: the hosted one validates certificates and rewrites the host.
export function proxyFor(target: string): Record<string, string | ProxyOptions> {
  if (target === LOOPBACK) return { '/api': target, '/ready': target, '/health': target }
  const hosted: ProxyOptions = {
    target,
    changeOrigin: true,
    secure: true,
    followRedirects: false,
    selfHandleResponse: true,
    configure: refuseRedirects,
  }
  return { '/api': hosted, '/ready': hosted, '/health': hosted }
}

// The dev server's settings, used by vite.config.ts and by the startup test alike.
export async function serverOptions(
  env: Record<string, string | undefined>,
  lookup: Lookup = azureIngress,
): Promise<ServerOptions> {
  const target = await devApiTarget(env, lookup)
  console.log(`Dev server: /api goes to ${target}`)
  return { host: 'localhost', port: 5174, strictPort: true, proxy: proxyFor(target) }
}
