import { createContext, useCallback, useContext } from 'react'

import type { ConversationDetail, RerunResult } from '@/api/conversations'
import type { ChangeRequest } from '@/api/stream'

import { conversationAt, NEW_CONVERSATION, type CanvasStore, type Conversation } from './state'

/** Navigation state: the question to put in the composer on arrival. */
export type DraftState = { draft: string }

export type CanvasContextValue = {
  store: CanvasStore
  /** `change`: a "Why did it change?" follow-up (7.2), sent to its own route. */
  ask: (key: string, question: string, parentId?: string, change?: ChangeRequest) => void
  retry: (key: string, cellId: string) => void
  stop: (cellId: string) => void
  newConversation: () => void
  /** Starts over at an empty `/` and asks this there, as a new conversation. */
  askNew: (question: string) => void
  /** Starts over at an empty `/`, with this question in the composer, not sent. */
  draftNew: (question: string) => void
  /** Starts over with a dashboard from one sentence (7.3): planned, then each question asked. */
  buildBoard: (request: string) => void
  /** Stops a board (its `Board.id`) while it is planned or asked: no more of its questions go out. */
  stopBoard: (boardId: string) => void
  /** Puts a saved conversation on the canvas, if nothing is there yet. */
  load: (conversation: ConversationDetail) => void
  /** Fresh rows for a saved cell. */
  applyRerun: (key: string, cellId: string, result: RerunResult) => void
  /** Removes a deleted conversation from this page's memory. */
  dropConversation: (conversationId: string) => void
}

/** Filled by CanvasProvider (AppShell), above the routes, so `/` → `/c/<id>` keeps the state. */
export const CanvasContext = createContext<CanvasContextValue | null>(null)

function useCanvas(): CanvasContextValue {
  const canvas = useContext(CanvasContext)
  if (canvas === null) throw new Error('This must be used inside <CanvasProvider>')
  return canvas
}

export type ConversationView = {
  conversation: Conversation
  /** A question is running: the composer and the examples wait (one question at a time). */
  busy: boolean
  ask: (question: string, parentId?: string, change?: ChangeRequest) => void
  /** Runs a failed cell's question again, in that cell. */
  retry: (cellId: string) => void
  /** Stops a running cell's question. */
  stop: (cellId: string) => void
  load: (conversation: ConversationDetail) => void
  applyRerun: (cellId: string, result: RerunResult) => void
}

/** One conversation (`key` = NEW_CONVERSATION or a conversation id), and a way to ask in it. */
export function useConversation(key: string): ConversationView {
  const { store, ask: askIn, retry: retryIn, stop, load, applyRerun: rerunIn } = useCanvas()

  const conversation = conversationAt(store, key)
  // A board being planned has no cell yet, but its questions are about to come here (audit QM-25):
  // a question typed meanwhile would race them for the conversation.
  const busy =
    conversation.cells.some((cell) => cell.status === 'running') ||
    conversation.board?.status === 'planning'
  const ask = useCallback(
    (question: string, parentId?: string, change?: ChangeRequest) =>
      askIn(key, question, parentId, change),
    [askIn, key],
  )
  const retry = useCallback((cellId: string) => retryIn(key, cellId), [retryIn, key])
  const applyRerun = useCallback(
    (cellId: string, result: RerunResult) => rerunIn(key, cellId, result),
    [rerunIn, key],
  )
  return { conversation, busy, ask, retry, stop, load, applyRerun }
}

/** What the history list does to the canvas. */
export function useHistoryActions() {
  const { newConversation, dropConversation, askNew } = useCanvas()
  return { newConversation, dropConversation, askNew }
}

/** Opens a new conversation with this question in the composer. Spends nothing until it's sent. */
export function useDraftNew(): (question: string) => void {
  return useCanvas().draftNew
}

/** Builds a dashboard from one sentence (7.3) in a new conversation. */
export function useBuildBoard(): (request: string) => void {
  return useCanvas().buildBoard
}

/** Stops a board while it runs (its Stop button, BoardView). */
export function useStopBoard(): (boardId: string) => void {
  return useCanvas().stopBoard
}

/** Starts over at an empty `/`. The old conversation stays at its own URL. */
export function useNewConversation(): () => void {
  return useCanvas().newConversation
}

/**
 * A question is running at `/` with no conversation id yet, or a board is being planned there.
 * Starting over (a new conversation) would cancel it, because its answer would have nowhere to land.
 */
export function useNewConversationBusy(): boolean {
  const conversation = conversationAt(useCanvas().store, NEW_CONVERSATION)
  return (
    conversation.id === null &&
    (conversation.cells.some(({ status }) => status === 'running') ||
      conversation.board?.status === 'planning')
  )
}
