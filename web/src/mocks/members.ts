/**
 * The fake API's workspace members (U7.1d), in localStorage like the saved databases: you (the
 * admin), an analyst whose rows are scoped to one region, and a viewer whose email isn't verified
 * (added before the audit's QM-06 check). A few emails show each refusal the add form must handle;
 * any other email is "someone who has signed up and verified their email". The fake API has email
 * on (mocks/watches.ts), so an unverified address is refused, as the real one would.
 *
 * Messages as recorded from the real API on 2026-11-16 (live, two accounts).
 */
import type { MemberInfo, Role } from '@/api/members'

import { LIMIT_MESSAGES } from './limits'
import { mockUser } from './session'

const KEY = 'querymind-mock-members'

/** Emails to type in the add form to see a refusal. */
export const MEMBER_TRIGGERS = {
  /** → `account_not_found` (404): they need to sign up first */
  unknownEmail: 'nobody@example.com',
  /** → `rate_limited` (429, wait 30 s) */
  tooManyEmail: 'too-many@example.com',
  /** → `email_not_verified` (409): signed up, never verified the address (audit QM-06) */
  unverifiedEmail: 'unverified@example.com',
} as const

export const MEMBER_MESSAGES = {
  account_not_found: 'No account has this email: they need to sign up first.',
  already_member: 'They are already a member of this workspace.',
  email_not_verified:
    "Their email isn't verified yet. Ask them to verify it on their Alerts page (it sends them a link), then add them again.",
  last_admin: 'A workspace needs an admin: make someone else an admin first.',
  member_not_found: 'This workspace has no such member.',
  rate_limited: LIMIT_MESSAGES.member_adds,
} as const

function seed(): MemberInfo[] {
  return [
    {
      user_id: mockUser.id,
      email: mockUser.email,
      role: 'admin',
      row_scope: null,
      added_at: '2026-11-02T09:00:00Z',
      email_checked: true,
    },
    {
      user_id: '5f0d6c1e-0000-4000-8000-000000000011',
      email: 'sam@example.com',
      role: 'analyst',
      row_scope: ['Eastern'],
      added_at: '2026-11-09T14:30:00Z',
      email_checked: true,
    },
    {
      user_id: '5f0d6c1e-0000-4000-8000-000000000012',
      email: 'lee@example.com',
      role: 'viewer',
      row_scope: null,
      added_at: '2026-11-12T08:15:00Z',
      email_checked: false,
    },
  ]
}

export function loadMockMembers(): MemberInfo[] {
  try {
    const stored = localStorage.getItem(KEY)
    return stored === null ? seed() : (JSON.parse(stored) as MemberInfo[])
  } catch {
    return seed()
  }
}

function saveAll(members: MemberInfo[]) {
  localStorage.setItem(KEY, JSON.stringify(members))
}

type Refusal = keyof typeof MEMBER_MESSAGES

export function addMockMember(email: string, role: Role): MemberInfo | Refusal {
  const address = email.trim().toLowerCase() // accounts are stored lower-case
  if (address === MEMBER_TRIGGERS.unknownEmail) return 'account_not_found'
  if (address === MEMBER_TRIGGERS.tooManyEmail) return 'rate_limited'
  if (address === MEMBER_TRIGGERS.unverifiedEmail) return 'email_not_verified'
  const all = loadMockMembers()
  if (all.some((member) => member.email === address)) return 'already_member'
  const added: MemberInfo = {
    user_id: crypto.randomUUID(),
    email: address,
    role,
    row_scope: null,
    added_at: new Date().toISOString(),
    email_checked: true,
  }
  saveAll([...all, added])
  return added
}

/** Is `userId` the last admin (whom the workspace can't lose)? */
function lastAdmin(all: MemberInfo[], userId: string): boolean {
  const admins = all.filter(({ role }) => role === 'admin')
  return admins.length === 1 && admins[0]!.user_id === userId
}

export function setMockRole(userId: string, role: Role): MemberInfo | Refusal {
  const all = loadMockMembers()
  const member = all.find((one) => one.user_id === userId)
  if (!member) return 'member_not_found'
  if (role !== 'admin' && lastAdmin(all, userId)) return 'last_admin'
  const changed = { ...member, role }
  saveAll(all.map((one) => (one.user_id === userId ? changed : one)))
  return changed
}

export function removeMockMember(userId: string): MemberInfo | Refusal {
  const all = loadMockMembers()
  const member = all.find((one) => one.user_id === userId)
  if (!member) return 'member_not_found'
  if (lastAdmin(all, userId)) return 'last_admin'
  saveAll(all.filter((one) => one.user_id !== userId))
  return member
}

/** The real API's refusals for a scope (safety/row_scope.py, api/row_scope.py). */
export const ROW_SCOPE_MESSAGES = {
  admin: "Admins always see every row: their scope can't be set.",
  empty: 'Give at least one value, or null for every row.',
} as const

/**
 * PUT /admin/members/{id}/row-scope: tags trimmed, kept once and sorted, as the real API stores
 * them; null = every row. An admin's can't be set.
 */
export function setMockRowScope(
  userId: string,
  scope: string[] | null,
): MemberInfo | 'member_not_found' | { refused: string } {
  const all = loadMockMembers()
  const member = all.find((one) => one.user_id === userId)
  if (!member) return 'member_not_found'
  if (member.role === 'admin') return { refused: ROW_SCOPE_MESSAGES.admin }
  const tags = scope === null ? null : [...new Set(scope.map((tag) => tag.trim()))].sort()
  if (tags !== null && (tags.length === 0 || tags.includes(''))) {
    return { refused: ROW_SCOPE_MESSAGES.empty }
  }
  const changed = { ...member, row_scope: tags }
  saveAll(all.map((one) => (one.user_id === userId ? changed : one)))
  return changed
}
