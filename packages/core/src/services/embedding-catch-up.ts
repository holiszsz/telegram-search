import type { Logger } from '@guiiai/logg'

import type { CoreDB } from '../db'
import type { EmbeddingCursor, EmbeddingInputRow, EmbeddingRow } from '../models/embedding-catch-up'

import { safeParse } from 'valibot'

import { embeddingBatchSize, findEmbeddingAccounts, findEmbeddingPage, writeMessageEmbeddings } from '../models/embedding-catch-up'
import { embeddingConfigSchema } from '../types/account-settings'
import { catchUpEndpoint, catchUpModel, createCatchUpRequest, embeddingRequestByteLimit, fetchCatchUpEmbeddings } from './embedding-catch-up-gateway'

const scanInterval = 5 * 60_000
const maxBackoff = 30 * 60_000
const roundBudget = 30_000
const writeReserve = 3_000
const encoder = new TextEncoder()

interface Options {
  db: CoreDB
  logger: Logger
  since?: string
  now?: () => number
  random?: () => number
  request?: typeof fetch
}

export function parseEmbeddingCutover(value: string) {
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?(?:Z|[+-]\d{2}:\d{2})$/.test(value))
    return undefined

  const calendarDate = value.slice(0, 10)
  const midnight = new Date(`${calendarDate}T00:00:00Z`)
  if (!Number.isFinite(midnight.getTime()) || !midnight.toISOString().startsWith(calendarDate) || value.slice(11, 13) === '24')
    return undefined

  const timestamp = Date.parse(value)
  return Number.isFinite(timestamp) ? timestamp : undefined
}

function prepareBatch(rows: EmbeddingRow[], logger: Logger) {
  const inputs: EmbeddingInputRow[] = []
  let body = ''
  let lastScanned: EmbeddingCursor | undefined
  for (const row of rows) {
    if (!row.content?.trim() || !row.canLabel) {
      const reason = row.canLabel ? 'invalid_text' : 'other_dimension_model_conflict'
      logger.withFields({ messageId: row.id, reason }).warn('Embedding catch-up deferred a message')
    }
    else {
      const candidate = createCatchUpRequest([...inputs.map(input => input.content), row.content])
      if (encoder.encode(candidate).byteLength > embeddingRequestByteLimit)
        break

      inputs.push({ ...row, content: row.content })
      body = candidate
    }
    lastScanned = { createdAt: row.createdAt, id: row.id }
  }
  return { inputs, body, lastScanned }
}

