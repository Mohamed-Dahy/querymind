import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { MOCK_BOARD } from '@/mocks/boards'
import { answer } from '@/mocks/fixtures'
import { STREAM_URL } from '@/mocks/handlers'
import { server } from '@/mocks/server'
import { renderApp } from '@/test/render'

import { BoardView } from './BoardView'
import { Composer } from './Composer'
import { conversationReducer, type Board, type Cell, type Conversation } from './state'

const EMPTY: Conversation = { id: null, cells: [] }

describe('the board in the canvas state', () => {
  it('goes planning → asking → its cells → stopped, saying why', () => {
    let state = conversationReducer(EMPTY, {
      type: 'boardStarted',
      boardId: 'b1',
      request: 'sales overview',
    })
    expect(state.board?.status).toBe('planning')

    state = conversationReducer(state, {
      type: 'boardPlanned',
      title: MOCK_BOARD.title,
      questions: MOCK_BOARD.questions,
    })
    state = conversationReducer(state, { type: 'boardAsked', cellId: 'c1' })
    state = conversationReducer(state, {
      type: 'boardEnded',
      status: 'stopped',
      error: { code: 'rate_limited', message: 'You can ask 10 questions a minute.' },
    })

    expect(state.board).toMatchObject({
      status: 'stopped',
      title: 'Sales overview',
      cellIds: ['c1'],
      error: { code: 'rate_limited' },
    })
  })
})

describe('BoardView', () => {
  const board: Board = {
    id: 'b1',
    request: 'Build me a sales overview',
    status: 'stopped',
    title: 'Sales overview',
    questions: MOCK_BOARD.questions,
    cellIds: ['done', 'failed'],
    error: { code: 'rate_limited', message: 'You can ask 10 questions a minute.' },
  }
  const cells: Cell[] = [
    { id: 'done', question: answer.question, status: 'done', reply: answer },
    {
      id: 'failed',
      question: 'Total sales per month in 1997',
      status: 'failed',
      error: { code: 'rate_limited', message: 'You can ask 10 questions a minute.' },
    },
  ]

  it('shows each card as far as it got, and why it stopped', () => {
    render(<BoardView board={board} cells={cells} />)

    expect(screen.getByRole('heading', { level: 2, name: 'Sales overview' })).toBeInTheDocument()
    expect(screen.getByRole('status')).toHaveTextContent(
      'Stopped after 2 of 3: You can ask 10 questions a minute.',
    )
    const [first, second, third] = within(screen.getByRole('list', { name: 'Board' })).getAllByRole(
      'listitem',
    )
    expect(first).toHaveTextContent(answer.answer)
    expect(second).toHaveTextContent('You can ask 10 questions a minute.')
    expect(third).toHaveTextContent('Not asked.')
  })

  it('says it is planning before there are questions', () => {
    render(
      <BoardView
        board={{ id: 'b1', request: 'sales', status: 'planning', questions: [], cellIds: [] }}
        cells={[]}
      />,
    )
    expect(screen.getByRole('status')).toHaveTextContent('Planning the board…')
    expect(screen.queryByRole('list', { name: 'Board' })).not.toBeInTheDocument()
  })

  it('has a Stop button while it is planned or asked, and none once it ended', async () => {
    const onStop = vi.fn<() => void>()
    const planning: Board = {
      id: 'b1',
      request: 'sales',
      status: 'planning',
      questions: [],
      cellIds: [],
    }
    const { rerender } = render(<BoardView board={planning} cells={[]} onStop={onStop} />)

    await userEvent.click(screen.getByRole('button', { name: 'Stop' }))
    expect(onStop).toHaveBeenCalledOnce()
    expect(screen.getByRole('button', { name: 'Stop' })).toHaveAccessibleDescription('Your board')

    rerender(<BoardView board={{ ...board, status: 'asking' }} cells={cells} onStop={onStop} />)
    expect(screen.getByRole('button', { name: 'Stop' })).toBeInTheDocument()

    rerender(<BoardView board={board} cells={cells} onStop={onStop} />)
    expect(screen.queryByRole('button', { name: 'Stop' })).not.toBeInTheDocument()
  })

  it('says a board stopped while planning asked nothing, and one stopped between questions where', () => {
    const { rerender } = render(
      <BoardView
        board={{ id: 'b1', request: 'sales', status: 'stopped', questions: [], cellIds: [] }}
        cells={[]}
      />,
    )
    expect(screen.getByRole('status')).toHaveTextContent(
      'Stopped while planning. No question was asked.',
    )

    const { error: _error, ...noReason } = board
    rerender(<BoardView board={{ ...noReason, cellIds: ['done'] }} cells={cells} />)
    expect(screen.getByRole('status')).toHaveTextContent('Stopped after 1 of 3.')
  })
})

describe('Build a board in the composer', () => {
  it('is on the console only, and sends the text as the request', async () => {
    const onBoard = vi.fn<(request: string) => void>()
    const { rerender } = render(
      <Composer variant="console" onSubmit={vi.fn<(q: string) => void>()} onBoard={onBoard} />,
    )
    await userEvent.type(screen.getByRole('textbox'), 'Build me a sales overview')
    await userEvent.click(screen.getByRole('button', { name: 'Build a board' }))
    expect(onBoard).toHaveBeenCalledWith('Build me a sales overview')

    rerender(<Composer variant="dock" onSubmit={vi.fn<(q: string) => void>()} onBoard={onBoard} />)
    expect(screen.queryByRole('button', { name: 'Build a board' })).not.toBeInTheDocument()
  })
})

