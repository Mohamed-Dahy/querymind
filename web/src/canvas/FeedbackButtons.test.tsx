import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { afterEach, describe, expect, it } from 'vitest'

import { server } from '@/mocks/server'
import { renderWithQueryClient } from '@/test/render'

import { FeedbackButtons } from './FeedbackButtons'

const CONVERSATION = '1c9e7d5b-0000-4000-8000-000000000000'
const TURN_URL = `/api/conversations/${CONVERSATION}/turns/1/feedback`

afterEach(() => server.events.removeAllListeners())

/** `turn: null`: the answer wasn't saved (history off). */
function renderThumbs(turn: number | null = 1) {
  renderWithQueryClient(
    <>
      <h2 id="cell-1-question">How many orders were placed in 1997?</h2>
      <FeedbackButtons conversationId={CONVERSATION} turn={turn ?? undefined} cellId="cell-1" />
    </>,
  )
  return userEvent.setup()
}

/** Every rating request, as the API received it: "PUT 1 note", "DELETE". */
function recordRequests() {
  const sent: string[] = []
  server.events.on('request:start', async ({ request }) => {
    if (new URL(request.url).pathname !== TURN_URL) return
    if (request.method === 'DELETE') sent.push('DELETE')
    else {
      const { rating, comment } = (await request.clone().json()) as {
        rating: number
        comment: string | null
      }
      sent.push(`PUT ${rating}${comment ? ` ${comment}` : ''}`)
    }
  })
  return sent
}

const good = () => screen.getByRole('button', { name: 'Good answer' })
const wrong = () => screen.getByRole('button', { name: 'Wrong answer' })

describe('FeedbackButtons', () => {
  it('shows nothing for an answer that was not saved', () => {
    renderThumbs(null)
    expect(screen.queryByRole('group', { name: 'Rate this answer' })).toBeNull()
  })

  it('a 👍 is a toggle: a second click takes it back, and each is announced', async () => {
    const sent = recordRequests()
    const user = renderThumbs()
    expect(good()).toHaveAttribute('aria-pressed', 'false')
    expect(good()).toHaveAccessibleDescription('How many orders were placed in 1997?')

    await user.click(good())
    await waitFor(() => expect(good()).toHaveAttribute('aria-pressed', 'true'))
    expect(wrong()).toHaveAttribute('aria-pressed', 'false')
    expect(screen.getByText('Thanks: marked as a good answer.')).toBeInTheDocument()
    expect(screen.queryByLabelText(/What was wrong/)).toBeNull()

    await user.click(good())
    await waitFor(() => expect(good()).toHaveAttribute('aria-pressed', 'false'))
    expect(screen.getByText('Rating taken back.')).toBeInTheDocument()
    expect(sent).toEqual(['PUT 1', 'DELETE'])
  })

  it('a 👎 asks what was wrong, optionally, and sends the note with the rating', async () => {
    const sent = recordRequests()
    const user = renderThumbs()

    await user.click(wrong())
    const note = await screen.findByRole('textbox', { name: 'What was wrong? (optional)' })
    expect(wrong()).toHaveAttribute('aria-pressed', 'true')
    // Next in the Tab order after the buttons: no hunting for it.
    await user.tab()
    expect(note).toHaveFocus()

    await user.type(note, 'It counted cancelled orders.')
    await user.click(screen.getByRole('button', { name: 'Send note' }))

    expect(
      await screen.findByText('Thanks: your note was sent with the rating.'),
    ).toBeInTheDocument()
    await waitFor(() => expect(screen.queryByRole('textbox')).toBeNull())
    expect(wrong()).toHaveAttribute('aria-pressed', 'true')
    expect(sent).toEqual(['PUT -1', 'PUT -1 It counted cancelled orders.'])
  })

  it('shows the rating left before, and works from the keyboard', async () => {
    server.use(
      http.get(`/api/conversations/${CONVERSATION}/feedback`, () =>
        HttpResponse.json({ ratings: [{ n: 1, rating: -1, comment: 'old' }] }),
      ),
    )
    const user = renderThumbs()
    await waitFor(() => expect(wrong()).toHaveAttribute('aria-pressed', 'true'))
    // The note box is for a 👎 just given, not one from before.
    expect(screen.queryByRole('textbox')).toBeNull()

    await user.tab()
    expect(good()).toHaveFocus()
    await user.keyboard(' ')
    await waitFor(() => expect(good()).toHaveAttribute('aria-pressed', 'true'))
    expect(wrong()).toHaveAttribute('aria-pressed', 'false')
    expect(good()).toHaveFocus()
  })

  it('says why when the rating could not be saved, and keeps the buttons as they were', async () => {
    server.use(
      http.put(TURN_URL, () =>
        HttpResponse.json(
          { error: 'history_unavailable', message: "Feedback isn't available on this server." },
          { status: 503 },
        ),
      ),
    )
    const user = renderThumbs()

    await user.click(good())

    expect(await screen.findByRole('alert')).toHaveTextContent(
      "Feedback isn't available on this server.",
    )
    expect(good()).toHaveAttribute('aria-pressed', 'false')
  })
})