export function createEmbeddingCatchUp({ db, logger, since, now = Date.now, random = Math.random, request = globalThis.fetch }: Options) {
  logger = logger.withContext('core:embedding-catch-up')
  const cutoff = since?.trim() ? parseEmbeddingCutover(since.trim()) : undefined
  if (since?.trim() && cutoff === undefined)
    logger.warn('Invalid TG_SEARCH_EMBEDDING_CATCH_UP_SINCE, embedding catch-up is disabled')

  let active: AbortController | undefined
  let stopped = false
  let pauseReason: string | undefined
  let retryAt = 0
  let backoff = scanInterval
  let cursor: EmbeddingCursor | undefined
  let previousAccountId: string | undefined

  async function run() {
    if (cutoff === undefined || stopped || active || pauseReason || now() < retryAt)
      return

    const controller = new AbortController()
    active = controller
    const deadline = now() + roundBudget
    try {
      // The server has no global account selector. A singleton persisted Telegram account is unambiguous.
      const accounts = await findEmbeddingAccounts(db)
      if (accounts.length !== 1) {
        logger.withFields({ reason: accounts.length ? 'ambiguous_account' : 'missing_account' }).debug('Embedding catch-up idle')
        return
      }

      const account = accounts[0]
      if (previousAccountId !== account.id) {
        cursor = undefined
        previousAccountId = account.id
      }
      // The user may have disabled embeddings while the worker was backing off.
      const resolvers = account.settings?.messageProcessing?.resolvers ?? account.settings?.resolvers
      if (resolvers?.disabledResolvers?.includes('embedding'))
        return

      const settings = safeParse(embeddingConfigSchema, account.settings?.embedding ?? {})
      const endpoint = settings.success ? catchUpEndpoint(settings.output) : undefined
      if (!settings.success || !endpoint) {
        logger.withFields({ reason: 'gateway_configuration_incomplete' }).warn('Embedding catch-up idle')
        return
      }

      if (controller.signal.aborted || now() >= deadline - writeReserve)
        return

      const scope = { accountId: account.id, since: cutoff, model: catchUpModel }
      const { backlog, rows } = await findEmbeddingPage(db, scope, cursor)
      const oldestAgeMs = backlog.oldestAt === null ? null : Math.max(0, now() - Number(backlog.oldestAt))
      const roundLogger = logger.withFields({ pending: backlog.count, oldestAgeMs })
      const { inputs, body, lastScanned } = prepareBatch(rows, roundLogger)
      // Wrap after the last page so pending rows deferred by validation or a race are seen again.
      const nextCursor = rows.length < embeddingBatchSize && lastScanned?.id === rows.at(-1)?.id ? undefined : lastScanned
      if (!inputs.length) {
        cursor = nextCursor
        roundLogger.withFields({ written: 0 }).debug('Embedding catch-up round completed')
        return
      }

      const remaining = deadline - now() - writeReserve
      if (controller.signal.aborted || remaining <= 0)
        return

      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(remaining)])
      const result = await fetchCatchUpEmbeddings(request, endpoint, settings.output.apiKey, body, inputs.length, signal, now)
      if (controller.signal.aborted)
        return

      if (result.kind !== 'ok') {
        // Isolation rejects this batch before forwarding. Only the scheduled worker can rescan later.
        const isolated = result.status === 503 && result.gatewayReason === 'gateway_recovery_state_unknown'
        if (result.kind === 'pause' && !isolated) {
          pauseReason = result.reason
          roundLogger.withFields({ reason: pauseReason }).warn('Embedding catch-up paused until restart')
          return
        }

        const delay = Math.min(maxBackoff, backoff + Math.floor(random() * scanInterval))
        retryAt = Math.max(now() + delay, result.retryAt ?? 0)
        backoff = Math.min(maxBackoff, backoff * 2)
        roundLogger.withFields({ reason: result.reason, retryAt }).warn('Embedding catch-up backed off')
        return
      }

      if (now() > deadline - writeReserve)
        return

      const written = await writeMessageEmbeddings(db, scope, inputs.map((row, index) => ({ row, embedding: result.vectors[index] })))
      cursor = nextCursor
      backoff = scanInterval
      roundLogger.withFields({ attempted: inputs.length, written: written.length }).log('Embedding catch-up round completed')
    }
    catch {
      logger.withFields({ reason: 'database_operation_failed' }).warn('Embedding catch-up round deferred')
    }
    finally {
      active = undefined
    }
  }

  return {
    enabled: cutoff !== undefined,
    run,
    nextRunAt(lastStartedAt: number) {
      if (!stopped && !pauseReason)
        return Math.max(lastStartedAt + scanInterval, retryAt)
    },
    stop() {
      stopped = true
      active?.abort()
    },
  }
}

export function startEmbeddingCatchUp(options: Options) {
  const worker = createEmbeddingCatchUp(options)
  if (!worker.enabled)
    return worker.stop

  const now = options.now ?? Date.now
  let timer: ReturnType<typeof setTimeout> | undefined
  async function tick() {
    const startedAt = now()
    await worker.run()
    const next = worker.nextRunAt(startedAt)
    if (next !== undefined)
      timer = setTimeout(tick, Math.min(2_147_483_647, Math.max(0, next - now())))
  }

  void tick()
  return () => {
    clearTimeout(timer)
    worker.stop()
  }
}
