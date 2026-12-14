// Strata sends machine-readable codes. Never log arbitrary response text or error messages.
const gatewayReasons = new Set([
  'benchmark_in_progress',
  'deepseek_reserves_large_model_resources',
  'embedding_invalid_upstream',
  'embedding_model_digest_mismatch',
  'embedding_upstream_rejected',
  'embedding_upstream_unavailable',
  'endpoint_not_shared',
  'execution_unresolved',
  'expectation_not_supported',
  'game_active',
  'gateway_recovery_state_unknown',
  'gpu_busy',
  'invalid_embedding_request',
  'invalid_input',
  'maintenance',
  'maintenance_drain',
  'model_state_unknown',
  'monitor_unknown',
  'other_model_loaded',
  'request_too_large',
  'resource_low',
  'resource_metrics_unavailable',
  'stabilizing',
  'unauthorized',
])

export function embeddingRetryAfter(value: string | null, now: number) {
  if (!value)
    return undefined
  if (/^\d+$/.test(value)) {
    const delay = Number(value) * 1000
    return Number.isSafeInteger(delay + now) ? delay : undefined
  }
  if (!/^[A-Z][a-z]{2}(?:,|[a-z]+,| )/.test(value))
    return undefined
  const timestamp = Date.parse(value)
  return Number.isFinite(timestamp) ? Math.max(0, timestamp - now) : undefined
}

export async function embeddingRefusal(response: Response) {
  const body: { error?: { code?: unknown } } | null = await response.json().catch(() => null)
  const code = body?.error?.code
  return typeof code === 'string' && gatewayReasons.has(code) ? code : 'unclassified_refusal'
}

export function terminalEmbeddingRefusal(reason: string) {
  return reason === 'gateway_recovery_state_unknown' || reason === 'embedding_model_digest_mismatch'
}
