import type { CoreDB } from '../db'

import { and, asc, count, eq, gte, isNull, min, ne, or, sql } from 'drizzle-orm'

import { accountJoinedChatsTable } from '../schemas/account-joined-chats'
import { accountsTable } from '../schemas/accounts'
import { chatMessagesTable } from '../schemas/chat-messages'
import { joinedChatsTable } from '../schemas/joined-chats'

const messages = chatMessagesTable
const vector = messages.content_vector_768
export const embeddingBatchSize = 10
export const embeddingTextByteLimit = 16 * 1024

interface Scope {
  accountId: string
  since: number
  model: string
}

export interface EmbeddingCursor {
  createdAt: number
  id: string
}

export function searchableEmbeddingText(accountId: string) {
  return and(
    eq(messages.platform, 'telegram'),
    eq(messages.deleted_at, 0),
    ne(messages.content, ''),
    // Match the vector search's joined-chat ACL, including legacy private rows with no owner.
    sql`EXISTS (
      SELECT 1 FROM ${joinedChatsTable}
      INNER JOIN ${accountJoinedChatsTable} ON ${accountJoinedChatsTable.joined_chat_id} = ${joinedChatsTable.id}
      WHERE ${accountJoinedChatsTable.account_id} = ${accountId}
        AND ${joinedChatsTable.platform} = ${messages.platform}
        AND ${joinedChatsTable.chat_id} = ${messages.in_chat_id}
        AND (${joinedChatsTable.chat_type} <> 'user' OR ${messages.owner_account_id} = ${accountId} OR ${messages.owner_account_id} IS NULL)
    )`,
  )
}

function pending({ accountId, since, model }: Scope) {
  return and(searchableEmbeddingText(accountId), gte(messages.created_at, since), or(isNull(vector), ne(messages.content_vector_model, model)))
}

function sameModelOrNoOtherVectors(model: string) {
  return or(eq(messages.content_vector_model, model), and(isNull(messages.content_vector_1024), isNull(messages.content_vector_1536)))
}

// Bound database work independently of the remote request, including lock waits.
const statementTimeout = sql`SET LOCAL statement_timeout = '2000ms'`

export async function findEmbeddingAccounts(db: CoreDB) {
  return db.transaction(async (tx) => {
    await tx.execute(statementTimeout)
    return tx.select({ id: accountsTable.id, settings: accountsTable.settings })
      .from(accountsTable)
      .where(eq(accountsTable.platform, 'telegram'))
      .limit(2)
  })
}

export async function findEmbeddingPage(db: CoreDB, scope: Scope, cursor: EmbeddingCursor | undefined) {
  return db.transaction(async (tx) => {
    await tx.execute(statementTimeout)
    const filter = pending(scope)
    const [backlog] = await tx.select({ count: count(), oldestAt: min(messages.created_at) }).from(messages).where(filter)
    const rows = await tx.select({
      id: messages.id,
      createdAt: messages.created_at,
      updatedAt: messages.updated_at,
      model: messages.content_vector_model,
      content: sql<string | null>`CASE WHEN octet_length(${messages.content}) <= ${embeddingTextByteLimit} THEN ${messages.content} END`,
      canLabel: sql<boolean>`${sameModelOrNoOtherVectors(scope.model)}`,
    }).from(messages).where(and(
      filter,
      cursor && sql`(${messages.created_at}, ${messages.id}) > (${cursor.createdAt}::bigint, ${cursor.id}::uuid)`,
    )).orderBy(asc(messages.created_at), asc(messages.id)).limit(embeddingBatchSize)
    return { backlog, rows }
  })
}

export type EmbeddingRow = Awaited<ReturnType<typeof findEmbeddingPage>>['rows'][number]
export type EmbeddingInputRow = EmbeddingRow & { content: string }

export async function writeMessageEmbeddings(db: CoreDB, scope: Scope, updates: { row: EmbeddingInputRow, embedding: number[] }[]) {
  const matches = updates.map(({ row }) => and(
    eq(messages.id, row.id),
    eq(messages.created_at, row.createdAt),
    eq(messages.updated_at, row.updatedAt),
    eq(messages.content, row.content),
    eq(messages.content_vector_model, row.model),
  ))
  const embeddings = sql.join(updates.map(({ row, embedding }) =>
    sql`WHEN ${row.id}::uuid THEN ${sql.param(embedding, vector)}::vector`,
  ), sql` `)

  return db.transaction(async (tx) => {
    await tx.execute(statementTimeout)
    return tx.update(messages).set({
      content_vector_768: sql`CASE ${messages.id} ${embeddings} ELSE ${vector} END`,
      content_vector_model: scope.model,
    }).where(and(pending(scope), sameModelOrNoOtherVectors(scope.model), or(...matches))).returning()
  })
}
