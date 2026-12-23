import { RotateCw } from 'lucide-react'
import { useEffect, useRef } from 'react'
import { Link, useRouteError } from 'react-router'

import { Button } from '@/components/ui/button'
import { isStaleChunkError, reloadPage } from '@/lib/staleChunks'

/**
 * What a page shows when it breaks (router.tsx `errorElement`, audit QM-24), instead of React
 * Router's bare "Unexpected Application Error". Inside the shell it replaces only the page: the
 * rail, the top bar and the canvas's conversations stay. Imported statically, never lazily: it is
 * the page shown when a lazy file fails to load.
 *
 * The button reloads the page; it can't just draw the page again, because React remembers a lazy
 * part that failed to load and would fail the same way.
 */
export function RouteError() {
  const error = useRouteError()
  const stale = isStaleChunkError(error)
  const heading = useRef<HTMLHeadingElement>(null)

  // The page changed under the user without a navigation: put focus (and a screen reader) here,
  // not on a button that is gone.
  useEffect(() => {
    heading.current?.focus()
  }, [])

  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <h1 ref={heading} tabIndex={-1} className="text-2xl outline-none">
        {stale ? 'This page needs a reload' : 'Something went wrong on this page'}
      </h1>
      <p className="mt-2 text-fg-muted">
        {stale
          ? 'Part of the page couldn’t load. QueryMind may have been updated since you opened it, or the connection dropped. Your saved conversations are safe.'
          : 'Reloading usually fixes it. Your saved conversations are safe.'}
      </p>
      {/* The error's own text helps while developing; users never see it (it can name internals). */}
      {import.meta.env.DEV && error instanceof Error && (
        <pre className="mt-4 overflow-x-auto rounded-md bg-muted p-3 text-sm">{error.message}</pre>
      )}
      <div className="mt-6 flex flex-wrap items-center gap-4">
        <Button type="button" onClick={reloadPage}>
          <RotateCw aria-hidden="true" />
          Reload
        </Button>
        {/* Going to another page clears this error: the router resets it on navigation. */}
        <Link to="/" className="text-info underline underline-offset-4">
          Back to the canvas
        </Link>
      </div>
    </div>
  )
}
