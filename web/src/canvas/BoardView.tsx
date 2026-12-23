/**
 * A dashboard from one sentence on the canvas (U7.7c, 7.3).
 *
 * The API planned a title and a few questions; the canvas asks them one after another
 * (CanvasProvider.buildBoard). This shows the board while that happens: the title, where it is
 * ("Asking 2 of 5…", in a live region), and one card per question that fills in as its answer
 * arrives: its chart when one fits, else the answer in words. A failure stops the board, and the
 * cards not asked say so. After a reload the conversation shows as ordinary cells (ADR 029).
 * While it is planned or asked, a Stop button ends it: no more of its questions go out (QM-25).
 */
import { Square } from 'lucide-react'
import { lazy, Suspense } from 'react'

import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'

import { chartFromSpec } from './pickChart'
import type { Board, Cell } from './state'

const ResultChart = lazy(() =>
  import('./ResultChart').then(({ ResultChart }) => ({ default: ResultChart })),
)

function progress(board: Board): string {
  const asked = board.cellIds.length
  switch (board.status) {
    case 'planning':
      return 'Planning the board…'
    case 'asking':
      return `Asking ${asked} of ${board.questions.length}…`
    case 'done':
      return `All ${board.questions.length} answered.`
    case 'stopped':
      if (board.questions.length === 0) return 'Stopped while planning. No question was asked.'
      return `Stopped after ${asked} of ${board.questions.length}${board.error ? `: ${board.error.message}` : '.'}`
    case 'failed':
      return `The board couldn't be planned: ${board.error?.message ?? ''}`
  }
}

type BoardViewProps = {
  board: Board
  cells: readonly Cell[]
  /** Stops the board while it is planned or asked (CanvasProvider.stopBoard). */
  onStop?: () => void
}

export function BoardView({ board, cells, onStop }: BoardViewProps) {
  const running = board.status === 'planning' || board.status === 'asking'
  return (
    <section aria-labelledby="board-title" className="space-y-4">
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 space-y-1">
          <h2 id="board-title" className="font-heading text-2xl font-semibold tracking-tight">
            {board.title ?? 'Your board'}
          </h2>
          <p className="text-sm text-fg-muted">From: {board.request}</p>
          <p
            role="status"
            className={
              board.status === 'failed' || board.status === 'stopped'
                ? 'text-sm text-warn'
                : 'text-sm text-fg-muted'
            }
          >
            {progress(board)}
          </p>
        </div>
        {running && onStop !== undefined && (
          // Named with the board's title ("Stop, Sales overview"), like a cell's Stop.
          <Button type="button" variant="outline" aria-describedby="board-title" onClick={onStop}>
            <Square aria-hidden="true" />
            Stop
          </Button>
        )}
      </header>
      {board.questions.length > 0 && (
        <ol aria-label="Board" className="grid gap-4 md:grid-cols-2">
          {board.questions.map((question, index) => {
            const cellId = board.cellIds[index]
            const cell = cellId === undefined ? undefined : cells.find(({ id }) => id === cellId)
            return (
              <li key={question} className="min-w-0 space-y-3 rounded-cell border bg-surface p-4">
                <h3 className="font-mono text-sm font-medium wrap-break-word">{question}</h3>
                <CardBody cell={cell} board={board} />
              </li>
            )
          })}
        </ol>
      )}
    </section>
  )
}

function CardBody({ cell, board }: { cell: Cell | undefined; board: Board }) {
  if (cell === undefined) {
    const ended = board.status === 'stopped' || board.status === 'failed'
    return <p className="text-sm text-fg-muted">{ended ? 'Not asked.' : 'Waiting…'}</p>
  }
  if (cell.status === 'running') {
    return (
      <div aria-label="Asking…" className="space-y-2">
        <Skeleton className="h-4 w-3/4 motion-reduce:animate-none" />
        <Skeleton className="h-32 w-full motion-reduce:animate-none" />
      </div>
    )
  }
  if (cell.status === 'failed' || cell.reply === undefined) {
    return <p className="text-sm text-danger">{cell.error?.message ?? 'This one failed.'}</p>
  }
  const { reply } = cell
  if (reply.kind === 'clarification') return <p className="text-sm">{reply.clarifying_question}</p>
  if (reply.kind === 'refusal') return <p className="text-sm">{reply.message}</p>
  const chart = chartFromSpec(reply.chart, reply.columns, reply.rows)
  return (
    <>
      <p className="text-sm leading-relaxed">{reply.answer}</p>
      {chart.kind !== 'none' && (
        <Suspense fallback={<Skeleton className="h-48 w-full motion-reduce:animate-none" />}>
          <ResultChart spec={chart} />
        </Suspense>
      )}
    </>
  )
}
