/**
 * Watches and the alerts inbox (8.1, U7.8): turn a saved answer into an alert or a scheduled
 * report, and read what they found. The server copies the answer's question and SQL from the
 * saved turn: the client only says which answer.
 */
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { api, call } from './client'
import type { components } from './schema'

export type Watch = components['schemas']['Watch']
export type WatchCreate = components['schemas']['WatchCreate']
export type WatchKind = WatchCreate['kind']
export type Schedule = components['schemas']['Schedule']
export type InboxItem = components['schemas']['InboxItem']
export type InboxList = components['schemas']['InboxList']

export const WATCHES_KEY = ['watches'] as const
export const INBOX_KEY = ['inbox'] as const
const TIMEOUT_MS = 10_000
// A watch's first run reads the database once (like a re-run), so it gets a re-run's time.
const CREATE_TIMEOUT_MS = 30_000
/** How often the menu asks for new alerts. Schedules are at most hourly: a minute is plenty. */
export const INBOX_POLL_MS = 60_000

export function listWatches(signal?: AbortSignal): Promise<Watch[]> {
  return call(TIMEOUT_MS, signal, (s) => api.GET('/watches', { signal: s })).then(
    ({ watches }) => watches,
  )
}

export function createWatch(body: WatchCreate): Promise<Watch> {
  return call(CREATE_TIMEOUT_MS, undefined, (s) => api.POST('/watches', { body, signal: s }))
}

export async function deleteWatch(id: string): Promise<void> {
  await call(TIMEOUT_MS, undefined, (s) =>
    api.DELETE('/watches/{watch_id}', { params: { path: { watch_id: id } }, signal: s }),
  )
}

export function runWatch(id: string): Promise<Watch> {
  return call(CREATE_TIMEOUT_MS, undefined, (s) =>
    api.POST('/watches/{watch_id}/run', { params: { path: { watch_id: id } }, signal: s }),
  )
}

export function resumeWatch(id: string): Promise<Watch> {
  return call(TIMEOUT_MS, undefined, (s) =>
    api.POST('/watches/{watch_id}/resume', { params: { path: { watch_id: id } }, signal: s }),
  )
}

export function getInbox(signal?: AbortSignal): Promise<InboxList> {
  return call(TIMEOUT_MS, signal, (s) => api.GET('/inbox', { signal: s }))
}

export async function markRead(id: string | null): Promise<void> {
  await call(TIMEOUT_MS, undefined, (s) =>
    id === null
      ? api.POST('/inbox/read-all', { signal: s })
      : api.POST('/inbox/{item_id}/read', { params: { path: { item_id: id } }, signal: s }),
  )
}

/** The inbox, asked for again every minute while a page shows it (the menu's count does). */
export function useInbox({ enabled = true }: { enabled?: boolean } = {}) {
  return useQuery({
    queryKey: INBOX_KEY,
    queryFn: ({ signal }) => getInbox(signal),
    refetchInterval: INBOX_POLL_MS,
    enabled,
  })
}

export function useWatches() {
  return useQuery({ queryKey: WATCHES_KEY, queryFn: ({ signal }) => listWatches(signal) })
}

/** Watches and the inbox are refreshed together: a run changes both. */
export function useRefreshAlerts() {
  const queryClient = useQueryClient()
  return () =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: WATCHES_KEY }),
      queryClient.invalidateQueries({ queryKey: INBOX_KEY }),
    ])
}

export function useCreateWatch() {
  const refresh = useRefreshAlerts()
  return useMutation({ mutationFn: createWatch, onSuccess: refresh })
}

/** The browser's time zone ("Europe/Berlin"): schedules run at the user's own hours. */
export function browserTimeZone(): string {
  return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'
}

export const WEEKDAYS = [
  'Monday',
  'Tuesday',
  'Wednesday',
  'Thursday',
  'Friday',
  'Saturday',
  'Sunday',
] as const

/** "09:00": hours are whole, so this is the same in every language. */
export function hourLabel(hour: number): string {
  return `${String(hour).padStart(2, '0')}:00`
}

/** A schedule in words: "Every hour", "Every day at 09:00", "Every Sunday at 09:00". */
export function scheduleInWords(schedule: Schedule): string {
  const hour = hourLabel(schedule.hour ?? 9)
  switch (schedule.every) {
    case 'hour':
      return 'Every hour'
    case 'day':
      return `Every day at ${hour}`
    case 'week':
      return `Every ${WEEKDAYS[schedule.weekday ?? 0] ?? 'Monday'} at ${hour}`
  }
}
