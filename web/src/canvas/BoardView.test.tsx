import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { describe, expect, it, vi } from 'vitest'

import { MOCK_BOARD } from '@/mocks/boards'
import { answer } from '@/mocks/fixtures'
import { server } from '@/mocks/server'
import { renderApp } from '@/test/render'

import { BoardView } from './BoardView'
import { Composer } from './Composer'
import { conversationReducer, type Board, type Cell, type Conversation } from './state'

const EMPTY: Conversation = { id: null, cells: [] }

describe('the board in the canvas state', () => {
  it('goes planning → asking → its cells → stopped, saying why', () => {
    let state = conversationReducer(EMPTY, { type: 'boardStarted', request: 'sales overview' })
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
        board={{ request: 'sales', status: 'planning', questions: [], cellIds: [] }}
        cells={[]}
      />,
    )
    expect(screen.getByRole('status')).toHaveTextContent('Planning the board…')
    expect(screen.queryByRole('list', { name: 'Board' })).not.toBeInTheDocument()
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

describe('a board on the canvas (fake API)', () => {
  async function build() {
    renderApp('/')
    const user = userEvent.setup()
    await user.type(
      await screen.findByRole('textbox', { name: 'Your question' }),
      'Build me a sales overview',
    )
    await user.click(screen.getByRole('button', { name: 'Build a board' }))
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
})
