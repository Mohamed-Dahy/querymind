import { useQueryClient } from '@tanstack/react-query'
import { Loader2, ThumbsDown, ThumbsUp } from 'lucide-react'
import { useId, useRef, useState } from 'react'
import { useSearchParams } from 'react-router'
import { toast } from 'sonner'

import { asApiError, type ApiError } from '@/api/client'
import {
  EXAMPLES_KEY,
  REVIEW_FILTERS,
  removeExample,
  useApproveFeedback,
  useDismissFeedback,
  useLearnedExamples,
  useReviewQueue,
  type Feedback,
  type LearnedExample,
  type ReviewFilter,
} from '@/api/feedback'
import { useSession } from '@/api/session'
import { useConnections } from '@/api/settings'
import { SqlCode } from '@/canvas/SqlView'
import { FIELD } from '@/components/field'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { LoadError } from '@/explorer/LoadError'
import { DEMO_NAME } from '@/layout/useDatabase'

import { ConfirmButton } from './ConfirmButton'
import { FormError } from './FormError'

const FILTER_LABELS: Record<ReviewFilter, string> = {
  good: 'Good answers to review',
  wrong: 'Wrong answers to review',
  approved: 'Approved',
  dismissed: 'Dismissed',
}

const EMPTY: Record<ReviewFilter, string> = {
  good: 'No good answer is waiting for review.',
  wrong: 'No wrong answer is waiting for review.',
  approved: 'No answer has been approved yet.',
  dismissed: 'No rating has been dismissed.',
}

const WHEN = new Intl.DateTimeFormat('en', {
  month: 'short',
  day: 'numeric',
  hour: 'numeric',
  minute: '2-digit',
})

function isFilter(value: string | null): value is ReviewFilter {
  return REVIEW_FILTERS.some((filter) => filter === value)
}

/**
 * Settings → Feedback (U7.9b, PLAN 9.5): the 👍/👎 people left on answers in this workspace, and
 * the learned examples made from them. "Use as example" turns a good answer's question and SQL
 * into an example the agent sees next time a close question is asked on the same database; a
 * wrong one is only dismissed (its SQL already left the answer cache when it was rated). The list
 * shown lives in the URL (?show=). Admins only, like the API.
 */
export default function FeedbackSettings() {
  const admin = useSession()?.user.role === 'admin'
  const headingId = useId()

  return (
    <section aria-labelledby={headingId}>
      <h2 id={headingId} className="text-xl font-semibold tracking-tight">
        Feedback
      </h2>
      {!admin ? (
        <p className="mt-3 rounded-cell border bg-surface px-4 py-2.5 text-sm shadow-[inset_2px_0_0_var(--info)]">
          Only an admin of this workspace can review its feedback.
        </p>
      ) : (
        <>
          <p className="mt-1 text-sm text-fg-muted">
            What people said about their answers. A good answer you approve becomes a learned
            example: the agent sees its question and SQL when someone in this workspace asks a close
            question about the same database.
          </p>
          <Queue />
          <Examples />
        </>
      )}
    </section>
  )
}

