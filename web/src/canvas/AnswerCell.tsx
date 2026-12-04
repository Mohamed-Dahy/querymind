import { useMutation } from '@tanstack/react-query'
import { toast } from 'sonner'
import { Database, Download, Info, ListChecks, RotateCw, TriangleAlert } from 'lucide-react'
import { lazy, Suspense, useMemo, useRef, useState, type ReactNode } from 'react'

import { ApiError, type AskResponse } from '@/api/client'
import { rerunTurn, type RerunResult } from '@/api/conversations'
import { errorTitle } from '@/api/errors'
import { OverlayLoading } from '@/components/OverlayLoading'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { csvFileName, downloadCsv, toCsv } from '@/lib/csv'
import { Reveal } from '@/motion'

import type { ChangeRequest } from '@/api/stream'

import { CertaintyMeter } from './CertaintyMeter'
import { ChangeView, WhyChange } from './ChangeView'
import { chartFromSpec } from './pickChart'
import { HiddenColumnsNote } from './HiddenValue'
import { ResultTable } from './ResultTable'
import { SqlView } from './SqlView'
import { RowsChip } from './RowsChip'
import { Provenance } from './Provenance'
import { UsageLine } from './UsageLine'
import type { SavedInfo } from './state'

// Recharts is big: it downloads only when a chart is first shown, not with the page.
const ResultChart = lazy(() =>
  import('./ResultChart').then(({ ResultChart }) => ({ default: ResultChart })),
)

// A tab panel fades in as it opens (CSS, tw-animate-css; instant under reduced motion). Radix mounts
// a panel only when its tab is chosen, so this runs on every switch.
const PANEL_IN = 'animate-in fade-in-0 duration-200'

// Most answers never open it, so it downloads on the first click.
const ShowYourWork = lazy(() =>
  import('./ShowYourWork').then(({ ShowYourWork }) => ({ default: ShowYourWork })),
)

/**
 * Which database the answer came from, worked out from the tables its SQL read (not by the LLM).
 * One database can hold several businesses, e.g. Northwind's `employees` and Chinook's `employee`.
 */
function SourceLine({ sources }: { sources: AskResponse['sources'] }) {
  if (sources.length === 0) return null
  return (
    <p className="flex items-start gap-1.5 text-sm text-fg-muted">
      <Database aria-hidden="true" className="mt-0.5 size-4 shrink-0" />
      <span>
        From{' '}
        {sources.map((source, index) => (
          <span key={source.database}>
            {index > 0 && ' and '}
            <span className="font-medium text-fg">{source.database}</span>
          </span>
        ))}
        : {sources.map((source) => source.description).join(' ')}
      </span>
    </p>
  )
}

/**
 * An answer, laid out like a lab notebook's page (U9.4, ADR 027): the answer across the top; under
 * it, a margin of readings on the left (how sure, where from, what it cost, and what to do next) and
 * the evidence on the right (warnings, then the chart, rows and SQL). Below 48rem of width the margin
 * stacks above the evidence. Either way the page order is answer → readings → evidence, which is
 * also the reading and Tab order.
 */