/** How many questions the app sent from now on (POST /api/ask/stream). */
function countQuestions() {
  let count = 0
  server.events.on('request:start', ({ request }) => {
    if (new URL(request.url).pathname === STREAM_URL) count += 1
  })
  return () => count
}

/** The plan request waits until the test lets it answer, so the board stays in "planning". */
function holdPlan() {
  let release = () => {}
  const released = new Promise<void>((resolve) => {
    release = resolve
  })
  server.use(
    http.post('/api/boards/plan', async () => {
      await released
      return HttpResponse.json(MOCK_BOARD)
    }),
  )
  return release
}

/** Long enough for a plan that was let go to have sent its first question, if it still could. */
const settle = () => new Promise((resolve) => setTimeout(resolve, 300))

afterEach(() => server.events.removeAllListeners())

describe('a board on the canvas (fake API)', () => {
  async function build() {
    const rendered = renderApp('/')
    const user = userEvent.setup()
    await user.type(
      await screen.findByRole('textbox', { name: 'Your question' }),
      'Build me a sales overview',
    )
    await user.click(screen.getByRole('button', { name: 'Build a board' }))
    return { user, ...rendered }
  }

  it('plans, then asks each question in turn until all are answered', async () => {
    await build()

    expect(
      await screen.findByRole('heading', { level: 2, name: 'Sales overview' }),
    ).toBeInTheDocument()
    expect(await screen.findByText('All 3 answered.', {}, { timeout: 10_000 })).toBeInTheDocument()
  })

  it('stops at a rate limit, and the rest are not asked', async () => {
    server.use(
      http.post('/api/boards/plan', () =>
        HttpResponse.json({
          ...MOCK_BOARD,
          questions: [MOCK_BOARD.questions[0], 'limit: questions_minute', 'Top 10 customers'],
        }),
      ),
    )
    await build()

    expect(
      await screen.findByText(/^Stopped after 2 of 3:/, {}, { timeout: 10_000 }),
    ).toBeInTheDocument()
    const cards = within(screen.getByRole('list', { name: 'Board' })).getAllByRole('listitem')
    expect(cards[2]).toHaveTextContent('Not asked.')
  })

  // Audit QM-25: a board being planned could not be stopped, and starting over didn't stop it.
  it('Stop while planning: none of its questions are asked', async () => {
    const release = holdPlan()
    const asked = countQuestions()
    const { user } = await build()
    expect(await screen.findByText('Planning the board…')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Stop' }))

    expect(
      await screen.findByText('Stopped while planning. No question was asked.'),
    ).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Stop' })).not.toBeInTheDocument()
    expect(screen.getByRole('textbox', { name: 'Your question' })).toHaveFocus()
    release()
    await settle()
    expect(asked()).toBe(0)
  })

  it('a new conversation while planning: the planned questions are not sent into it', async () => {
    const release = holdPlan()
    const asked = countQuestions()
    const { user } = await build()
    await screen.findByText('Planning the board…')

    // By name: the board's own <header> is a "banner" too.
    await user.click(screen.getByRole('button', { name: /New conversation/ }))
    release()
    await settle()

    expect(asked()).toBe(0)
    expect(screen.queryByRole('heading', { level: 2, name: 'Your board' })).not.toBeInTheDocument()
    expect(
      screen.queryByRole('heading', { level: 2, name: 'Sales overview' }),
    ).not.toBeInTheDocument()
  })

  it('a workspace switch while planning: no question goes out with the new token', async () => {
    const release = holdPlan()
    const asked = countQuestions()
    const { user } = await build()
    await screen.findByText('Planning the board…')

    await user.click(screen.getByRole('button', { name: 'Account' }))
    await user.click(await screen.findByRole('button', { name: /Switch to Acme Sales/ }))
    await screen.findByText('Switched to Acme Sales.')
    release()
    await settle()

    expect(asked()).toBe(0)
  })

  it('no question can be typed in while it is planned: Ask waits', async () => {
    const release = holdPlan()
    const asked = countQuestions()
    const { user } = await build()
    await screen.findByText('Planning the board…')

    await user.type(screen.getByRole('textbox', { name: 'Your question' }), 'How many orders?')
    const ask = screen.getByRole('button', { name: 'Asking…' })
    expect(ask).toHaveAttribute('aria-disabled', 'true')
    await user.click(ask)
    release()

    expect(
      await screen.findByRole('heading', { level: 2, name: 'Sales overview' }),
    ).toBeInTheDocument()
    await screen.findByText('All 3 answered.', {}, { timeout: 10_000 })
    expect(asked()).toBe(3) // the board's three, not the typed one
  })

  it('Stop while asking: that question stops, and the rest are not asked', async () => {
    server.use(
      http.post('/api/boards/plan', () =>
        HttpResponse.json({
          ...MOCK_BOARD,
          questions: ['stream: stuck sales per month', 'Top 10 customers', 'Orders per country'],
        }),
      ),
    )
    const asked = countQuestions()
    const { user } = await build()
    await screen.findByText('Asking 1 of 3…')

    await user.click(screen.getByRole('button', { name: 'Stop' }))

    expect(
      await screen.findByText(/^Stopped after 1 of 3: A step that was already running/),
    ).toBeInTheDocument()
    const cards = within(screen.getByRole('list', { name: 'Board' })).getAllByRole('listitem')
    expect(cards[1]).toHaveTextContent('Not asked.')
    expect(cards[2]).toHaveTextContent('Not asked.')
    await settle()
    expect(asked()).toBe(1) // only the stuck one
  })
})
