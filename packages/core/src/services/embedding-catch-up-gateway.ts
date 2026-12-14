import type { EmbeddingConfig } from '../types/account-settings'

import { embeddingRefusal, embeddingRetryAfter, terminalEmbeddingRefusal } from '../utils/embedding-http'

export const catchUpModel = 'nomic-embed-text:latest'
export const catchUpDimension = 768
export const embeddingRequestByteLimit = 256 * 1024

const temporaryReasons = new Set([
  'benchmark_in_progress',
  'execution_unresolved',
  'game_active',
  'gpu_busy',
  'maintenance',
  'maintenance_drain',
  'monitor_unknown',
  'other_model_loaded',
  'resource_low',
  'resource_metrics_unavailable',
  'stabilizing',
])

type GatewayResult
  = { kind: 'ok', vectors: number[][] }
    | { kind: 'retry' | 'pause', reason: string, retryAt?: number, status?: number, gatewayReason?: string }

export function catchUpEndpoint(settings: EmbeddingConfig): URL | undefined {
  const base = URL.parse(settings.apiBase)
  if (settings.model !== catchUpModel || settings.dimension !== catchUpDimension || !settings.apiKey.trim()
    || base?.protocol !== 'https:' || base.username || base.password || base.search || base.hash) {
    return undefined
  }

  return new URL('embeddings', `${base.href.replace(/\/$/, '')}/`)
}

export function createCatchUpRequest(input: string[]) {
  return JSON.stringify({ model: catchUpModel, dimensions: catchUpDimension, input })
}

async function gatewayRefusal(response: Response, now: () => number): Promise<GatewayResult> {
  const status = response.status
  const gatewayReason = await embeddingRefusal(response)
  if (response.status === 401 || response.status === 403)
    return { kind: 'pause', reason: 'gateway_auth_refused', status, gatewayReason }

  if (response.status === 429 || response.status === 503) {
    const timestamp = now()
    const delay = embeddingRetryAfter(response.headers.get('Retry-After'), timestamp)
    const retryAt = delay === undefined ? undefined : timestamp + delay
    if (terminalEmbeddingRefusal(gatewayReason))
      return { kind: 'pause', reason: gatewayReason, retryAt, status, gatewayReason }

    const reason = temporaryReasons.has(gatewayReason) ? gatewayReason : `gateway_http_${status}`
    return { kind: 'retry', reason, retryAt, status, gatewayReason }
  }

  if (response.status >= 500)
    return { kind: 'retry', reason: 'gateway_server_error', status, gatewayReason }

  return { kind: 'pause', reason: 'gateway_request_refused', status, gatewayReason }
}

export async function fetchCatchUpEmbeddings(
  request: typeof fetch,
  endpoint: URL,
  apiKey: string,
  body: string,
  expectedCount: number,
  signal: AbortSignal,
  now: () => number,
): Promise<GatewayResult> {
  try {
    const response = await request(endpoint, {
      method: 'POST',
      headers: { 'Authorization': `Bearer ${apiKey}`, 'Content-Type': 'application/json' },
      body,
      signal,
      redirect: 'error',
    })
    if (!response.ok)
      return await gatewayRefusal(response, now)

    const result: { model?: unknown, data?: unknown } | null = await response.json().catch(() => null)
    if (typeof result?.model === 'string' && result.model !== catchUpModel)
      return { kind: 'pause', reason: 'gateway_model_mismatch' }

    if (result?.model !== catchUpModel || !Array.isArray(result.data) || result.data.length !== expectedCount)
      return { kind: 'retry', reason: 'gateway_invalid_response' }

    const vectors: number[][] = []
    for (const [index, item] of result.data.entries()) {
      if (item?.index !== index || !Array.isArray(item.embedding) || item.embedding.length !== catchUpDimension
        || !item.embedding.every((value: unknown) => typeof value === 'number' && Number.isFinite(Math.fround(value)))) {
        return { kind: 'retry', reason: 'gateway_invalid_response' }
      }

      vectors.push(item.embedding)
    }
    return { kind: 'ok', vectors }
  }
  catch {
    return { kind: 'retry', reason: signal.aborted ? 'gateway_request_aborted' : 'gateway_unreachable' }
  }
}
