/**
 * The email check (8.3, U7.8b): alerts and reports are emailed only to an address its owner
 * proved is theirs, by opening a link sent to it. The link's token comes after `#`, so it never
 * reaches a server log; the /verify-email page sends it here.
 */
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { api, call } from './client'
import type { components } from './schema'

export type EmailCheckStatus = components['schemas']['EmailCheckStatus']

export const EMAIL_CHECK_KEY = ['email-check'] as const
const TIMEOUT_MS = 10_000
// Sending the link waits for the mail server.
const SEND_TIMEOUT_MS = 30_000

export function getEmailStatus(signal?: AbortSignal): Promise<EmailCheckStatus> {
  return call(TIMEOUT_MS, signal, (s) => api.GET('/auth/email-check', { signal: s }))
}

export async function sendCheckLink(): Promise<void> {
  await call(SEND_TIMEOUT_MS, undefined, (s) => api.POST('/auth/email-check', { signal: s }))
}

export function confirmEmail(token: string): Promise<EmailCheckStatus> {
  return call(TIMEOUT_MS, undefined, (s) =>
    api.POST('/auth/email-check/confirm', { body: { token }, signal: s }),
  )
}

/** Is email on, and is my address checked? Shared by the Alerts page and the watch dialog. */
export function useEmailStatus() {
  return useQuery({ queryKey: EMAIL_CHECK_KEY, queryFn: ({ signal }) => getEmailStatus(signal) })
}

export function useSendCheckLink() {
  return useMutation({ mutationFn: sendCheckLink })
}

export function useConfirmEmail() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: confirmEmail,
    onSuccess: (status) => queryClient.setQueryData(EMAIL_CHECK_KEY, status),
  })
}

/** Where a link's token waits while its owner logs in (the login redirect drops the `#` part).
 * This tab only, gone when it closes; removed as soon as the token is used. */
export const PENDING_TOKEN_KEY = 'querymind-email-check-token'

/** The token from `#token=…`, or null. */
export function tokenFromHash(hash: string): string | null {
  const token = new URLSearchParams(hash.replace(/^#/, '')).get('token')
  return token && token.length >= 20 ? token : null
}
