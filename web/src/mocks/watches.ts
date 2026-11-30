/**
 * The fake API's watches and alerts inbox (U7.8). In `localStorage`, like the conversations, so a
 * reload keeps them; tests start from the same seed every time (setup.ts clears localStorage).
 * The seed shows each state once: an alert that fired (unread), a report (read), a paused watch.
 */
import type { InboxItem, Watch, WatchCreate } from '@/api/watches'
import { mockUser } from './session'

const KEY = 'querymind-mock-watches'
export const MOCK_MAX_WATCHES = 10

type Stored = { watches: Watch[]; inbox: InboxItem[] }

const SEEN = '2026-11-29T08:00:00Z'
const RUN = '2026-11-30T08:00:00Z'

function owner() {
  return { user_id: mockUser.id, workspace_id: mockUser.workspace.id }
}

function seed(): Stored {
  const monthly: Watch = {
    id: '6a0e0d1c-0000-4000-8000-000000000001',
    ...owner(),
    connection_id: null,
    kind: 'alert',
    name: 'Monthly sales',
    question: 'What were the total sales per month in 1997?',
    sql: 'SELECT EXTRACT(MONTH FROM o.order_date) AS month, SUM(…) AS sales FROM orders o …',
    schedule: { every: 'day', hour: 9, weekday: 0, timezone: 'Europe/Berlin' },
    email: false,
    next_run_at: '2026-12-01T08:00:00Z',
    last_run_at: RUN,
    last_status: 'Unusual value: sales on 12: 71,398 is far above the usual 50,114.',
    last_value: null,
    failures: 0,
    paused_reason: null,
    created_at: SEEN,
  }
  const categories: Watch = {
    ...monthly,
    id: '6a0e0d1c-0000-4000-8000-000000000002',
    kind: 'report',
    name: 'Sales by category',
    question: 'What is the total sales amount per category?',
    schedule: { every: 'week', hour: 9, weekday: 6, timezone: 'Europe/Berlin' },
    last_status: 'Failed: The database isn’t reachable right now.',
    last_value: 1_265_793,
    failures: 3,
    paused_reason:
      'Paused after 3 failed runs in a row. Last: The database isn’t reachable right now.',
  }
  return {
    watches: [monthly, categories],
    inbox: [
      {
        id: '7b1f0e2d-0000-4000-8000-000000000001',
        watch_id: monthly.id,
        kind: 'anomaly',
        title: 'Unusual: Monthly sales',
        body: 'sales on 12: 71,398 is far above the usual 50,114.',
        numbers: {},
        created_at: RUN,
        read_at: null,
      },
      {
        id: '7b1f0e2d-0000-4000-8000-000000000002',
        watch_id: categories.id,
        kind: 'report',
        title: 'Sales by category',
        body: 'Sales by category: total 1,265,793. Top: Beverages 286,527, Dairy Products 251,331, Confections 177,099.',
        numbers: { value: 1_265_793 },
        created_at: SEEN,
        read_at: SEEN,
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

export function listMockWatches(): Watch[] {
  return load().watches
}

export function getMockInbox() {
  const { inbox } = load()
  const newest = [...inbox].sort((a, b) => b.created_at.localeCompare(a.created_at))
  return { items: newest, unread: inbox.filter((item) => item.read_at === null).length }
}

/** A new watch, or null when the user already has the most (`watch_limit`). */
export function addMockWatch(body: WatchCreate): Watch | null {
  const stored = load()
  if (stored.watches.length >= MOCK_MAX_WATCHES) return null
  const now = new Date().toISOString()
  const watch: Watch = {
    id: crypto.randomUUID(),
    ...owner(),
    connection_id: null,
    kind: body.kind,
    name: body.name,
    question: `Turn ${body.n} of ${body.conversation_id}`,
    sql: 'SELECT …',
    schedule: body.schedule,
    email: body.email,
    next_run_at: now,
    last_run_at: null,
    last_status: null,
    last_value: null,
    failures: 0,
    paused_reason: null,
    created_at: now,
  }
  save({ ...stored, watches: [...stored.watches, watch] })
  return watch
}

export function removeMockWatch(id: string) {
  const stored = load()
  save({
    watches: stored.watches.filter((watch) => watch.id !== id),
    inbox: stored.inbox.filter((item) => item.watch_id !== id),
  })
}

/** "Run now": an alert finds an unusual value, a report writes its numbers; the pause lifts. */
export function runMockWatch(id: string): Watch | null {
  const stored = load()
  const watch = stored.watches.find((one) => one.id === id)
  if (watch === undefined) return null
  const now = new Date().toISOString()
  const body =
    watch.kind === 'alert'
      ? 'sales on 12: 71,398 is far above the usual 50,114.'
      : `${watch.name}: total 1,265,793, no change since the last report.`
  const ran: Watch = {
    ...watch,
    last_run_at: now,
    last_status: watch.kind === 'alert' ? `Unusual value: ${body}` : body,
    failures: 0,
    paused_reason: null,
  }
  const item: InboxItem = {
    id: crypto.randomUUID(),
    watch_id: id,
    kind: watch.kind === 'alert' ? 'anomaly' : 'report',
    title: watch.kind === 'alert' ? `Unusual: ${watch.name}` : watch.name,
    body,
    numbers: {},
    created_at: now,
    read_at: null,
  }
  save({
    watches: stored.watches.map((one) => (one.id === id ? ran : one)),
    inbox: [...stored.inbox, item],
  })
  return ran
}

export function resumeMockWatch(id: string): Watch | null {
  const stored = load()
  const watch = stored.watches.find((one) => one.id === id)
  if (watch === undefined) return null
  const resumed: Watch = { ...watch, paused_reason: null, failures: 0 }
  save({ ...stored, watches: stored.watches.map((one) => (one.id === id ? resumed : one)) })
  return resumed
}

/** Mark one item read, or all (`id` null). */
export function readMockItems(id: string | null) {
  const stored = load()
  const now = new Date().toISOString()
  save({
    ...stored,
    inbox: stored.inbox.map((item) =>
      item.read_at === null && (id === null || item.id === id) ? { ...item, read_at: now } : item,
    ),
  })
}

// --- The email check (8.3, U7.8b) ---

const EMAIL_KEY = 'querymind-mock-email-checked-at'
/** A link the mock "sent": any token that starts with this works (`/verify-email#token=…`). */
export const MOCK_CHECK_TOKEN = 'mock-email-check-token-0123456789'

/** Email is on in mock mode; the address starts unchecked. */
export function mockEmailStatus() {
  return { email_on: true, email: mockUser.email, checked_at: localStorage.getItem(EMAIL_KEY) }
}

/** The address checked by a link, or null for a link that doesn't work. */
export function confirmMockEmail(token: string) {
  if (!token.startsWith('mock-')) return null
  localStorage.setItem(EMAIL_KEY, new Date().toISOString())
  return mockEmailStatus()
}
