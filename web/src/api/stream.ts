/**
 * POST /ask/stream: the same question as `ask()` in client.ts, but the agent's steps arrive as they
 * happen. It is read with `fetch`, because the browser's own EventSource can only send a GET.
 */
import {
  ApiError,
  ask,
  ASK_TIMEOUT_MS,
  ASK_URL,
  checkedReply,
  errorFrom,
  isErrorBody,
} from './client'
import type { AskReply, AskRequest } from './client'
import { authFetch } from './session'
import type { components } from './schema'

// Listed by hand, because openapi-typescript can't read FastAPI's stream description. The members
// are still the generated types, and trace.ts's exhaustive switch fails tsc when one is missing.
type Schemas = components['schemas']
export type TraceEvent =
  | Schemas['StepEvent']
  | Schemas['SchemaEvent']
  | Schemas['RewriteEvent']
  | Schemas['ExamplesEvent']
  | Schemas['SqlEvent']
  | Schemas['ValidatedEvent']
  | Schemas['AttemptFailedEvent']
  | Schemas['CheckedEvent']
export type StreamEvent = TraceEvent | Schemas['FinalEvent'] | Schemas['ErrorEvent']

/** "Why did it change?" (7.2): what to explain, sent to POST /ask/change/stream. */
export type ChangeRequest = Schemas['ChangeRequest']
export type ChangeAskRequest = Schemas['ChangeAskRequest']
export type ChangeBreakdown = Schemas['ChangeBreakdown']

// The API sends a ping every 15 s while it works. This long with no bytes at all means a dead line.
export const STREAM_IDLE_TIMEOUT_MS = 45_000

/**
 * Server-Sent Events text → the `data` of each complete event. Feed it pieces of any size: what
 * can't be finished yet waits for the next piece. Comments (the pings) and other fields are skipped.
 */
export function createSseParser(): (text: string) => string[] {
  let buffer = ''
  let data: string[] = []
  return (text) => {
    buffer += text
    // A line ends with \n, \r\n or \r. A \r at the very end may be half of a \r\n, so it waits.
    const lines = buffer.split(/\r\n|\n|\r(?!$)/)
    buffer = lines.pop() ?? ''
    const events: string[] = []
    for (const line of lines) {
      if (line === '') {
        if (data.length > 0) events.push(data.join('\n'))
        data = []
      } else if (line.startsWith('data:')) {
        data.push(line.slice('data:'.length).replace(/^ /, ''))
      }
    }
    return events
  }
}

/**
 * The stream broke without the API saying why. `neverStarted`: something in between answered
 * instead of the API, so the question surely never ran, and asking `POST /ask` once is safe.
 */
class StreamBroken extends Error {
  readonly neverStarted: boolean

  constructor(message: string, neverStarted = false) {
    super(message)
    this.neverStarted = neverStarted
  }
}

/** A proxy's own "can't reach / can't hand it on" (no body of ours): the API never got it. */
const NEVER_REACHED = new Set([502, 503])

const TOTAL_TIMEOUT = 'total'
const IDLE_TIMEOUT = 'idle'

