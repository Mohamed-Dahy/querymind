/**
 * The chart the server chose, turned into points to draw (U7.7, 7.1).
 *
 * Since 7.1 the API picks the chart from the database's real column types
 * (src/querymind/insights/charts.py) and sends it with each answer as column positions:
 * `{kind: line | bar | stacked_bar | none, x, series, stack, reason}`. This file only draws that
 * choice: it reads the values at those positions, sorts them (time order, or biggest first) and
 * writes the labels in the reader's own language. Before 7.1 it guessed the chart from the values.
 */
import type { components } from '@/api/schema'
import {
  compareValues,
  formatValue,
  inferColumnType,
  parseDate,
  type ColumnType,
} from '@/lib/columns'

export type ServerChart = components['schemas']['ChartSpec']

export type ChartPoint = { label: string; values: (number | null)[] }

export type ChartSpec =
  | { kind: 'none'; reason: string }
  | {
      kind: 'bar' | 'line' | 'stacked_bar'
      /** The column along the axis (the categories, or the time). */
      xName: string
      /** One name per drawn value: the number columns (line, bar) or the parts (stacked bar). */
      seriesNames: string[]
      points: ChartPoint[]
    }

type Rows = readonly (readonly unknown[])[]

/** An answer saved before 7.1, or one whose rows aren't loaded (a reopened answer). */
const NO_CHART = 'No chart for these rows; the table shows them.'

/** The points for the server's chart `spec`, or why there is none. */
export function chartFromSpec(
  spec: ServerChart | null | undefined,
  columns: readonly string[],
  rows: Rows,
): ChartSpec {
  if (!spec || spec.kind === 'none') return { kind: 'none', reason: spec?.reason ?? NO_CHART }
  const x = spec.x ?? -1
  if (x < 0 || rows.length === 0 || spec.series.length === 0)
    return { kind: 'none', reason: NO_CHART }
  const xType = inferColumnType(rows.map((row) => row[x]))
  switch (spec.kind) {
    case 'line':
      return lineChart(columns, rows, x, xType, spec.series)
    case 'bar':
      return barChart(columns, rows, x, spec.series[0] as number)
    case 'stacked_bar':
      return spec.stack === null || spec.stack === undefined
        ? { kind: 'none', reason: NO_CHART }
        : stackedChart(columns, rows, x, spec.stack, spec.series[0] as number)
  }
}

function lineChart(
  columns: readonly string[],
  rows: Rows,
  time: number,
  timeType: ColumnType,
  series: number[],
): ChartSpec {
  const isMonth = /month/i.test(columns[time] ?? '') && timeType === 'number'
  const points = rows
    .filter((row) => row[time] !== null && row[time] !== undefined)
    .toSorted((a, b) => compareValues(a[time], b[time], timeType))
    .map((row) => ({
      label: isMonth ? monthName(row[time] as number) : timeLabel(row[time], timeType),
      values: series.map((index) => asNumber(row[index])),
    }))
  return {
    kind: 'line',
    xName: columns[time] ?? '',
    seriesNames: series.map((index) => columns[index] ?? ''),
    points,
  }
}

function barChart(columns: readonly string[], rows: Rows, text: number, number: number): ChartSpec {
  const points = rows
    .map((row) => ({ label: labelOf(row[text]), values: [asNumber(row[number])] }))
    // Biggest first; rows without a value go last.
    .toSorted((a, b) => (b.values[0] ?? -Infinity) - (a.values[0] ?? -Infinity))
  return {
    kind: 'bar',
    xName: columns[text] ?? '',
    seriesNames: [columns[number] ?? ''],
    points,
  }
}

/**
 * One bar per value of `x`, split into one part per value of `stack` ("sales per category, split
 * by year"). Bars biggest total first; parts in their own order (1997 before 1998).
 */
