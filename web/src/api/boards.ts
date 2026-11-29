/** A dashboard from one sentence (7.3): POST /boards/plan → a title and the questions to ask. */
import { api, call } from './client'
import type { components } from './schema'

export type BoardRequest = components['schemas']['BoardRequest']
export type BoardPlan = components['schemas']['BoardPlanResponse']

// One LLM call: about as long as writing one query.
const TIMEOUT_MS = 60_000

/** The longest request the API takes (api/boards.py). */
export const MAX_BOARD_REQUEST = 300

export function planBoard(body: BoardRequest, signal?: AbortSignal): Promise<BoardPlan> {
  return call(TIMEOUT_MS, signal, (s) => api.POST('/boards/plan', { body, signal: s }))
}
