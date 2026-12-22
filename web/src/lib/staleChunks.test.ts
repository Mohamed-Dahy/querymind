import { afterEach, describe, expect, it, vi } from 'vitest'

import {
  handleStaleChunk,
  isStaleChunkError,
  listenForStaleChunks,
  RELOAD_GAP_MS,
  type ReloadDeps,
} from './staleChunks'

/** The event Vite fires when a lazy file fails to load (only built apps fire it, so tests do). */
function preloadError(
  payload: unknown = new TypeError('Failed to fetch dynamically imported module'),
) {
  const event = new Event('vite:preloadError', { cancelable: true })
  Object.assign(event, { payload })
  return event
}

/** A browser with a clock we move by hand and a sessionStorage of its own. */
function fakeBrowser({ online = true, storage = true } = {}) {
  const saved = new Map<string, string>()
  let time = 1_000_000
  const deps: ReloadDeps = {
    reload: vi.fn<() => void>(),
    storage: () =>
      storage
        ? {
            getItem: (key) => saved.get(key) ?? null,
            setItem: (key, value) => void saved.set(key, value),
          }
        : null,
    now: () => time,
    online: () => online,
  }
  return {
    deps,
    later: (ms: number) => {
      time += ms
    },
  }
}

afterEach(() => {
  sessionStorage.clear()
})

describe('handleStaleChunk', () => {
  it('reloads the first time, and stops Vite from throwing the error on', () => {
    const { deps } = fakeBrowser()
    const event = preloadError()

    handleStaleChunk(event, deps)

    expect(deps.reload).toHaveBeenCalledOnce()
    expect(event.defaultPrevented).toBe(true)
  })

  it('does not reload again straight after a reload: the error goes on to the page', () => {
    const { deps, later } = fakeBrowser()
    handleStaleChunk(preloadError(), deps)
    later(RELOAD_GAP_MS - 1)

    const again = preloadError()
    handleStaleChunk(again, deps)

    expect(deps.reload).toHaveBeenCalledOnce()
    expect(again.defaultPrevented).toBe(false)
  })

  it('reloads again for a later deploy, once the gap has passed', () => {
    const { deps, later } = fakeBrowser()
    handleStaleChunk(preloadError(), deps)
    later(RELOAD_GAP_MS)

    handleStaleChunk(preloadError(), deps)

    expect(deps.reload).toHaveBeenCalledTimes(2)
  })

  it('does not reload offline, where it would show the browser offline page', () => {
    const { deps } = fakeBrowser({ online: false })
    const event = preloadError()

    handleStaleChunk(event, deps)

    expect(deps.reload).not.toHaveBeenCalled()
    expect(event.defaultPrevented).toBe(false)
  })

  it('does not reload when the browser refuses storage: it could not stop a loop', () => {
    const { deps } = fakeBrowser({ storage: false })

    handleStaleChunk(preloadError(), deps)

    expect(deps.reload).not.toHaveBeenCalled()
  })

  it('does not reload when storage throws', () => {
    const { deps } = fakeBrowser()
    deps.storage = () => {
      throw new DOMException('Blocked', 'SecurityError')
    }

    handleStaleChunk(preloadError(), deps)

    expect(deps.reload).not.toHaveBeenCalled()
  })

  it('remembers the error, so the error page can say a file did not load', () => {
    const { deps } = fakeBrowser({ online: false })
    const failure = new TypeError('Failed to fetch dynamically imported module')

    handleStaleChunk(preloadError(failure), deps)

    expect(isStaleChunkError(failure)).toBe(true)
    expect(isStaleChunkError(new Error('a bug'))).toBe(false)
    expect(isStaleChunkError('not an object')).toBe(false)
  })
})

describe('listenForStaleChunks', () => {
  it('handles the event on window until stopped', () => {
    const { deps, later } = fakeBrowser()
    const stop = listenForStaleChunks(window, deps)

    window.dispatchEvent(preloadError())
    expect(deps.reload).toHaveBeenCalledOnce()

    stop()
    later(RELOAD_GAP_MS)
    window.dispatchEvent(preloadError())
    expect(deps.reload).toHaveBeenCalledOnce()
  })

  it('keeps the reload time in sessionStorage by default, so it survives the reload', () => {
    const reload = vi.fn<() => void>()
    const stop = listenForStaleChunks(window, {
      reload,
      storage: () => window.sessionStorage,
      now: () => 5_000_000,
      online: () => true,
    })

    window.dispatchEvent(preloadError())
    window.dispatchEvent(preloadError())
    stop()

    expect(reload).toHaveBeenCalledOnce()
    expect(sessionStorage.length).toBe(1)
  })
})
