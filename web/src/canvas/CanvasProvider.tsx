import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useCallback, useEffect, useMemo, useReducer, useRef, type ReactNode } from 'react'
import { useLocation, useNavigate } from 'react-router'

import { ApiError, type AskRequest } from '@/api/client'
import { planBoard } from '@/api/boards'
import { CONVERSATIONS_KEY, type ConversationDetail, type RerunResult } from '@/api/conversations'
import {
  askStream,
  type AskStreamOptions,
  type ChangeAskRequest,
  type ChangeRequest,
} from '@/api/stream'
import type { DatabaseId } from '@/api/explorer'
import { useDatabase } from '@/layout/useDatabase'
import { KEEP_FOCUS } from '@/layout/useFocusOnRouteChange'

import {
  canvasReducer,
  conversationAt,
  EMPTY_STORE,
  NEW_CONVERSATION,
  type CellError,
} from './state'
import { CanvasContext, type CanvasContextValue, type DraftState } from './useConversation'

// Cell and board ids only need to be unique on this page load (crypto.randomUUID needs HTTPS off
// localhost).
let lastCellId = 0
let lastBoardId = 0

/**
 * A board being planned or asked (audit QM-25). `named`: its first answer gave it a conversation,
 * so starting over leaves it running there. `stopped`: the user pressed its Stop. `cellId`: the
 * question it is asking now, to stop that too.
 */
type BoardRun = { controller: AbortController; named: boolean; stopped: boolean; cellId?: string }

/** How one question ended, for a caller that asks several in a row (a board, 7.3). */
type SendOutcome =
  | { ok: true; conversationId: string }
  | { ok: false; error: CellError }
  | { ok: false; cancelled: true }

const STOPPED: CellError = {
  code: 'stopped',
  message: 'A step that was already running may still finish on the server.',
}

/** Any failure as a cell error: the API's own code and message, or a generic one. */
function cellError(error: unknown): CellError {
  if (error instanceof ApiError) {
    const { code, message, status, retryAfterSeconds, limit } = error
    return {
      code,
      message,
      ...(status !== undefined && { status }),
      ...(limit !== undefined && { limit }),
      ...(retryAfterSeconds !== undefined && {
        retryAfterSeconds,
        retryAt: Date.now() + retryAfterSeconds * 1000,
      }),
    }
  }
  return { code: 'unexpected', message: 'Something went wrong in the browser. Please try again.' }
}

/**
 * Holds every conversation of this page load, and does the side effects the reducer can't:
 * it asks the API (POST /api/ask/stream), dispatches each step and the end, and puts a new
 * conversation's id in the URL.
 */
