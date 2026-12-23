import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { MemoryRouter } from 'react-router'
import { describe, expect, it } from 'vitest'

import type { WatchCreate } from '@/api/watches'
import { Toaster } from '@/components/ui/sonner'
import { answer, monthly } from '@/mocks/fixtures'
import { server } from '@/mocks/server'
import { renderWithQueryClient } from '@/test/render'

import { WatchActions } from './WatchActions'

/** `turn: null`: the answer wasn't saved (history off). */
function renderActions(reply = monthly, turn: number | null = 1) {
  return renderWithQueryClient(
    <MemoryRouter>
      <WatchActions reply={reply} turn={turn ?? undefined} cellId="cell-1" />
      <Toaster />
    </MemoryRouter>,
  )
}

/** Notes every POST /watches body, and answers as the mock API does. */
function captureCreates() {
  const sent: WatchCreate[] = []
  server.events.on('request:start', async ({ request }) => {
    if (request.method === 'POST' && new URL(request.url).pathname === '/api/watches') {
      sent.push((await request.clone().json()) as WatchCreate)
    }
  })
  return sent
}

describe('WatchActions', () => {
  it('offers both on a line over time, only a report on bars, and nothing unsaved', () => {
    const { unmount } = renderActions(monthly)
    expect(screen.getByRole('button', { name: 'Watch for unusual values' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Schedule a report' })).toBeInTheDocument()
    unmount()

    const bars = renderActions(answer)
    expect(screen.queryByRole('button', { name: 'Watch for unusual values' })).toBeNull()
    expect(screen.getByRole('button', { name: 'Schedule a report' })).toBeInTheDocument()
    bars.unmount()

    renderActions(monthly, null) // history off: the answer has no saved turn
    expect(screen.queryByRole('button', { name: 'Schedule a report' })).toBeNull()
  })
})

describe('WatchDialog', () => {
  it('sends which answer and the schedule, never SQL, in the browser’s time zone', async () => {
    const user = userEvent.setup()
    const sent = captureCreates()
    renderActions(monthly, 3)

    await user.click(screen.getByRole('button', { name: 'Watch for unusual values' }))
    const name = await screen.findByLabelText('Name')
    expect(name).toHaveValue(monthly.question)
    await user.clear(name)
    await user.type(name, 'Monthly sales')
    await user.selectOptions(screen.getByLabelText('How often'), 'week')
    await user.selectOptions(screen.getByLabelText('Day'), 'Sunday')
    await user.selectOptions(screen.getByLabelText('Time'), '07:00')
    await user.click(screen.getByRole('button', { name: 'Start watching' }))

    await waitFor(() => expect(sent).toHaveLength(1))
    expect(sent[0]).toEqual({
      conversation_id: monthly.conversation_id,
      n: 3,
      kind: 'alert',
      name: 'Monthly sales',
      schedule: {
        every: 'week',
        hour: 7,
        weekday: 6,
        timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
      },
      email: false,
    })
    // Closed, with a toast that says how often and where to look.
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(await screen.findByText('Monthly sales: every sunday at 07:00.')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Open Alerts' })).toHaveAttribute('href', '/alerts')
  })

  it('asks no day or time for an hourly schedule, and says the schedule in words', async () => {
    const user = userEvent.setup()
    renderActions(answer)

    await user.click(screen.getByRole('button', { name: 'Schedule a report' }))
    expect(await screen.findByLabelText('Day')).toBeInTheDocument() // a report starts weekly
    expect(screen.getByText(/Every Monday at 09:00/)).toBeInTheDocument()

    await user.selectOptions(screen.getByLabelText('How often'), 'hour')
    expect(screen.queryByLabelText('Day')).toBeNull()
    expect(screen.queryByLabelText('Time')).toBeNull()
    expect(screen.getByText('Every hour.')).toBeInTheDocument()
  })

  it('shows the API’s refusal next to the form and stays open', async () => {
    const user = userEvent.setup()
    server.use(
      http.post('/api/watches', () =>
        HttpResponse.json(
          { error: 'watch_limit', message: 'You already have 10 watches.' },
          { status: 409 },
        ),
      ),
    )
    renderActions(answer)

    await user.click(screen.getByRole('button', { name: 'Schedule a report' }))
    await user.click(await screen.findByRole('button', { name: 'Schedule it' }))

    const error = await screen.findByRole('alert')
    expect(error).toHaveTextContent("You've reached the most watches.")
    expect(error).toHaveTextContent('You already have 10 watches.')
    expect(screen.getByRole('dialog')).toBeInTheDocument()
  })

  it('gives the focus back to its button when it closes', async () => {
    const user = userEvent.setup()
    renderActions(answer)
    const opener = screen.getByRole('button', { name: 'Schedule a report' })

    await user.click(opener)
    await screen.findByRole('dialog')
    await user.keyboard('{Escape}')

    await waitFor(() => expect(opener).toHaveFocus())
  })

  it('offers email only once the address is checked', async () => {
    const user = userEvent.setup()
    renderActions(answer)

    await user.click(screen.getByRole('button', { name: 'Schedule a report' }))
    const box = await screen.findByRole('checkbox', { name: 'Also email me' })
    expect(box).toBeDisabled()
    expect(box).toHaveAccessibleDescription(/isn.t checked yet: check it on the Alerts page first/)
  })

  it('sends email: true when a checked owner asks for it', async () => {
    const user = userEvent.setup()
    server.use(
      http.get('/api/auth/email-check', () =>
        HttpResponse.json({
          email_on: true,
          email: 'analyst@example.com',
          checked_at: '2026-11-30T09:00:00Z',
        }),
      ),
    )
    const sent = captureCreates()
    renderActions(answer)

    await user.click(screen.getByRole('button', { name: 'Schedule a report' }))
    const box = await screen.findByRole('checkbox', { name: 'Also email me' })
    await waitFor(() => expect(box).toBeEnabled())
    await user.click(box)
    await user.click(screen.getByRole('button', { name: 'Schedule it' }))

    await waitFor(() => expect(sent).toHaveLength(1))
    expect(sent[0]?.email).toBe(true)
  })
})
