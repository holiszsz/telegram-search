import { useLogger } from '@guiiai/logg'
import { eq } from 'drizzle-orm'
import { describe, expect, it, vi } from 'vitest'

import { mockDB } from '../../db/mock'
import { accountJoinedChatsTable } from '../../schemas/account-joined-chats'
import { accountsTable } from '../../schemas/accounts'
import { chatMessagesTable } from '../../schemas/chat-messages'
import { joinedChatsTable } from '../../schemas/joined-chats'
import { usersTable } from '../../schemas/users'
import { generateDefaultAccountSettings } from '../../utils/account-settings'
import { createEmbeddingCatchUp } from '../embedding-catch-up'

const since = '2026-12-04T15:00:00-05:00'
const cutoff = Date.parse(since)
const model = 'nomic-embed-text:latest'
const embedding = Array.from({ length: 768 }, () => 1)
const logger = useLogger('embedding-catch-up:test')

function successResponse(count: number) {
  return Response.json({ model, data: Array.from({ length: count }, (_, index) => ({ index, embedding })) })
}

async function fixture() {
  const db = await mockDB({ accountsTable, accountJoinedChatsTable, chatMessagesTable, joinedChatsTable, usersTable })
  const settings = generateDefaultAccountSettings()
  settings.embedding = { apiBase: 'https://gateway.example.invalid/v1/', apiKey: 'fake-key', model, dimension: 768, batchSize: 20 }
  const [account] = await db.insert(accountsTable).values({ platform_user_id: 'test-account', settings }).returning()
  const [chat] = await db.insert(joinedChatsTable).values({ platform: 'telegram', chat_type: 'user', chat_id: 'test-chat' }).returning()
  await db.insert(accountJoinedChatsTable).values({ account_id: account.id, joined_chat_id: chat.id })

  async function insert(overrides: Partial<typeof chatMessagesTable.$inferInsert> = {}) {
    const [row] = await db.insert(chatMessagesTable).values({
      platform: 'telegram',
      platform_message_id: '1',
      in_chat_type: 'user',
      in_chat_id: chat.chat_id,
      owner_account_id: account.id,
      content: 'fixture text',
      created_at: cutoff,
      updated_at: cutoff + 500,
      ...overrides,
    }).returning()
    return row
  }

  async function read(id: string) {
    const [row] = await db.select().from(chatMessagesTable).where(eq(chatMessagesTable.id, id))
    return row
  }

  return { db, insert, read, account, settings }
}