export function CanvasProvider({ children }: { children: ReactNode }) {
  const [store, dispatch] = useReducer(canvasReducer, EMPTY_STORE)
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const { pathname } = useLocation()
  // Asking is never retried automatically (queryClient.ts): every try spends LLM quota.
  const { mutateAsync } = useMutation({
    mutationFn: ({
      body,
      options,
    }: {
      body: AskRequest | ChangeAskRequest
      options: AskStreamOptions
    }) => askStream(body, options),
  })
  // Every running question, to cancel it. `named`: its conversation has an id already.
  // `stopped`: the user pressed Stop, so the cell stays and says so.
  const running = useRef(
    new Map<string, { controller: AbortController; named: boolean; stopped: boolean }>(),
  )
  // Every board still planning or asking, by its id (Board.id).
  const boards = useRef(new Map<string, BoardRun>())

  // The database a new conversation goes to (U7.1b): the switcher's choice.
  const database = useDatabase().id
  // The latest store, path and database, for code that runs after an await (or in a callback made
  // before the last render).
  const latest = useRef({ store, pathname, database })
  useEffect(() => {
    latest.current = { store, pathname, database }
  }, [store, pathname, database])

  // Unmounted (the workspace changed, U7.1d): its questions stop. Their answers belong to a
  // workspace this canvas no longer shows.
  // A board stops too, even while it is still being planned: its questions would go out with the
  // new workspace's token.
  useEffect(() => {
    const runs = running.current
    const boardRuns = boards.current
    return () => {
      for (const run of runs.values()) run.controller.abort()
      for (const board of boardRuns.values()) board.controller.abort()
    }
  }, [])

  // Asks the API for a cell that is already running, and dispatches what happened.
  const send = useCallback(
    async (
      key: string,
      cellId: string,
      question: string,
      {
        fresh = false,
        connectionId,
        change,
      }: { fresh?: boolean; connectionId?: DatabaseId; change?: ChangeRequest | undefined } = {},
    ): Promise<SendOutcome> => {
      // The id comes from the conversation, not the URL: a follow-up typed at `/` right after the
      // first answer must continue that conversation. `fresh`: it was only just reset, which
      // `latest` hasn't seen yet, so `new` could still lead to the old conversation.
      const conversation = conversationAt(latest.current.store, key)
      const conversationId = fresh ? null : conversation.id
      // A new conversation says its database; a follow-up doesn't (null there means "not said"
      // to the API, which keeps the conversation's own database).
      // Not `??`: null is a real answer here (the demo), not "unknown".
      const database =
        connectionId !== undefined
          ? connectionId
          : conversation.connectionId !== undefined
            ? conversation.connectionId
            : latest.current.database
      // Its id, not `key`: `new` may mean another conversation by the time the reply arrives.
      const target = conversationId ?? key
      const controller = new AbortController()
      const run = { controller, named: conversationId !== null, stopped: false }
      running.current.set(cellId, run)
      try {
        const reply = await mutateAsync({
          // 7.2: a "Why did it change?" question follows up an answer, so it always has an id.
          body:
            conversationId === null
              ? { question, conversation_id: null, connection_id: database }
              : change !== undefined
                ? { question, conversation_id: conversationId, change }
                : { question, conversation_id: conversationId },
          options: {
            signal: controller.signal,
            onEvent: (event) => dispatch({ key: target, type: 'traced', cellId, event }),
          },
        })
        dispatch({ key: target, type: 'replied', cellId, reply })
        // The API saved this turn before replying, so the history list can show it now.
        void queryClient.invalidateQueries({ queryKey: CONVERSATIONS_KEY })
        // The first reply named the conversation: put that name in the URL, so it can be
        // bookmarked and shared. Replace (Back skips the empty `/`), keep focus in the composer,
        // and only if the user is still on `/` (not if they went to Explore meanwhile).
        if (conversationId === null && latest.current.pathname === '/') {
          void navigate(`/c/${reply.conversation_id}`, { replace: true, state: KEEP_FOCUS })
        }
        return { ok: true, conversationId: reply.conversation_id }
      } catch (error) {
        // Cancelled by "New conversation": its cell is gone, so there is nothing to report.
        if (controller.signal.aborted && !run.stopped) return { ok: false, cancelled: true }
        const failure = run.stopped ? STOPPED : cellError(error)
        dispatch({ key: target, type: 'failed', cellId, error: failure })
        return { ok: false, error: failure }
      } finally {
        running.current.delete(cellId)
      }
    },
    [mutateAsync, navigate, queryClient],
  )

  // Only dispatch: stable, so effects can depend on them.
  const load = useCallback((conversation: ConversationDetail) => {
    dispatch({ type: 'loaded', conversation })
  }, [])
  const applyRerun = useCallback((key: string, cellId: string, result: RerunResult) => {
    dispatch({ key, type: 'rerun', cellId, result })
  }, [])
  const dropConversation = useCallback((conversationId: string) => {
    dispatch({ type: 'dropped', conversationId })
  }, [])

  const startOver = useCallback(
    (state?: DraftState) => {
      // A question with no conversation has nowhere to land after this, so it is cancelled. One
      // in a named conversation goes on: its answer waits at that URL (Back finds it), and
      // throwing it away wouldn't save the quota it has already spent.
      for (const { controller, named } of running.current.values()) {
        if (!named) controller.abort()
      }
      // The same for a board: before its first answer it has nowhere to go (audit QM-25: its
      // questions were sent into the fresh conversation). After it, it goes on in its own.
      for (const board of boards.current.values()) {
        if (!board.named) board.controller.abort()
      }
      dispatch({ type: 'reset' })
      // flushSync: the empty store and the new URL land in the same render. React Router would
      // otherwise navigate in a transition (a render React may finish later), and in between the
      // page still belongs to the old conversation's URL: a question sent then went into the old
      // conversation, and the canvas then showed an empty `/` (seen in e2e, 2026-11-24).
      void navigate('/', { state, flushSync: true })
    },
    [navigate],
  )

  // Stops one question; its cell stays and says so.
  const stop = useCallback((cellId: string) => {
    const run = running.current.get(cellId)
    if (run === undefined) return
    run.stopped = true
    run.controller.abort()
  }, [])

  // A dashboard from one sentence (7.3): plan it, then ask its questions one after another in one
  // new conversation. One at a time on purpose: each is a question for the rate limits, and the
  // first one names the conversation the others follow. A failure (a limit, Stop) ends it there.
  // Its own AbortController (audit QM-25): Stop, starting over before its first answer, and leaving
  // the workspace abort it. The plan request takes its signal, and it is checked after every await,
  // so a cancelled board sends no more questions.
  const buildBoard = useCallback(
    async (request: string) => {
      startOver()
      const connectionId = latest.current.database
      const boardId = `board-${++lastBoardId}`
      const run: BoardRun = { controller: new AbortController(), named: false, stopped: false }
      boards.current.set(boardId, run)
      const { signal } = run.controller
      let key = NEW_CONVERSATION
      // Cancelled? Then the board ends. Only Stop says so on the board: after starting over or a
      // workspace change, its page is gone.
      const cancelled = () => {
        if (!signal.aborted) return false
        if (run.stopped) dispatch({ key, type: 'boardEnded', status: 'stopped' })
        return true
      }
      try {
        dispatch({ key, type: 'boardStarted', boardId, request })
        let plan
        try {
          plan = await planBoard({ request, connection_id: connectionId }, signal)
        } catch (error) {
          if (cancelled()) return
          dispatch({ key, type: 'boardEnded', status: 'failed', error: cellError(error) })
          return
        }
        // The reply can arrive just after a Stop: its questions still aren't asked.
        if (cancelled()) return
        const { title, questions } = plan
        dispatch({ key, type: 'boardPlanned', title, questions })
        for (const [index, question] of questions.entries()) {
          if (cancelled()) return
          const cellId = `cell-${++lastCellId}`
          const first = index === 0
          dispatch({ key, type: 'asked', cellId, question, ...(first && { connectionId }) })
          dispatch({ key, type: 'boardAsked', cellId })
          run.cellId = cellId
          const outcome = await send(
            key,
            cellId,
            question,
            first ? { fresh: true, connectionId } : {},
          )
          run.cellId = undefined
          if (!outcome.ok) {
            // Cancelled: the user started over, and this board's page is gone. A Stop comes back
            // as an error (STOPPED), so the board says it stopped.
            if ('error' in outcome) {
              dispatch({ key, type: 'boardEnded', status: 'stopped', error: outcome.error })
            }
            return
          }
          // The board's own conversation from now on, even if the user opens another meanwhile.
          key = outcome.conversationId
          run.named = true
        }
        dispatch({ key, type: 'boardEnded', status: 'done' })
      } finally {
        boards.current.delete(boardId)
      }
    },
    [send, startOver],
  )

  // Stops a board: no more of its questions, and the one it is asking now stops too.
  const stopBoard = useCallback(
    (boardId: string) => {
      const board = boards.current.get(boardId)
      if (board === undefined) return
      board.stopped = true
      board.controller.abort()
      if (board.cellId !== undefined) stop(board.cellId)
    },
    [stop],
  )

  const value = useMemo<CanvasContextValue>(
    () => ({
      store,
      load,
      applyRerun,
      dropConversation,
      // Not `startOver` itself: a button's onClick would pass its click event in as the state.
      newConversation: () => startOver(),
      draftNew: (draft) => startOver({ draft }),
      buildBoard: (request) => void buildBoard(request),
      askNew: (question) => {
        startOver()
        const cellId = `cell-${++lastCellId}`
        const connectionId = latest.current.database
        dispatch({ key: NEW_CONVERSATION, type: 'asked', cellId, question, connectionId })
        void send(NEW_CONVERSATION, cellId, question, { fresh: true, connectionId })
      },
      ask: (key, question, parentId, change) => {
        const cellId = `cell-${++lastCellId}`
        // A new conversation's first question: it goes to the database chosen now.
        const fresh = conversationAt(latest.current.store, key)
        const connectionId =
          fresh.cells.length === 0 && fresh.id === null ? latest.current.database : undefined
        dispatch({
          key,
          type: 'asked',
          cellId,
          question,
          ...(parentId !== undefined && { parentId }),
          ...(connectionId !== undefined && { connectionId }),
          ...(change !== undefined && { change }),
        })
        void send(key, cellId, question, {
          ...(connectionId !== undefined && { connectionId }),
          change,
        })
      },
      retry: (key, cellId) => {
        const cell = conversationAt(latest.current.store, key).cells.find(
          ({ id, status }) => id === cellId && status === 'failed',
        )
        if (cell === undefined) return
        dispatch({ key, type: 'retried', cellId })
        void send(key, cellId, cell.question, { change: cell.change })
      },
      stop,
      stopBoard,
    }),
    [store, send, startOver, load, applyRerun, dropConversation, buildBoard, stop, stopBoard],
  )
  return <CanvasContext value={value}>{children}</CanvasContext>
}