function Queue() {
  const [params, setParams] = useSearchParams()
  const shown = params.get('show')
  const filter: ReviewFilter = isFilter(shown) ? shown : 'good'
  const queue = useReviewQueue(filter)
  const ids = { filter: useId(), heading: useId() }
  // Where the focus goes when the item it was on leaves the list (approved or dismissed).
  const heading = useRef<HTMLHeadingElement>(null)
  const items = queue.data ?? []

  return (
    <div className="mt-6">
      <h3
        ref={heading}
        id={ids.heading}
        tabIndex={-1}
        className="text-base font-semibold outline-none"
      >
        Ratings
      </h3>
      <div className="mt-2 max-w-xs">
        <label htmlFor={ids.filter} className="text-sm font-medium">
          Show
        </label>
        <select
          id={ids.filter}
          value={filter}
          onChange={(event) =>
            // Replace, not push: Back leaves the page instead of stepping through the lists.
            setParams({ show: event.target.value }, { replace: true })
          }
          className={FIELD}
        >
          {REVIEW_FILTERS.map((one) => (
            <option key={one} value={one}>
              {FILTER_LABELS[one]}
            </option>
          ))}
        </select>
      </div>
      <div className="mt-4" aria-busy={queue.isFetching}>
        {queue.isPending ? (
          <Skeleton aria-hidden="true" className="h-40 w-full motion-reduce:animate-none" />
        ) : queue.isError ? (
          <LoadError
            error={queue.error}
            onRetry={() => void queue.refetch()}
            message="The feedback can't be read right now."
          />
        ) : items.length === 0 ? (
          <p className="rounded-cell border bg-surface p-4 text-sm">{EMPTY[filter]}</p>
        ) : (
          <ul aria-labelledby={ids.heading} className="space-y-3">
            {items.map((item) => (
              <li key={item.id}>
                <Item item={item} onGone={() => heading.current?.focus()} />
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  )
}

function Item({ item, onGone }: { item: Feedback; onGone: () => void }) {
  const approve = useApproveFeedback()
  const dismiss = useDismissFeedback()
  const [error, setError] = useState<ApiError | null>(null)
  const errorId = useId()
  const titleId = useId()
  const database = useDatabaseName(item.connection_id)
  const good = item.rating === 1
  const busy = approve.isPending || dismiss.isPending
  const Icon = good ? ThumbsUp : ThumbsDown

  async function run(action: 'approve' | 'dismiss') {
    // Not `disabled` while it runs: that would drop the keyboard focus from the button.
    if (busy) return
    setError(null)
    try {
      if (action === 'approve') {
        await approve.mutateAsync(item.id)
        toast.success('Added as an example. The agent sees it from the next question.')
      } else {
        await dismiss.mutateAsync(item.id)
        toast.success('Dismissed.')
      }
      onGone()
    } catch (caught) {
      setError(asApiError(caught))
    }
  }

  return (
    <article aria-labelledby={titleId} className="rounded-cell border bg-surface p-4">
      <p className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-fg-muted">
        <span className="inline-flex items-center gap-1.5 font-medium text-fg">
          <Icon
            aria-hidden="true"
            className={good ? 'size-3.5 text-signal' : 'size-3.5 text-danger'}
          />
          {good ? 'Good answer' : 'Wrong answer'}
        </span>
        <span>{database}</span>
        <time dateTime={item.created_at}>{WHEN.format(new Date(item.created_at))}</time>
      </p>
      <h4 id={titleId} className="mt-2 font-mono text-sm font-medium wrap-break-word">
        {item.question}
      </h4>
      {item.comment && (
        <p className="mt-2 text-sm">
          <span className="font-medium">Note: </span>
          {item.comment}
        </p>
      )}
      {item.sql && (
        <details className="mt-3">
          <summary className="cursor-pointer text-sm font-medium">
            SQL <span className="sr-only">of “{item.question}”</span>
          </summary>
          <div className="mt-2">
            <SqlCode sql={item.sql} />
          </div>
        </details>
      )}
      {error && (
        <div className="mt-3">
          <FormError id={errorId} error={error} />
        </div>
      )}
      {item.status === 'new' && (
        <div className="mt-3 flex flex-wrap gap-2">
          {good && item.sql && (
            <ItemButton
              label="Use as example"
              busyLabel="Adding…"
              busy={approve.isPending}
              titleId={titleId}
              errorId={error ? errorId : undefined}
              onClick={() => void run('approve')}
            />
          )}
          <ItemButton
            label="Dismiss"
            busyLabel="Dismissing…"
            busy={dismiss.isPending}
            titleId={titleId}
            errorId={error ? errorId : undefined}
            variant="outline"
            onClick={() => void run('dismiss')}
          />
        </div>
      )}
    </article>
  )
}

function ItemButton({
  label,
  busyLabel,
  busy,
  titleId,
  errorId,
  variant = 'default',
  onClick,
}: {
  label: string
  busyLabel: string
  busy: boolean
  titleId: string
  errorId: string | undefined
  variant?: 'default' | 'outline'
  onClick: () => void
}) {
  return (
    <Button
      type="button"
      variant={variant}
      aria-busy={busy}
      // The question it is for, after the button's own words: "Dismiss, How many orders…".
      aria-describedby={[titleId, errorId].filter(Boolean).join(' ')}
      className="pointer-coarse:min-h-11"
      onClick={onClick}
    >
      {busy && <Loader2 aria-hidden="true" className="animate-spin motion-reduce:animate-none" />}
      {busy ? busyLabel : label}
    </Button>
  )
}

function Examples() {
  const examples = useLearnedExamples()
  const queryClient = useQueryClient()
  const headingId = useId()
  const heading = useRef<HTMLHeadingElement>(null)
  const list = examples.data ?? []

  return (
    <div className="mt-8 border-t pt-6">
      <h3
        ref={heading}
        id={headingId}
        tabIndex={-1}
        className="text-base font-semibold outline-none"
      >
        Learned examples
      </h3>
      <p className="mt-1 text-sm text-fg-muted">
        Shown to the agent as solved examples, only to people who may read every table one uses.
      </p>
      <div className="mt-4">
        {examples.isPending ? (
          <Skeleton aria-hidden="true" className="h-24 w-full motion-reduce:animate-none" />
        ) : examples.isError ? (
          <LoadError
            error={examples.error}
            onRetry={() => void examples.refetch()}
            message="The learned examples can't be read right now."
          />
        ) : list.length === 0 ? (
          <p className="rounded-cell border bg-surface p-4 text-sm">
            No learned example yet. Approve a good answer above to add one.
          </p>
        ) : (
          <ul aria-labelledby={headingId} className="space-y-3">
            {list.map((example) => (
              <li key={example.id}>
                <Example
                  example={example}
                  onRemoved={() => {
                    queryClient.setQueryData<LearnedExample[]>(EXAMPLES_KEY, (all) =>
                      all?.filter((one) => one.id !== example.id),
                    )
                    heading.current?.focus()
                    toast.success('Example removed. The agent no longer sees it.')
                  }}
                />
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  )
}

function Example({ example, onRemoved }: { example: LearnedExample; onRemoved: () => void }) {
  const database = useDatabaseName(example.connection_id)
  const titleId = useId()
  return (
    <article aria-labelledby={titleId} className="rounded-cell border bg-surface p-4">
      <p className="text-xs text-fg-muted">
        {database}
        {example.tables.length > 0 && ` · ${example.tables.join(', ')}`}
      </p>
      <h4 id={titleId} className="mt-2 font-mono text-sm font-medium wrap-break-word">
        {example.question}
      </h4>
      <div className="mt-3">
        <SqlCode sql={example.sql} />
      </div>
      <div className="mt-3">
        <ConfirmButton
          label="Remove"
          which={example.question}
          busyLabel="Removing…"
          title="Remove this example?"
          description="The agent stops seeing it from the next question. The answer it came from stays in its conversation."
          onConfirm={() => removeExample(example.id)}
          onDone={onRemoved}
        />
      </div>
    </article>
  )
}

/** "Northwind + Chinook" for the demo, else the saved database's name. */
function useDatabaseName(connectionId: string | null): string {
  const connections = useConnections({ enabled: connectionId !== null })
  if (connectionId === null) return DEMO_NAME
  return connections.data?.find((one) => one.id === connectionId)?.name ?? 'Your database'
}