describe('embedding catch-up', () => {
  it.each([undefined, '2026-12-04T15:00:00', '2026-02-30T15:00:00Z'])('does not issue database scans when the cutoff is disabled or invalid (%s)', async (configuredSince) => {
    const { db } = await fixture()
    const begin = vi.spyOn(db, 'transaction')
    const request = vi.fn<typeof fetch>()
    try {
      const worker = createEmbeddingCatchUp({ db, logger, since: configuredSince, request })
      expect(worker.enabled).toBe(false)
      await worker.run()
      expect(begin).not.toHaveBeenCalled()
      expect(request).not.toHaveBeenCalled()
    }
    finally {
      begin.mockRestore()
    }
  })

  it('enforces the database cutoff and ACL, and stores missing or mismatched embeddings together with their model', async () => {
    const { db, insert, read } = await fixture()
    const historical = await insert({ created_at: cutoff - 1, updated_at: cutoff + 500, content: 'historical message' })
    const missing = await insert({ platform_message_id: '2', content: 'missing', platform_timestamp: cutoff - 1 })
    const mismatch = await insert({ platform_message_id: '3', content: 'other model', content_vector_model: 'old-model', content_vector_768: embedding })
    const complete = await insert({ platform_message_id: '4', content: 'complete', content_vector_model: model, content_vector_768: embedding })
    const deleted = await insert({ platform_message_id: '5', content: 'deleted', deleted_at: cutoff + 1 })
    const hidden = await insert({ platform_message_id: '6', content: 'hidden', in_chat_id: 'other-chat' })
    const request = vi.fn<typeof fetch>().mockImplementation(async (_url, options) => {
      const { input } = JSON.parse(String(options?.body))
      expect(input).toHaveLength(2)
      expect(input).toEqual(expect.arrayContaining(['missing', 'other model']))
      return successResponse(2)
    })
    const worker = createEmbeddingCatchUp({ db, logger, since, request })
    await worker.run()
    // Already-correct rows drop out of the next scan.
    await worker.run()

    expect(request).toHaveBeenCalledTimes(1)
    expect(request.mock.calls[0][0].toString()).toBe('https://gateway.example.invalid/v1/embeddings')
    expect(await read(missing.id)).toMatchObject({ content_vector_768: embedding, content_vector_model: model, updated_at: missing.updated_at })
    expect(await read(mismatch.id)).toMatchObject({ content_vector_768: embedding, content_vector_model: model })
    expect(await read(complete.id)).toEqual(complete)
    expect(await read(historical.id)).toEqual(historical)
    expect(await read(deleted.id)).toEqual(deleted)
    expect(await read(hidden.id)).toEqual(hidden)
  })

  it.each([429, 503])('backs off on gateway HTTP %s and respects Retry-After', async (status) => {
    const { db, insert, read } = await fixture()
    const row = await insert()
    let time = cutoff + 1000
    const retryAfter = status === 429 ? new Date(time + 600_000).toUTCString() : '600'
    const request = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(Response.json({ error: { code: 'game_active' } }, { status, headers: { 'Retry-After': retryAfter } }))
      .mockResolvedValueOnce(successResponse(1))
    const worker = createEmbeddingCatchUp({ db, logger, since, request, now: () => time, random: () => 0 })

    await worker.run()
    time += 300_000
    await worker.run()
    expect(request).toHaveBeenCalledTimes(1)
    expect(await read(row.id)).toEqual(row)

    time += 300_000
    await worker.run()
    expect(request).toHaveBeenCalledTimes(2)
    expect(await read(row.id)).toMatchObject({ content_vector_model: model, content_vector_768: embedding })
  })

  it('resumes after isolation in the same worker and re-reads pending rows after each delay', async () => {
    const { db, insert, read } = await fixture()
    const row = await insert()
    let time = cutoff + 1000
    const error = { code: 'gateway_recovery_state_unknown' }
    const request = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(Response.json({ error }, { status: 503 }))
      .mockResolvedValueOnce(Response.json({ error }, { status: 503, headers: { 'Retry-After': '900' } }))
      .mockResolvedValueOnce(successResponse(1))
    const worker = createEmbeddingCatchUp({ db, logger, since, request, now: () => time, random: () => 0 })

    // The old worker latched a pre-admission refusal until the app restarted.
    for (const [index, delay] of [300_000, 900_000].entries()) {
      await worker.run()
      expect(worker.nextRunAt(time)).toBe(time + delay)
      time += delay - 1
      await worker.run()
      expect(request).toHaveBeenCalledTimes(index + 1)
      expect(await read(row.id)).toEqual(row)
      time++
    }

    // Another writer finished the old row during backoff. Do not replay its body.
    await db.update(chatMessagesTable).set({ content_vector_768: embedding, content_vector_model: model }).where(eq(chatMessagesTable.id, row.id))
    const pending = await insert({ platform_message_id: '2', content: 'new pending text', created_at: time })
    await worker.run()
    expect(request).toHaveBeenCalledTimes(3)
    expect(JSON.parse(String(request.mock.calls[2][1]?.body)).input).toEqual([pending.content])
    expect(await read(pending.id)).toMatchObject({ content_vector_model: model, content_vector_768: embedding })
    expect(worker.nextRunAt(time)).toBe(time + 300_000)
    time += 300_000
    await worker.run()
    expect(request).toHaveBeenCalledTimes(3)
  })

  it('honors an embedding opt-out during isolation without restarting or sending the row', async () => {
    const { db, insert, read, account, settings } = await fixture()
    const row = await insert()
    let time = cutoff + 1000
    const request = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(Response.json({ error: { code: 'gateway_recovery_state_unknown' } }, { status: 503 }))
      .mockResolvedValueOnce(successResponse(1))
    const worker = createEmbeddingCatchUp({ db, logger, since, request, now: () => time, random: () => 0 })
    await worker.run()
    settings.messageProcessing.resolvers.disabledResolvers.push('embedding')
    await db.update(accountsTable).set({ settings }).where(eq(accountsTable.id, account.id))
    time += 300_000
    await worker.run()
    expect(request).toHaveBeenCalledTimes(1)
    expect(await read(row.id)).toEqual(row)

    settings.messageProcessing.resolvers.disabledResolvers = []
    await db.update(accountsTable).set({ settings }).where(eq(accountsTable.id, account.id))
    time += 300_000
    await worker.run()
    expect(request).toHaveBeenCalledTimes(2)
    expect(await read(row.id)).toMatchObject({ content_vector_model: model, content_vector_768: embedding })
  })

  it.each([
    [401, 'unauthorized'],
    [403, 'gateway_recovery_state_unknown'],
    [429, 'gateway_recovery_state_unknown'],
    [503, 'embedding_model_digest_mismatch'],
  ] as const)('keeps HTTP %s %s paused until restart', async (status, code) => {
    const { db, insert, read } = await fixture()
    const row = await insert()
    const request = vi.fn<typeof fetch>().mockResolvedValue(Response.json({ error: { code } }, { status, headers: { 'Retry-After': '1' } }))
    const worker = createEmbeddingCatchUp({ db, logger, since, request })
    await worker.run()
    expect(worker.nextRunAt(Date.now())).toBeUndefined()
    await worker.run()
    expect(request).toHaveBeenCalledTimes(1)
    expect(await read(row.id)).toEqual(row)
  })

  it('does not overwrite a newer message version written during the remote call', async () => {
    const { db, insert, read } = await fixture()
    const row = await insert()
    const newerVector = Array.from({ length: 768 }, () => 2)
    const request = vi.fn<typeof fetch>().mockImplementation(async () => {
      await db.update(chatMessagesTable).set({
        content: 'new text',
        updated_at: cutoff + 10_000,
        content_vector_768: newerVector,
        content_vector_model: 'newer-model',
      }).where(eq(chatMessagesTable.id, row.id))
      return successResponse(1)
    })

    await createEmbeddingCatchUp({ db, logger, since, request }).run()
    expect(request).toHaveBeenCalledTimes(1)
    expect(await read(row.id)).toMatchObject({ content: 'new text', updated_at: cutoff + 10_000, content_vector_768: newerVector, content_vector_model: 'newer-model' })
  })

  it('leaves the row pending if the round budget expires before writing', async () => {
    const { db, insert, read } = await fixture()
    const row = await insert()
    let time = cutoff + 1000
    const request = vi.fn<typeof fetch>().mockImplementation(async () => {
      time += 30_001
      return successResponse(1)
    })

    await createEmbeddingCatchUp({ db, logger, since, request, now: () => time }).run()
    expect(request).toHaveBeenCalledTimes(1)
    expect(await read(row.id)).toEqual(row)
  })

  it('limits each round to ten inputs and returns for the remaining messages on the next page', async () => {
    const { db, insert } = await fixture()
    for (let id = 1; id <= 11; id++)
      await insert({ platform_message_id: String(id), content: `message ${id}` })

    const request = vi.fn<typeof fetch>().mockResolvedValueOnce(successResponse(10)).mockResolvedValueOnce(successResponse(1))
    const worker = createEmbeddingCatchUp({ db, logger, since, request })
    await Promise.all([worker.run(), worker.run()])
    expect(request).toHaveBeenCalledTimes(1)
    expect(JSON.parse(String(request.mock.calls[0][1]?.body)).input).toHaveLength(10)

    await worker.run()
    expect(request).toHaveBeenCalledTimes(2)
    expect(JSON.parse(String(request.mock.calls[1][1]?.body)).input).toHaveLength(1)
  })
})