export function AnswerCell({
  reply,
  saved,
  onRerun,
  actions,
  busy = false,
  onExplainChange,
}: {
  reply: AskResponse
  /** Set when this answer came from the saved history. */
  saved?: SavedInfo | undefined
  onRerun?: (result: RerunResult) => void
  /** What to do next with this answer (Follow up, Save question): at the foot of the readings. */
  actions?: ReactNode
  /** Another question is running in this conversation. */
  busy?: boolean
  /** "Why did it change?" (7.2): asks the follow-up. Without it, a line chart has no such button. */
  onExplainChange?: ((change: ChangeRequest, question: string) => void) | undefined
}) {
  // The server chose the chart (7.1); here it only becomes points to draw.
  const chart = useMemo(
    () => chartFromSpec(reply.chart, reply.columns, reply.rows),
    [reply.chart, reply.columns, reply.rows],
  )
  // Rows aren't saved, so a reopened answer has to fetch them again to show them.
  const rowsNotStored = saved !== undefined && saved.freshAt === undefined && reply.row_count > 0
  const [workOpen, setWorkOpen] = useState(false)
  // Stays mounted after the first open, so closing it can animate and give the focus back.
  const [workLoaded, setWorkLoaded] = useState(false)
  const workButton = useRef<HTMLButtonElement>(null)

  return (
    <div className="space-y-5">
      {/* Signal Lab (U8.3): the answer, the readings, then the evidence arrive in that order
          (about a tenth of a second apart), so the eye reads them in that order too. */}
      <Reveal as="p" className="text-lg leading-relaxed">
        {reply.answer}
      </Reveal>

      <div className="grid gap-5 border-t pt-5 @3xl:grid-cols-[15rem_minmax(0,1fr)] @3xl:gap-x-6">
        {/* The readings margin. A hairline on its right from 48rem, like a notebook's margin
            rule; a plain block above the evidence below that. */}
        <Reveal delay={0.08} className="space-y-4 @3xl:border-r @3xl:pr-6">
          <p aria-hidden="true" className="label-mono">
            READINGS
          </p>
          <CertaintyMeter level={reply.confidence} reasons={reply.confidence_reasons} />
          <RowsChip tags={reply.row_scope} />
          {/* 9.2: a cache hit's sentence is the template's too, and Provenance says why. */}
          {!reply.answer_from_llm && !reply.cache && <TemplateBadge />}
          <SourceLine sources={reply.sources} />
          <UsageLine usage={reply.usage} />
          <Provenance reply={reply} />
          <div className="flex flex-wrap gap-2 border-t pt-4">
            <Button
              ref={workButton}
              type="button"
              variant="outline"
              aria-haspopup="dialog"
              onClick={() => {
                setWorkLoaded(true)
                setWorkOpen(true)
              }}
            >
              <ListChecks aria-hidden="true" />
              Show your work
            </Button>
            {actions}
          </div>
        </Reveal>

        <div className="min-w-0 space-y-3">
          {workLoaded && (
            <Suspense fallback={<OverlayLoading />}>
              <ShowYourWork
                reply={reply}
                open={workOpen}
                onOpenChange={setWorkOpen}
                opener={workButton}
              />
            </Suspense>
          )}

          {reply.warnings.length > 0 && (
            <ul aria-label="Warnings" className="space-y-1.5">
              {reply.warnings.map((warning, index) => (
                <li
                  key={`${warning.code}-${index}`}
                  className="flex items-start gap-2 rounded-lg border border-warn/40 bg-warn/10 px-3 py-2 text-sm"
                >
                  <TriangleAlert aria-hidden="true" className="mt-0.5 size-4 shrink-0 text-warn" />
                  {warning.message}
                </li>
              ))}
            </ul>
          )}

          {saved?.freshAt !== undefined && <FreshRowsNote saved={saved} freshAt={saved.freshAt} />}

          {/* 7.2: this answer is a breakdown; its sentence is the answer above. */}
          {reply.change && <ChangeView change={reply.change} />}

          {/* The chart first when one fits; otherwise the table opens (one row, no numbers…). The key:
          after a re-run the Chart tab may appear, and it should open on it. */}
          <Reveal delay={0.16}>
            <Tabs
              key={saved?.freshAt ?? 'first'}
              defaultValue={chart.kind === 'none' ? 'table' : 'chart'}
            >
              <TabsList aria-label="Evidence">
                {chart.kind !== 'none' && <TabsTrigger value="chart">Chart</TabsTrigger>}
                <TabsTrigger value="table">Table</TabsTrigger>
                <TabsTrigger value="sql">SQL</TabsTrigger>
              </TabsList>
              {chart.kind !== 'none' && (
                <TabsContent value="chart" className={`pt-2 ${PANEL_IN}`}>
                  <Suspense
                    fallback={<Skeleton className="h-64 w-full motion-reduce:animate-none" />}
                  >
                    <ResultChart spec={chart} />
                  </Suspense>
                  {/* 7.2: a line over time can be asked why it moved. */}
                  {chart.kind === 'line' && onExplainChange && (
                    <div className="pt-3">
                      <WhyChange
                        chart={reply.chart}
                        columns={reply.columns}
                        rows={reply.rows}
                        busy={busy}
                        onExplain={onExplainChange}
                      />
                    </div>
                  )}
                </TabsContent>
              )}
              <TabsContent value="table" className={`space-y-3 pt-2 ${PANEL_IN}`}>
                {rowsNotStored ? (
                  <RerunPanel reply={reply} n={saved?.n ?? 0} onRerun={onRerun} />
                ) : (
                  <RowsNote rowCount={reply.row_count} truncated={reply.truncated} />
                )}
                <HiddenColumnsNote columns={reply.columns} masked={reply.masked_columns} />
                {reply.rows.length > 0 && (
                  <ResultTable
                    columns={reply.columns}
                    rows={reply.rows}
                    question={reply.question}
                    masked={reply.masked_columns}
                  />
                )}
                {!rowsNotStored && (
                  <Button
                    type="button"
                    variant="outline"
                    disabled={reply.rows.length === 0}
                    onClick={() => {
                      const name = csvFileName(reply.question)
                      downloadCsv(name, toCsv(reply.columns, reply.rows))
                      // A download gives no sign in the page itself; this one is polite and goes by itself.
                      toast(`Downloaded ${name}`, {
                        description: `${reply.rows.length.toLocaleString('en')} ${reply.rows.length === 1 ? 'row' : 'rows'}`,
                      })
                    }}
                  >
                    <Download aria-hidden="true" />
                    Download CSV
                  </Button>
                )}
              </TabsContent>
              {/* Radix mounts a tab's content only when it opens, so Shiki loads on the first SQL click. */}
              <TabsContent value="sql" className={`pt-2 ${PANEL_IN}`}>
                <SqlView sql={reply.sql} explanation={reply.explanation} />
              </TabsContent>
            </Tabs>
          </Reveal>
        </div>
      </div>
    </div>
  )
}

