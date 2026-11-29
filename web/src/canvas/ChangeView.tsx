/**
 * "Why did it change?" on the canvas (U7.7b, 7.2).
 *
 * `WhyChange`: under a line chart, two periods (the last two by default) and a button that asks
 * the follow-up. The server splits the change by 2–3 dimensions (insights/change.py).
 * `ChangeView`: the reply's breakdown: the dimension that explains it best as bars that go left
 * (down) or right (up) from a centre line, each with its number and its share in words, so the
 * colour is never the only sign; the other dimensions in a list below.
 *
 * Plain HTML bars, not Recharts: a handful of rows, and nothing extra to download.
 */
import { TrendingDown, TrendingUp } from 'lucide-react'
import { useId, useState } from 'react'

import type { ChangeBreakdown, ChangeRequest } from '@/api/stream'
import { Button } from '@/components/ui/button'
import { formatValue } from '@/lib/columns'
import { cn } from '@/lib/utils'

import { periods, type ServerChart } from './pickChart'

type Rows = readonly (readonly unknown[])[]

const number = (value: number) => formatValue(value, 'number')
const signed = (value: number) => (value > 0 ? `+${number(value)}` : number(value))
const percent = (share: number) => `${Math.round(share * 100)}%`

/** The question the user sees on the new cell: written from the chart's own names and labels. */
function changeQuestion(measure: string, from: string, to: string): string {
  return `Why did ${measure} change from ${from} to ${to}?`
}

export function WhyChange({
  chart,
  columns,
  rows,
  busy,
  onExplain,
}: {
  chart: ServerChart | null | undefined
  columns: readonly string[]
  rows: Rows
  /** Another question is running: this one waits (one at a time). */
  busy: boolean
  onExplain: (change: ChangeRequest, question: string) => void
}) {
  const id = useId()
  const points = periods(chart, columns, rows)
  // The last two points by default: "why did the latest month move?".
  const [before, setBefore] = useState(Math.max(points.length - 2, 0))
  const [after, setAfter] = useState(Math.max(points.length - 1, 0))
  if (points.length < 2 || chart?.x === null || chart?.x === undefined) return null
  const measure = columns[chart.series[0] ?? -1] ?? ''
  const from = points[before]
  const to = points[after]
  const valid = from !== undefined && to !== undefined && before !== after

  const select = (label: string, value: number, onChange: (index: number) => void) => (
    <label className="flex flex-col gap-1 text-sm">
      <span className="label-mono">{label}</span>
      <select
        className="h-9 rounded-md border bg-surface px-2 text-sm"
        value={value}
        onChange={(event) => onChange(Number(event.target.value))}
      >
        {points.map((point, index) => (
          <option key={String(point.value)} value={index}>
            {point.label}
          </option>
        ))}
      </select>
    </label>
  )

  return (
    <fieldset
      className="flex flex-wrap items-end gap-3 rounded-lg border p-3"
      aria-describedby={id}
    >
      <legend className="px-1 text-sm font-medium">Why did {measure} change?</legend>
      <p id={id} className="w-full text-sm text-fg-muted">
        Splits the change between two points by a few dimensions (country, product…), and names what
        moved it most.
      </p>
      {select('From', before, setBefore)}
      {select('To', after, setAfter)}
      <Button
        type="button"
        variant="outline"
        disabled={busy || !valid}
        onClick={() => {
          if (!valid || chart.x === null || chart.x === undefined) return
          onExplain(
            {
              measure,
              period_column: columns[chart.x] ?? '',
              before: from.value,
              after: to.value,
            },
            changeQuestion(measure, from.label, to.label),
          )
        }}
      >
        Why did it change?
      </Button>
      {!valid && <p className="w-full text-sm text-warn">Pick two different points.</p>}
    </fieldset>
  )
}

export function ChangeView({ change }: { change: ChangeBreakdown }) {
  const [best, ...others] = change.dimensions
  if (best === undefined) return null
  // Bars are scaled to the biggest move shown, so the leader is always the full half-width.
  const biggest = Math.max(...best.contributors.map((c) => Math.abs(c.change)), 1)
  return (
    <section aria-label="What changed it" className="space-y-3 rounded-lg border p-3">
      <h3 className="text-sm font-medium">
        By {best.dimension}: {number(change.total_before)} → {number(change.total_after)}
      </h3>
      <ul className="space-y-1.5">
        {best.contributors.map((contributor) => {
          const up = contributor.change > 0
          const width = `${(Math.abs(contributor.change) / biggest) * 50}%`
          return (
            <li
              key={contributor.value}
              className="grid grid-cols-[minmax(0,8rem)_minmax(0,1fr)_auto] items-center gap-2 text-sm"
            >
              <span className="truncate" title={contributor.value}>
                {contributor.value}
              </span>
              {/* The centre line is "no change": down to the left, up to the right. */}
              <span aria-hidden="true" className="relative h-4 border-x border-x-transparent">
                <span className="absolute inset-y-0 left-1/2 w-px bg-border" />
                <span
                  className={cn(
                    'absolute inset-y-0.5 rounded-sm',
                    up ? 'left-1/2 bg-info' : 'right-1/2 bg-danger',
                  )}
                  style={{ width }}
                />
              </span>
              <span className="flex items-center gap-1 font-mono tabular-nums">
                {up ? (
                  <TrendingUp aria-hidden="true" className="size-3.5 text-info" />
                ) : (
                  <TrendingDown aria-hidden="true" className="size-3.5 text-danger" />
                )}
                {signed(contributor.change)}
                {contributor.share !== null && contributor.share > 0 && (
                  <span className="text-fg-muted"> · {percent(contributor.share)} of it</span>
                )}
              </span>
            </li>
          )
        })}
      </ul>
      {others.length > 0 && (
        <details className="text-sm">
          <summary className="cursor-pointer text-fg-muted">
            Also split by {others.map((d) => d.dimension).join(', ')}
          </summary>
          <ul className="mt-2 space-y-1">
            {others.map((dimension) => (
              <li key={dimension.dimension}>
                <span className="font-medium">{dimension.dimension}:</span>{' '}
                {dimension.contributors
                  .slice(0, 3)
                  .map((c) => `${c.value} ${signed(c.change)}`)
                  .join(', ')}
              </li>
            ))}
          </ul>
        </details>
      )}
    </section>
  )
}
