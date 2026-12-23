/**
 * A tab opened before a deploy still asks for the old build's file names. The server only has the
 * new ones, so the first lazy part the tab hasn't loaded yet (the answer cell, a chart, a page)
 * gets a 404. Vite then fires `vite:preloadError` on window (production builds only): we reload
 * once, so the tab picks up the new build. The answer that asked for it is saved and in the URL by
 * then, so it comes back after the reload (audit QM-24).
 *
 * Not reloaded: offline (the reload would show the browser's offline page), or a second time
 * within RELOAD_GAP_MS (the file is really missing, and reloading again would loop). Then the error
 * goes on to the route's error page (RouteError), which says what happened and has a Reload button.
 */

/** Kept for the tab's life (sessionStorage survives a reload): when we last reloaded for this. */
const RELOADED_AT = 'querymind:stale-chunk-reload'

/** Two failures this close together are one broken build, not two deploys. */
export const RELOAD_GAP_MS = 30_000

/** Errors that came from a file that didn't load, for RouteError's message. */
const failedLoads = new WeakSet<object>()

export type ReloadDeps = {
  reload: () => void
  /** null: the browser refuses storage (some private modes); then we never reload on our own. */
  storage: () => Pick<Storage, 'getItem' | 'setItem'> | null
  now: () => number
  online: () => boolean
}

/** What a vite:preloadError event carries: the error the import failed with. */
type PreloadErrorEvent = Event & { payload?: unknown }

/** The real browser: tests pass their own. */
function browserDeps(): ReloadDeps {
  return {
    reload: reloadPage,
    storage: () => window.sessionStorage,
    now: () => Date.now(),
    online: () => navigator.onLine,
  }
}

/** Reloads the page (the Reload button, and the automatic reload). */
export function reloadPage(): void {
  window.location.reload()
}

/** The error came from a file of the app that didn't load (see vite:preloadError above). */
export function isStaleChunkError(error: unknown): boolean {
  return typeof error === 'object' && error !== null && failedLoads.has(error)
}

/**
 * Reloads the tab if that is safe and wasn't just done. Only then is the event's default prevented:
 * otherwise Vite throws the error on, and the route's error page shows it.
 */
export function handleStaleChunk(event: PreloadErrorEvent, deps: ReloadDeps): void {
  const { payload } = event
  if (typeof payload === 'object' && payload !== null) failedLoads.add(payload)
  if (!deps.online()) return

  const now = deps.now()
  try {
    const storage = deps.storage()
    if (storage === null) return
    const last = Number(storage.getItem(RELOADED_AT))
    // A clock that went back (last > now) also counts as "just reloaded": never loop.
    if (Number.isFinite(last) && now - last < RELOAD_GAP_MS) return
    storage.setItem(RELOADED_AT, String(now))
  } catch {
    // Storage that throws (full, or blocked): we can't remember the reload, so don't do one.
    return
  }
  event.preventDefault()
  deps.reload()
}

/** Starts listening (main.tsx, before the first render). Returns a function that stops it. */
export function listenForStaleChunks(
  target: Window = window,
  deps: ReloadDeps = browserDeps(),
): () => void {
  const listener = (event: Event) => handleStaleChunk(event, deps)
  target.addEventListener('vite:preloadError', listener)
  return () => target.removeEventListener('vite:preloadError', listener)
}