async function readStream(
  body: AskRequest | ChangeAskRequest,
  signal: AbortSignal | undefined,
  onEvent: (event: TraceEvent) => void,
): Promise<AskReply> {
  // A "Why did it change?" question has its own route (7.2); everything else is the same.
  const url = 'change' in body ? `${ASK_URL}/change/stream` : `${ASK_URL}/stream`
  // Our own timers (not AbortSignal.timeout), so tests can fast-forward them.
  const timeout = new AbortController()
  const total = setTimeout(() => timeout.abort(TOTAL_TIMEOUT), ASK_TIMEOUT_MS)
  let idle = setTimeout(() => timeout.abort(IDLE_TIMEOUT), STREAM_IDLE_TIMEOUT_MS)
  const combined = signal ? AbortSignal.any([signal, timeout.signal]) : timeout.signal
  let reader: ReadableStreamDefaultReader<Uint8Array> | undefined
  let answered = false // a response (its status line) came back

  try {
    // authFetch: with the access token, refreshed once on a 401 (U7.1).
    const response = await authFetch(
      new Request(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
        signal: combined,
      }),
    )
    answered = true
    if (!response.ok) {
      const error: unknown = await response.json().catch(() => undefined)
      // Our API said why (a bad question, say): shown. A proxy's 502/503 without our body: the API
      // never got the question. Anything else (a 504 after waiting, a 500 page) may have run it.
      if (isErrorBody(error) || !NEVER_REACHED.has(response.status)) {
        throw errorFrom(response.status, error)
      }
      throw new StreamBroken(`HTTP ${response.status}`, true)
    }
    // Something in between answered with a page (a proxy, a portal): the API never saw it.
    if (!response.headers.get('Content-Type')?.includes('text/event-stream') || !response.body) {
      throw new StreamBroken('not an event stream', true)
    }

    reader = response.body.getReader()
    // stream: true keeps a character split between two chunks for the next one.
    const decoder = new TextDecoder()
    const parse = createSseParser()
    for (;;) {
      const { done, value } = await reader.read()
      if (done) throw new StreamBroken('it ended without a final event')
      clearTimeout(idle) // any bytes count, pings too
      idle = setTimeout(() => timeout.abort(IDLE_TIMEOUT), STREAM_IDLE_TIMEOUT_MS)
      for (const data of parse(decoder.decode(value, { stream: true }))) {
        const event = JSON.parse(data) as StreamEvent
        if (event.type === 'final') return checkedReply(event.reply)
        if (event.type === 'error') throw errorFrom(200, event.error)
        onEvent(event)
      }
    }
  } catch (error) {
    if (signal?.aborted) throw error // the caller's own cancel: passed on, not a failure
    if (timeout.signal.reason === TOTAL_TIMEOUT) {
      throw new ApiError('api_timeout', 'The API took too long to answer.')
    }
    if (error instanceof ApiError || error instanceof StreamBroken) throw error
    if (error instanceof SyntaxError) {
      throw new ApiError('bad_response', 'The API sent an unexpected response.')
    }
    // No reply at all, and not our silence timer: the request didn't get through (or its answer
    // didn't). It may have reached the API, so no second try: the user can ask again.
    if (!answered && timeout.signal.reason !== IDLE_TIMEOUT) {
      throw new ApiError('api_unreachable', "Can't reach the QueryMind API. Is it running?")
    }
    throw new StreamBroken(String(error))
  } finally {
    clearTimeout(total)
    clearTimeout(idle)
    // Closes the connection. After an answer that does nothing; after a failure, it stops the run.
    void reader?.cancel().catch(() => {})
  }
}

export type AskStreamOptions = {
  signal?: AbortSignal | undefined
  /** Called with each step, as it happens. */
  onEvent: (event: TraceEvent) => void
}

/**
 * Ask a question and hear each step. Resolves with the `POST /ask` reply, and rejects with an
 * ApiError (or, for the caller's own cancel, its AbortError).
 *
 * It asks `POST /ask` once instead only when the API surely never got the question: a proxy's
 * 502/503, or a page instead of a stream (a proxy that can't stream, say). Never after silence, an
 * empty stream or a lost connection (audit QM-28): the first run may still be going on the server,
 * and a second one would run, cost and save the question twice. A "Why did it change?" question
 * has no plain route to fall back on.
 */
export async function askStream(
  body: AskRequest | ChangeAskRequest,
  { signal, onEvent }: AskStreamOptions,
): Promise<AskReply> {
  try {
    return await readStream(body, signal, onEvent)
  } catch (error) {
    if (!(error instanceof StreamBroken)) throw error
    if (!error.neverStarted || 'change' in body) {
      throw new ApiError(
        'stream_interrupted',
        'The connection to the API was lost before the answer arrived.',
      )
    }
    return ask(body, signal)
  }
}
