import { describe, expect, it } from 'vitest'

import { answer, monthly, single } from '@/mocks/fixtures'

import { chartFromSpec, describeChart, type ChartSpec, type ServerChart } from './pickChart'

const NUMBER = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 })

function labels(spec: ChartSpec): string[] {
  return spec.kind === 'none' ? [] : spec.points.map((point) => point.label)
}

const line = (x: number, series: number[]): ServerChart => ({ kind: 'line', x, series })
const bar: ServerChart = { kind: 'bar', x: 0, series: [1] }

describe('chartFromSpec on the recorded answers (the server chose their charts)', () => {
  it('sales per category → a bar chart, biggest first', () => {
    const spec = chartFromSpec(answer.chart, answer.columns, answer.rows)

    expect(spec).toMatchObject({
      kind: 'bar',
      xName: 'category_name',
      seriesNames: ['total_sales'],
    })
    expect(labels(spec)[0]).toBe('Beverages')
    expect(labels(spec).at(-1)).toBe('Grains/Cereals')
  })

  it('sales per month (month = 1–12) → a line in month order, with month names', () => {
    const spec = chartFromSpec(monthly.chart, monthly.columns, monthly.rows)

    expect(spec).toMatchObject({ kind: 'line', xName: 'month', seriesNames: ['total_sales'] })
    const january = new Intl.DateTimeFormat(undefined, { month: 'short' }).format(
      new Date(2000, 0, 1),
    )
    expect(labels(spec)).toHaveLength(12)
    expect(labels(spec)[0]).toBe(january)
  })

  it("one number → no chart, with the server's reason", () => {
    expect(chartFromSpec(single.chart, single.columns, single.rows)).toEqual({
      kind: 'none',
      reason: 'One row: the number says it all.',
    })
  })
})

describe('chartFromSpec', () => {
  it('no spec (an answer saved before 7.1) or no rows (a reopened answer) → no chart', () => {
    expect(chartFromSpec(undefined, ['a', 'n'], [['x', 1]]).kind).toBe('none')
    expect(chartFromSpec(bar, ['a', 'n'], []).kind).toBe('none')
  })

  it('a line is drawn in time order, nulls in the values kept as gaps', () => {
    const spec = chartFromSpec(
      line(0, [1]),
      ['order_date', 'orders'],
      [
        ['1997-03-01', 5],
        ['1997-01-01', null],
        ['1997-02-01', 7],
      ],
    )

    expect(spec.kind !== 'none' && spec.points.map((point) => point.values[0])).toEqual([
      null,
      7,
      5,
    ])
  })

  it('a timestamp at midnight reads as a date; whole-number years sort as numbers', () => {
    const days = chartFromSpec(
      line(0, [1]),
      ['month', 'sales'],
      [
        ['1997-01-01T00:00:00', 1],
        ['1997-02-01T00:00:00', 2],
      ],
    )
    expect(labels(days)[0]).toBe(
      new Intl.DateTimeFormat(undefined, { dateStyle: 'medium' }).format(new Date(1997, 0, 1)),
    )
    const years = chartFromSpec(
      line(0, [1]),
      ['order_year', 'sales'],
      [
        [1997, 1],
        [1996, 2],
      ],
    )
    expect(labels(years)).toEqual(['1996', '1997'])
  })

  it('puts a bar without a value last, and names an empty category', () => {
    const spec = chartFromSpec(
      bar,
      ['name', 'n'],
      [
        ['a', null],
        [null, 3],
        ['c', 5],
      ],
    )
    expect(labels(spec)).toEqual(['c', '(empty)', 'a'])
  })

  it('a stacked bar: one bar per label, biggest total first, one part per value in order', () => {
    const spec = chartFromSpec(
      { kind: 'stacked_bar', x: 0, series: [2], stack: 1 },
      ['category', 'year', 'sales'],
      [
        ['Dairy', '1998', 4],
        ['Beverages', '1997', 5],
        ['Dairy', '1997', 1],
        ['Beverages', '1998', 6],
        ['Dairy', '1998', 2], // the same bar and part twice: added up
      ],
    )

    expect(spec).toEqual({
      kind: 'stacked_bar',
      xName: 'category',
      seriesNames: ['1997', '1998'],
      points: [
        { label: 'Beverages', values: [5, 6] },
        { label: 'Dairy', values: [1, 6] },
      ],
    })
  })
})

describe('describeChart', () => {
  it('says what a sighted reader sees in the bar chart', () => {
    expect(describeChart(chartFromSpec(answer.chart, answer.columns, answer.rows))).toBe(
      `Bar chart of total_sales by category_name, 8 bars. Highest: Beverages, ${NUMBER.format(267868.18)}. Lowest: Grains/Cereals, ${NUMBER.format(95744.59)}.`,
    )
  })

  it('names the range of a line chart', () => {
    const text = describeChart(chartFromSpec(monthly.chart, monthly.columns, monthly.rows))
    expect(text).toMatch(
      /^Line chart of total_sales by month, 12 points, from \S+ to \S+\. Highest: /,
    )
  })

  it('names the bars and the parts of a stacked bar', () => {
    const spec = chartFromSpec(
      { kind: 'stacked_bar', x: 0, series: [2], stack: 1 },
      ['category', 'year', 'sales'],
      [
        ['Dairy', '1997', 1],
        ['Dairy', '1998', 2],
      ],
    )
    expect(describeChart(spec)).toBe(
      'Stacked bar chart by category, 1 bars, each split by 1997, 1998.',
    )
  })

  it('gives the reason when there is no chart', () => {
    expect(describeChart(chartFromSpec(single.chart, single.columns, single.rows))).toBe(
      'One row: the number says it all.',
    )
  })
})