function stackedChart(
  columns: readonly string[],
  rows: Rows,
  x: number,
  stack: number,
  number: number,
): ChartSpec {
  const stackType = inferColumnType(rows.map((row) => row[stack]))
  const parts = [...new Set(rows.map((row) => row[stack]))].toSorted((a, b) =>
    a === null || a === undefined
      ? 1
      : b === null || b === undefined
        ? -1
        : compareValues(a, b, stackType),
  )
  const bars = new Map<string, (number | null)[]>()
  for (const row of rows) {
    const label = labelOf(row[x])
    const values = bars.get(label) ?? parts.map(() => null)
    const part = parts.indexOf(row[stack])
    // Two rows for the same bar and part (the SQL didn't group by both): add them up.
    const value = asNumber(row[number])
    values[part] = value === null ? (values[part] ?? null) : (values[part] ?? 0) + value
    bars.set(label, values)
  }
  const total = (values: (number | null)[]) => values.reduce<number>((sum, v) => sum + (v ?? 0), 0)
  const points = [...bars]
    .map(([label, values]) => ({ label, values }))
    .toSorted((a, b) => total(b.values) - total(a.values))
  return {
    kind: 'stacked_bar',
    xName: columns[x] ?? '',
    seriesNames: parts.map(labelOf),
    points,
  }
}

/** One point on a line chart's time axis: its value as the rows hold it, and its label. */
export type Period = { value: string | number; label: string }

/**
 * The time axis of a line chart (7.2's "Why did it change?" picks two of these), in time order,
 * labelled as the chart labels them. Empty for any other chart.
 */
export function periods(
  spec: ServerChart | null | undefined,
  columns: readonly string[],
  rows: Rows,
): Period[] {
  if (spec?.kind !== 'line' || spec.x === null || spec.x === undefined) return []
  const x = spec.x
  const type = inferColumnType(rows.map((row) => row[x]))
  const isMonth = /month/i.test(columns[x] ?? '') && type === 'number'
  const values = [...new Set(rows.map((row) => row[x]))].filter(
    (value): value is string | number => typeof value === 'string' || typeof value === 'number',
  )
  return values
    .toSorted((a, b) => compareValues(a, b, type))
    .map((value) => ({
      value,
      label: isMonth ? monthName(value as number) : timeLabel(value, type),
    }))
}

/** Month 1–12 as a short name in the browser's language ("Jan"); other numbers as they are. */
function monthName(month: number): string {
  if (month < 1 || month > 12) return String(month)
  return new Intl.DateTimeFormat(undefined, { month: 'short' }).format(new Date(2000, month - 1, 1))
}

function timeLabel(value: unknown, type: ColumnType): string {
  if (type === 'number') return String(value)
  // A whole day at midnight reads better without "00:00".
  if (typeof value === 'string' && type === 'datetime' && parseDate(value).getHours() === 0) {
    return formatValue(value.slice(0, 10), 'date')
  }
  return formatValue(value, type)
}

function labelOf(value: unknown): string {
  return value === null || value === undefined ? '(empty)' : formatValue(value, 'text')
}

function asNumber(value: unknown): number | null {
  return typeof value === 'number' ? value : null
}

/**
 * The chart in words, for screen readers (the drawing itself is an image to them):
 * "Bar chart of total_sales by category_name, 8 bars. Highest: Beverages, 267,868.18. Lowest: …".
 */
export function describeChart(spec: ChartSpec): string {
  if (spec.kind === 'none') return spec.reason
  const { kind, xName, seriesNames, points } = spec
  if (kind === 'stacked_bar') {
    return `Stacked bar chart by ${xName}, ${points.length} bars, each split by ${seriesNames.join(', ')}.`
  }
  const count = `${points.length} ${kind === 'bar' ? 'bars' : 'points'}`
  const parts = [
    kind === 'bar'
      ? `Bar chart of ${seriesNames[0]} by ${xName}, ${count}.`
      : `Line chart of ${seriesNames.join(', ')} by ${xName}, ${count}, from ${points[0]?.label} to ${points.at(-1)?.label}.`,
  ]
  // Highest and lowest of the first series: the facts a sighted reader takes from the shape.
  const valued = points.filter((point) => point.values[0] !== null && point.values[0] !== undefined)
  if (valued.length > 0) {
    const byValue = valued.toSorted((a, b) => (b.values[0] as number) - (a.values[0] as number))
    const highest = byValue[0] as ChartPoint
    const lowest = byValue.at(-1) as ChartPoint
    const name = seriesNames.length > 1 ? `${seriesNames[0]}: ` : ''
    parts.push(
      `${name}Highest: ${highest.label}, ${formatValue(highest.values[0], 'number')}.`,
      `Lowest: ${lowest.label}, ${formatValue(lowest.values[0], 'number')}.`,
    )
  }
  return parts.join(' ')
}
