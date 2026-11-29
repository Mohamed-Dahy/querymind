import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { describe, expect, it, vi } from 'vitest'

import { changeAnswer } from '@/mocks/change'
import { answer, monthly } from '@/mocks/fixtures'

import type { ChangeRequest } from '@/api/stream'

import { AnswerCell } from './AnswerCell'
import { ChangeView, WhyChange } from './ChangeView'

type Explain = (change: ChangeRequest, question: string) => void

const shortMonth = (month: number) =>
  new Intl.DateTimeFormat(undefined, { month: 'short' }).format(new Date(2000, month - 1, 1))

const BREAKDOWN = changeAnswer({
  question: 'Why did total_sales change from Apr to May?',
  conversation_id: crypto.randomUUID(),
  change: { measure: 'total_sales', period_column: 'month', before: 4, after: 5 },
})

describe('WhyChange', () => {
  function renderWhy(busy = false) {
    const onExplain = vi.fn<Explain>()
    render(
      <WhyChange
        chart={monthly.chart}
        columns={monthly.columns}
        rows={monthly.rows}
        busy={busy}
        onExplain={onExplain}
      />,
    )
    return onExplain
  }

  it('asks about the last two points by default, in the chart’s own words', async () => {
    const onExplain = renderWhy()

    await userEvent.click(screen.getByRole('button', { name: 'Why did it change?' }))

    expect(onExplain).toHaveBeenCalledWith(
      { measure: 'total_sales', period_column: 'month', before: 11, after: 12 },
      `Why did total_sales change from ${shortMonth(11)} to ${shortMonth(12)}?`,
    )
  })

  it('lets you pick the two points, and refuses the same one twice', async () => {
    const onExplain = renderWhy()
    const user = userEvent.setup()

    await user.selectOptions(screen.getByRole('combobox', { name: 'From' }), shortMonth(1))
    await user.click(screen.getByRole('button', { name: 'Why did it change?' }))
    expect(onExplain).toHaveBeenLastCalledWith(
      expect.objectContaining({ before: 1, after: 12 }),
      expect.any(String),
    )

    await user.selectOptions(screen.getByRole('combobox', { name: 'From' }), shortMonth(12))
    expect(screen.getByText('Pick two different points.')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Why did it change?' })).toBeDisabled()
  })

  it('waits while another question runs', () => {
    renderWhy(true)
    expect(screen.getByRole('button', { name: 'Why did it change?' })).toBeDisabled()
  })

  it('is not there for a chart that is not over time', () => {
    const { container } = render(
      <WhyChange
        chart={answer.chart}
        columns={answer.columns}
        rows={answer.rows}
        busy={false}
        onExplain={vi.fn<Explain>()}
      />,
    )
    expect(container).toBeEmptyDOMElement()
  })
})

describe('ChangeView', () => {
  it('shows the best dimension’s movers with their numbers and shares, in words', () => {
    render(<ChangeView change={BREAKDOWN.change!} />)

    const region = screen.getByRole('region', { name: 'What changed it' })
    expect(within(region).getByRole('heading')).toHaveTextContent(/^By country:/)
    const rows = within(region).getAllByRole('listitem')
    expect(rows[0]).toHaveTextContent('USA')
    expect(rows[0]).toHaveTextContent('70% of it')
    expect(screen.getByText(/Also split by category/)).toBeInTheDocument()
  })
})

describe('AnswerCell with 7.2', () => {
  it('offers "Why did it change?" under a line chart, and shows a breakdown when it has one', () => {
    const { unmount } = render(
      <MemoryRouter>
        <AnswerCell reply={monthly} onExplainChange={vi.fn<Explain>()} />
      </MemoryRouter>,
    )
    expect(screen.getByRole('button', { name: 'Why did it change?' })).toBeInTheDocument()
    unmount()

    render(
      <MemoryRouter>
        <AnswerCell reply={BREAKDOWN} />
      </MemoryRouter>,
    )
    expect(screen.getByRole('region', { name: 'What changed it' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Why did it change?' })).not.toBeInTheDocument()
  })
})
