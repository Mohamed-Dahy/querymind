import { ExternalLink, Repeat2, Route } from 'lucide-react'

import type { AskResponse } from '@/api/client'

import { dollars } from './usage'

/**
 * Where this answer came from (U7.9a), under the usage line, one muted line each and only when it
 * applies: the answer cache reused an earlier answer's SQL (9.2), which model the demo key routed
 * the SQL to (9.3), and a link to the question's trace in Langfuse (9.1, only its project's members
 * can open it). Plain text, not buttons: nothing here needs a click except the trace link.
 */
export function Provenance({ reply }: { reply: AskResponse }) {
  const { cache, usage, trace_url: traceUrl } = reply
  const route = usage?.route
  if (!cache && !route && !traceUrl) return null
  return (
    <div className="space-y-1.5 font-mono text-xs text-fg-muted">
      {cache && (
        <p className="flex items-start gap-1.5">
          <Repeat2 aria-hidden="true" className="mt-px size-3.5 shrink-0" />
          <span>
            {cache.similarity >= 1
              ? 'Reused the SQL of an earlier answer to this question'
              : `Reused the SQL of an earlier answer to a ${Math.floor(cache.similarity * 100)}% similar question`}
            {cache.saved_usd != null && ` · saved about ${dollars(cache.saved_usd)}`}
          </span>
        </p>
      )}
      {route && usage && (
        <p className="flex items-start gap-1.5">
          <Route aria-hidden="true" className="mt-px size-3.5 shrink-0" />
          <span>
            {route === 'easy'
              ? `Easy question: ${usage.small_model ?? 'the small model'} wrote the SQL`
              : `Hard question: ${usage.model} wrote the SQL`}
          </span>
        </p>
      )}
      {traceUrl && (
        <p>
          <a
            href={traceUrl}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex min-h-8 items-center gap-1.5 text-info underline underline-offset-4 pointer-coarse:min-h-11"
          >
            <ExternalLink aria-hidden="true" className="size-3.5 shrink-0" />
            Open the trace in Langfuse <span className="sr-only">(opens in a new tab)</span>
          </a>
        </p>
      )}
    </div>
  )
}
