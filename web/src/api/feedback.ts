/**
 * 👍/👎 on answers and the admins' review of them (9.5, U7.9b). The asker rates their own saved
 * answers; an admin of the workspace turns good ones into learned examples the agent sees next
 * time. The server copies the question and SQL from the saved turn: the client only says which.
 */
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { api, call } from './client'
import type { components, operations } from './schema'

type Schemas = components['schemas']
export type Feedback = Schemas['Feedback']
export type LearnedExample = Schemas['LearnedExample']
export type MyRating = Schemas['MyRating']
export type Rating = Schemas['FeedbackBody']['rating']
type ReviewQuery = NonNullable<operations['review_queue_admin_feedback_get']['parameters']['query']>

/** The review tab's lists: the two queues, then what was already reviewed. */
export const REVIEW_FILTERS = ['good', 'wrong', 'approved', 'dismissed'] as const
export type ReviewFilter = (typeof REVIEW_FILTERS)[number]

const FILTER_QUERIES: Record<ReviewFilter, ReviewQuery> = {
  good: { rating: 'good', status: 'new' },
  wrong: { rating: 'wrong', status: 'new' },
  approved: { status: 'approved' },
  dismissed: { status: 'dismissed' },
}

const TIMEOUT_MS = 10_000

/** One conversation's ratings by this user: `[...RATINGS_KEY, conversationId]`. */
export const RATINGS_KEY = ['ratings'] as const
export const REVIEW_KEY = ['feedback-review'] as const
export const EXAMPLES_KEY = ['learned-examples'] as const

export function getMyRatings(conversationId: string, signal?: AbortSignal): Promise<MyRating[]> {
  return call(TIMEOUT_MS, signal, (s) =>
    api.GET('/conversations/{conversation_id}/feedback', {
      params: { path: { conversation_id: conversationId } },
      signal: s,
    }),
  ).then(({ ratings }) => ratings)
}

export function rateTurn(
  conversationId: string,
  n: number,
  rating: Rating,
  comment: string | null = null,
): Promise<MyRating> {
  return call(TIMEOUT_MS, undefined, (s) =>
    api.PUT('/conversations/{conversation_id}/turns/{n}/feedback', {
      params: { path: { conversation_id: conversationId, n } },
      body: { rating, comment },
      signal: s,
    }),
  )
}

export async function unrateTurn(conversationId: string, n: number): Promise<void> {
  await call(TIMEOUT_MS, undefined, (s) =>
    api.DELETE('/conversations/{conversation_id}/turns/{n}/feedback', {
      params: { path: { conversation_id: conversationId, n } },
      signal: s,
    }),
  )
}

export function getReviewQueue(filter: ReviewFilter, signal?: AbortSignal): Promise<Feedback[]> {
  return call(TIMEOUT_MS, signal, (s) =>
    api.GET('/admin/feedback', { params: { query: FILTER_QUERIES[filter] }, signal: s }),
  ).then(({ items }) => items)
}

export function approveFeedback(id: string): Promise<LearnedExample> {
  return call(TIMEOUT_MS, undefined, (s) =>
    api.POST('/admin/feedback/{feedback_id}/approve', {
      params: { path: { feedback_id: id } },
      signal: s,
    }),
  )
}

export function dismissFeedback(id: string): Promise<Feedback> {
  return call(TIMEOUT_MS, undefined, (s) =>
    api.POST('/admin/feedback/{feedback_id}/dismiss', {
      params: { path: { feedback_id: id } },
      signal: s,
    }),
  )
}

export function getLearnedExamples(signal?: AbortSignal): Promise<LearnedExample[]> {
  return call(TIMEOUT_MS, signal, (s) => api.GET('/admin/examples', { signal: s })).then(
    ({ examples }) => examples,
  )
}

export async function removeExample(id: string): Promise<void> {
  await call(TIMEOUT_MS, undefined, (s) =>
    api.DELETE('/admin/examples/{example_id}', {
      params: { path: { example_id: id } },
      signal: s,
    }),
  )
}

/**
 * This user's ratings in one conversation, by turn: one request shared by every answer in it.
 * A failure (feedback off on this server) reads as "not rated yet": the buttons still work or
 * say why they can't.
 */
export function useMyRatings(conversationId: string) {
  return useQuery({
    queryKey: [...RATINGS_KEY, conversationId],
    queryFn: ({ signal }) => getMyRatings(conversationId, signal),
    select: (ratings) => new Map(ratings.map((rating) => [rating.n, rating])),
  })
}

export function useReviewQueue(filter: ReviewFilter) {
  return useQuery({
    queryKey: [...REVIEW_KEY, filter],
    queryFn: ({ signal }) => getReviewQueue(filter, signal),
    placeholderData: (previous) => previous,
  })
}

export function useLearnedExamples() {
  return useQuery({ queryKey: EXAMPLES_KEY, queryFn: ({ signal }) => getLearnedExamples(signal) })
}

/** An approve moves an item out of its queue and adds an example: both lists are read again. */
export function useRefreshReview() {
  const queryClient = useQueryClient()
  return () =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: REVIEW_KEY }),
      queryClient.invalidateQueries({ queryKey: EXAMPLES_KEY }),
    ])
}

export function useApproveFeedback() {
  const refresh = useRefreshReview()
  return useMutation({ mutationFn: approveFeedback, onSuccess: refresh })
}

export function useDismissFeedback() {
  const refresh = useRefreshReview()
  return useMutation({ mutationFn: dismissFeedback, onSuccess: refresh })
}
