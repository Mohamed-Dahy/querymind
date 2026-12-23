/**
 * The fake API's ratings and learned examples (U7.9b, PLAN 9.5). In `localStorage`, like the
 * watches, so a reload keeps them; tests start from the same seed (setup.ts clears localStorage).
 * The seed shows each state once: a 👍 to review, a 👎 with a note, one approved, one example.
 */
import type { Feedback, LearnedExample, MyRating, ReviewFilter } from '@/api/feedback'

import { getStored } from './conversations'

const KEY = 'querymind-mock-feedback'

type Stored = { items: Feedback[]; examples: LearnedExample[] }

const SEEN = '2026-12-02T10:00:00Z'
const SQL_1997 = "SELECT count(*) FROM orders WHERE order_date >= DATE '1997-01-01' LIMIT 1001"

function seed(): Stored {
  const good: Feedback = {
    id: '8c2a1f3e-0000-4000-8000-000000000001',
    conversation_id: '5d4c3b2a-0000-4000-8000-000000000000',
    n: 1,
    connection_id: null,
    rating: 1,
    comment: null,
    question: 'How many orders were placed in 1997?',
    sql: SQL_1997,
    status: 'new',
    created_at: '2026-12-03T09:12:00Z',
  }
  const wrong: Feedback = {
    ...good,
    id: '8c2a1f3e-0000-4000-8000-000000000002',
    n: 2,
    rating: -1,
    comment: 'It counted cancelled orders too.',
    question: 'How many orders shipped late?',
    sql: 'SELECT count(*) FROM orders WHERE shipped_date > required_date LIMIT 1001',
    created_at: '2026-12-03T09:20:00Z',
  }
  const approved: Feedback = {
    ...good,
    id: '8c2a1f3e-0000-4000-8000-000000000003',
    n: 3,
    question: 'What are the top 5 products by sales?',
    sql: 'SELECT p.product_name, sum(d.unit_price * d.quantity) AS sales FROM order_details d JOIN products p USING (product_id) GROUP BY 1 ORDER BY 2 DESC LIMIT 5',
    status: 'approved',
    created_at: SEEN,
  }
  return {
    items: [good, wrong, approved],
    examples: [
      {
        id: '9d3b2a4f-0000-4000-8000-000000000001',
        connection_id: null,
        question: approved.question,
        sql: approved.sql!,
        tables: ['order_details', 'products'],
        created_at: SEEN,
      },
    ],
  }
}

function load(): Stored {
  const raw = localStorage.getItem(KEY)
  return raw === null ? seed() : (JSON.parse(raw) as Stored)
}

function save(stored: Stored) {
  localStorage.setItem(KEY, JSON.stringify(stored))
}

const mine = (item: Feedback, conversationId: string) => item.conversation_id === conversationId

/** This user's ratings in one conversation (the mock has one user, so: every rating in it). */
export function mockRatings(conversationId: string): MyRating[] {
  return load()
    .items.filter((item) => mine(item, conversationId))
    .map(({ n, rating, comment }) => ({ n, rating, comment }))
}

/** Rate a turn: the question and SQL come from the saved turn, as on the real server. */
export function rateMockTurn(
  conversationId: string,
  n: number,
  rating: number,
  comment: string | null,
): MyRating {
  const stored = load()
  const reply = getStored(conversationId)?.saved_turns.find((turn) => turn.n === n)?.reply
  const others = stored.items.filter((item) => !(mine(item, conversationId) && item.n === n))
  const item: Feedback = {
    id: crypto.randomUUID(),
    conversation_id: conversationId,
    n,
    connection_id: null,
    rating,
    comment,
    question: reply?.question ?? `Turn ${n}`,
    sql: reply?.kind === 'answer' ? reply.sql : 'SELECT …',
    status: 'new',
    created_at: new Date().toISOString(),
  }
  save({ ...stored, items: [item, ...others] })
  return { n, rating, comment }
}

export function unrateMockTurn(conversationId: string, n: number) {
  const stored = load()
  save({
    ...stored,
    items: stored.items.filter((item) => !(mine(item, conversationId) && item.n === n)),
  })
}

export function mockReviewQueue(filter: ReviewFilter): Feedback[] {
  const wanted = (item: Feedback) => {
    switch (filter) {
      case 'good':
        return item.rating === 1 && item.status === 'new'
      case 'wrong':
        return item.rating === -1 && item.status === 'new'
      default:
        return item.status === filter
    }
  }
  return load()
    .items.filter(wanted)
    .sort((a, b) => b.created_at.localeCompare(a.created_at))
}

/** Approve a 👍: a new example. `undefined`: no such rating; `null`: a 👎 (409). */
export function approveMockFeedback(id: string): LearnedExample | null | undefined {
  const stored = load()
  const item = stored.items.find((one) => one.id === id)
  if (item === undefined) return undefined
  if (item.rating !== 1 || item.sql === null) return null
  const example: LearnedExample = {
    id: crypto.randomUUID(),
    connection_id: item.connection_id,
    question: item.question,
    sql: item.sql,
    tables: [],
    created_at: new Date().toISOString(),
  }
  save({
    items: stored.items.map((one) => (one.id === id ? { ...one, status: 'approved' } : one)),
    examples: [example, ...stored.examples],
  })
  return example
}

export function dismissMockFeedback(id: string): Feedback | undefined {
  const stored = load()
  const item = stored.items.find((one) => one.id === id)
  if (item === undefined) return undefined
  const dismissed: Feedback = { ...item, status: 'dismissed' }
  save({ ...stored, items: stored.items.map((one) => (one.id === id ? dismissed : one)) })
  return dismissed
}

export function mockExamples(): LearnedExample[] {
  return load().examples
}

export function removeMockExample(id: string) {
  const stored = load()
  save({ ...stored, examples: stored.examples.filter((example) => example.id !== id) })
}
