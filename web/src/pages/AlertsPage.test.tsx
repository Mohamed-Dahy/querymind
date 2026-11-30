import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { describe, expect, it } from 'vitest'

import { server } from '@/mocks/server'
import { renderApp } from '@/test/render'

// The mock API starts every test from its seed (mocks/watches.ts): an alert that fired (unread),
// a report (read), and a paused watch.

async function openAlerts() {
  renderApp('/alerts')
  return screen.findByRole('heading', { level: 1, name: 'Alerts' })
}

const inbox = () => screen.getByRole('region', { name: 'Inbox' })
const watches = () => screen.getByRole('region', { name: 'Your watches' })

describe('AlertsPage', () => {
  it('lists the inbox newest first, with unread items marked in words', async () => {
    await openAlerts()

    const items = await within(inbox()).findAllByRole('listitem')
    expect(items).toHaveLength(2)
    expect(items[0]).toHaveTextContent('Unusual: Monthly sales')
    expect(within(items[0]!).getByText('New')).toBeInTheDocument()
    expect(within(items[0]!).getByText('Unusual value')).toBeInTheDocument()
    expect(within(items[1]!).queryByText('New')).toBeNull()
    expect(within(inbox()).getByText('1 unread')).toBeInTheDocument()
  })

  it('marks everything read, and the menu’s count goes with it', async () => {
    const user = userEvent.setup()
    await openAlerts()
    const nav = screen.getByRole('navigation', { name: 'Main' })
    expect(await within(nav).findByRole('link', { name: 'Alerts, 1 unread' })).toBeInTheDocument()

    await user.click(await within(inbox()).findByRole('button', { name: 'Mark all read' }))

    expect(await within(inbox()).findByText('All read')).toBeInTheDocument()
    expect(within(inbox()).queryByText('New')).toBeNull()
    await waitFor(() => expect(within(nav).getByRole('link', { name: 'Alerts' })).toBeVisible())
  })

  it('lists the watches with their schedule in words, and why one is paused', async () => {
    await openAlerts()

    const rows = await within(watches()).findAllByRole('listitem')
    expect(rows[0]).toHaveTextContent('Every day at 09:00 (Europe/Berlin)')
    expect(rows[1]).toHaveTextContent('Every Sunday at 09:00 (Europe/Berlin)')
    expect(rows[1]).toHaveTextContent('Paused after 3 failed runs in a row')
    // Only the paused one can be resumed.
    expect(within(rows[0]!).queryByRole('button', { name: /^Resume/ })).toBeNull()
    expect(within(rows[1]!).getByRole('button', { name: /^Resume/ })).toBeInTheDocument()
  })

  it('runs a watch now: its finding lands in the inbox', async () => {
    const user = userEvent.setup()
    await openAlerts()

    await user.click(
      await within(watches()).findByRole('button', { name: 'Run now: Monthly sales' }),
    )

    await waitFor(() => expect(within(inbox()).getAllByRole('listitem')).toHaveLength(3))
    expect(within(inbox()).getByText('2 unread')).toBeInTheDocument()
  })

  it('asks before deleting, and Keep it changes nothing', async () => {
    const user = userEvent.setup()
    await openAlerts()

    await user.click(
      await within(watches()).findByRole('button', { name: 'Delete: Sales by category' }),
    )
    expect(screen.getByText('Delete this watch and its inbox items?')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Keep it' }))
    expect(within(watches()).getAllByRole('listitem')).toHaveLength(2)

    await user.click(within(watches()).getByRole('button', { name: 'Delete: Sales by category' }))
    await user.click(screen.getByRole('button', { name: 'Delete' }))

    await waitFor(() => expect(within(watches()).getAllByRole('listitem')).toHaveLength(1))
    // Its report went with it.
    await waitFor(() => expect(within(inbox()).getAllByRole('listitem')).toHaveLength(1))
  })

  it('says what to do when there is nothing yet', async () => {
    server.use(
      http.get('/api/watches', () => HttpResponse.json({ watches: [] })),
      http.get('/api/inbox', () => HttpResponse.json({ items: [], unread: 0 })),
    )
    await openAlerts()

    expect(await screen.findByText(/No watches yet\. On an answer, choose/)).toBeInTheDocument()
    expect(
      screen.getByText(/Nothing yet\. When a watch finds an unusual value/),
    ).toBeInTheDocument()
  })

  it('email: sends a link to an unchecked address, says when one is checked', async () => {
    const user = userEvent.setup()
    await openAlerts()
    const email = () => screen.getByRole('region', { name: 'Email' })

    expect(await within(email()).findByText(/isn.t checked yet/)).toBeInTheDocument()
    await user.click(within(email()).getByRole('button', { name: 'Send me a link' }))
    expect(await within(email()).findByRole('status')).toHaveTextContent(
      'It works once, for 24 hours.',
    )
  })

  it('email: a checked address, or a server that sends none', async () => {
    server.use(
      http.get('/api/auth/email-check', () =>
        HttpResponse.json({
          email_on: true,
          email: 'analyst@example.com',
          checked_at: '2026-11-30T09:00:00Z',
        }),
      ),
    )
    const { unmount } = renderApp('/alerts')
    expect(await screen.findByText(/is checked \(/)).toBeInTheDocument()
    unmount()

    server.use(
      http.get('/api/auth/email-check', () =>
        HttpResponse.json({ email_on: false, email: 'analyst@example.com', checked_at: null }),
      ),
    )
    renderApp('/alerts')
    expect(await screen.findByText(/This server doesn.t send email/)).toBeInTheDocument()
  })
})
