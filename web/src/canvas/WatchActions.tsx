import { BellRing, CalendarClock } from 'lucide-react'
import { lazy, Suspense, useRef, useState } from 'react'

import type { AskResponse } from '@/api/client'
import type { WatchKind } from '@/api/watches'
import { OverlayLoading } from '@/components/OverlayLoading'
import { Button } from '@/components/ui/button'

// Most answers are never watched: the dialog downloads on the first click.
const WatchDialog = lazy(() =>
  import('./WatchDialog').then(({ WatchDialog }) => ({ default: WatchDialog })),
)

/**
 * "Watch for unusual values" (a line over time only: the only shape whose newest point can be
 * judged) and "Schedule a report" (any answer), at the foot of an answer's readings (U7.8).
 * Nothing when the answer has no saved turn (history is off): a watch is made from a saved one.
 */
export function WatchActions({
  reply,
  turn,
  cellId,
}: {
  reply: AskResponse
  /** The answer's saved turn number, or undefined when it wasn't saved. */
  turn: number | undefined
  /** For aria-describedby: which question these buttons are for. */
  cellId: string
}) {
  const [kind, setKind] = useState<WatchKind>('report')
  // Stays mounted after the first open, so closing can animate and give the focus back.
  const [open, setOpen] = useState(false)
  const [loaded, setLoaded] = useState(false)
  const opener = useRef<HTMLButtonElement | null>(null)
  const alertButton = useRef<HTMLButtonElement>(null)
  const reportButton = useRef<HTMLButtonElement>(null)

  if (turn === undefined) return null
  const canWatch = reply.chart?.kind === 'line'

  function openFor(next: WatchKind) {
    opener.current = next === 'alert' ? alertButton.current : reportButton.current
    setLoaded(true)
    setKind(next)
    setOpen(true)
  }

  return (
    <>
      {canWatch && (
        <Button
          ref={alertButton}
          type="button"
          variant="outline"
          aria-haspopup="dialog"
          aria-describedby={`${cellId}-question`}
          onClick={() => openFor('alert')}
        >
          <BellRing aria-hidden="true" />
          Watch for unusual values
        </Button>
      )}
      <Button
        ref={reportButton}
        type="button"
        variant="outline"
        aria-haspopup="dialog"
        aria-describedby={`${cellId}-question`}
        onClick={() => openFor('report')}
      >
        <CalendarClock aria-hidden="true" />
        Schedule a report
      </Button>
      {loaded && (
        <Suspense fallback={<OverlayLoading />}>
          {/* Keyed by kind: switching to the other button starts from its own defaults. */}
          <WatchDialog
            key={kind}
            open={open}
            onOpenChange={setOpen}
            kind={kind}
            conversationId={reply.conversation_id}
            turn={turn}
            question={reply.question}
            opener={opener}
          />
        </Suspense>
      )}
    </>
  )
}