/** The LLM's wording was replaced by a sentence built from the rows (agent/answer.py). */
function TemplateBadge() {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <button
          type="button"
          className="inline-flex min-h-8 items-center gap-1.5 rounded-full border border-input px-2.5 text-xs text-fg-muted pointer-coarse:min-h-11"
        >
          <Info aria-hidden="true" className="size-4" />
          Answer from a template
        </button>
      </TooltipTrigger>
      <TooltipContent className="max-w-xs">
        The AI&apos;s wording didn&apos;t pass our checks, so this sentence was built directly from
        the rows. The numbers are exact; the wording is plain.
      </TooltipContent>
    </Tooltip>
  )
}

/** The rows now on screen are newer than the words above them, and may not match. */
function FreshRowsNote({ saved, freshAt }: { saved: SavedInfo; freshAt: string }) {
  const when = (iso: string) =>
    new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(
      new Date(iso),
    )
  return (
    <p className="flex items-start gap-2 text-sm">
      <Info aria-hidden="true" className="mt-0.5 size-4 shrink-0 text-info" />
      Fresh rows from {when(freshAt)}. The answer above is from {when(saved.createdAt)}, so they may
      not match.
    </p>
  )
}

/** A saved answer's table before its re-run: why it is empty, and the way to fill it. */
function RerunPanel({
  reply,
  n,
  onRerun,
}: {
  reply: AskResponse
  n: number
  onRerun: ((result: RerunResult) => void) | undefined
}) {
  const rerun = useMutation({
    mutationFn: () => rerunTurn(reply.conversation_id, n),
    onSuccess: (result) => onRerun?.(result),
  })
  const { error } = rerun
  return (
    <div className="space-y-2 text-sm">
      <p>
        The {reply.row_count.toLocaleString()} {reply.row_count === 1 ? 'row' : 'rows'} of this
        answer aren&apos;t stored. Run its SQL again to see today&apos;s, with no AI involved.
      </p>
      {/* aria-disabled, not disabled: a disabled button would drop keyboard focus. */}
      <Button
        type="button"
        variant="outline"
        aria-disabled={rerun.isPending}
        className="aria-disabled:cursor-not-allowed aria-disabled:opacity-50"
        onClick={() => {
          if (!rerun.isPending) rerun.mutate()
        }}
      >
        <RotateCw aria-hidden="true" />
        {rerun.isPending ? 'Running…' : 'Re-run for rows'}
      </Button>
      {error && (
        <p role="alert" className="flex items-start gap-1.5 text-danger">
          <TriangleAlert aria-hidden="true" className="mt-0.5 size-4 shrink-0" />
          {error instanceof ApiError
            ? errorTitle(error.code, error.limit)
            : errorTitle('unexpected')}
        </p>
      )}
    </div>
  )
}

function RowsNote({ rowCount, truncated }: { rowCount: number; truncated: boolean }) {
  const rows = `${rowCount.toLocaleString()} row${rowCount === 1 ? '' : 's'}`
  if (!truncated) return <p className="text-sm text-fg-muted">{rows}</p>
  return (
    <p className="flex items-start gap-2 text-sm">
      <Info aria-hidden="true" className="mt-0.5 size-4 shrink-0 text-info" />
      Showing the first {rows}: more rows matched than the row limit allows.
    </p>
  )
}
