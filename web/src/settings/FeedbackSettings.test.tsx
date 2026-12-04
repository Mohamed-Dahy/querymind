import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it } from 'vitest'

import { setSession } from '@/api/session'
import { MOCK_ROLE_KEY, mockSession, mockUser } from '@/mocks/session'
import { renderApp } from '@/test/render'

// The mock API's seed (mocks/feedback.ts): a 👍 and a 👎 to review, one approved, one example.
const GOOD = 'How many orders were placed in 1997?'
const WRONG = 'How many orders shipped late?'
const EXAMPLE = 'What are the top 5 products by sales?'

async function openTab(path = '/settings/feedback') {
  const rendered = renderApp(path)
  await screen.findByRole('list', { name: 'Ratings' })
  return { ...rendered, user: userEvent.setup() }
}

const ratings = () => screen.queryByRole('list', { name: 'Ratings' })
const examples = () => screen.getByRole('list', { name: 'Learned examples' })

describe('Settings → Feedback', () => {
  it('lists the good answers to review first, each with its question, SQL and actions', async () => {
    await openTab()

    const tabs = screen.getByRole('navigation', { name: 'Settings' })
    expect(within(tabs).getByRole('link', { name: 'Feedback' })).toHaveAttribute(
      'aria-current',
      'page',
    )
    await waitFor(() => expect(document.title).toBe('Feedback · Settings · QueryMind'))
    expect(screen.getByRole('combobox', { name: 'Show' })).toHaveValue('good')

    const item = within(ratings()!).getByRole('article', { name: GOOD })
    expect(item).toHaveTextContent('Good answer')
    expect(item).toHaveTextContent('Northwind + Chinook')
    expect(within(item).getByText(/SQL/)).toBeInTheDocument()
    expect(
      within(item).getByRole('button', { name: 'Use as example' }),
    ).toHaveAccessibleDescription(GOOD)
    expect(within(item).getByRole('button', { name: 'Dismiss' })).toBeInTheDocument()
    expect(within(ratings()!).queryByRole('article', { name: WRONG })).toBeNull()
  })

  it('"Use as example" moves a good answer into the learned examples', async () => {
    const { user } = await openTab()
    const item = within(ratings()!).getByRole('article', { name: GOOD })

    await user.click(within(item).getByRole('button', { name: 'Use as example' }))

    expect(
      await within(examples()).findByRole('article', { name: GOOD }, { timeout: 3000 }),
    ).toBeInTheDocument()
    expect(await screen.findByText('No good answer is waiting for review.')).toBeVisible()
    expect(screen.getByRole('heading', { name: 'Ratings' })).toHaveFocus()
    expect(screen.getByText(/Added as an example/)).toBeInTheDocument()
  })

  it('a wrong answer shows its note and can only be dismissed', async () => {
    const { user, router } = await openTab('/settings/feedback?show=wrong')
    expect(screen.getByRole('combobox', { name: 'Show' })).toHaveValue('wrong')

    const item = within(ratings()!).getByRole('article', { name: WRONG })
    expect(item).toHaveTextContent('Wrong answer')
    expect(item).toHaveTextContent('Note: It counted cancelled orders too.')
    expect(within(item).queryByRole('button', { name: 'Use as example' })).toBeNull()

    await user.click(within(item).getByRole('button', { name: 'Dismiss' }))
    expect(await screen.findByText('No wrong answer is waiting for review.')).toBeVisible()

    await user.selectOptions(screen.getByRole('combobox', { name: 'Show' }), 'dismissed')
    const dismissed = await within(await screen.findByRole('list', { name: 'Ratings' })).findByRole(
      'article',
      { name: WRONG },
    )
    // Reviewed already: nothing left to do with it.
    expect(within(dismissed).queryByRole('button')).toBeNull()
    expect(router.state.location.search).toBe('?show=dismissed')
  })

  it('removes a learned example after a confirm', async () => {
    const { user } = await openTab()
    const example = await within(examples()).findByRole('article', { name: EXAMPLE })

    await user.click(within(example).getByRole('button', { name: `Remove ${EXAMPLE}` }))
    const dialog = await screen.findByRole('dialog', { name: 'Remove this example?' })
    await user.click(within(dialog).getByRole('button', { name: 'Remove' }))

    expect(
      await screen.findByText('No learned example yet. Approve a good answer above to add one.'),
    ).toBeVisible()
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: 'Learned examples' })).toHaveFocus(),
    )
  })

  it('another role sees no Feedback tab, and its URL says why', async () => {
    localStorage.setItem(MOCK_ROLE_KEY, 'analyst')
    setSession({ ...mockSession, user: { ...mockUser, role: 'analyst' } })
    renderApp('/settings/feedback')

    expect(
      await screen.findByText('Only an admin of this workspace can review its feedback.'),
    ).toBeVisible()
    const tabs = screen.getByRole('navigation', { name: 'Settings' })
    expect(within(tabs).queryByRole('link', { name: 'Feedback' })).toBeNull()
    expect(ratings()).toBeNull()
  })
})
