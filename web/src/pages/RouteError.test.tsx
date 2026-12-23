import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { handleStaleChunk, reloadPage } from '@/lib/staleChunks'
import { renderApp } from '@/test/render'

// The error a broken page throws, set by each test.
const thrown = vi.hoisted(() => ({ error: new Error('a bug in the page') }))

// Two pages that break when drawn: one inside the shell (Explore, a lazy page) and one outside it
// (the login page).
vi.mock('@/pages/ExplorePage', () => ({
  default: () => {
    throw thrown.error
  },
}))
vi.mock('@/auth/AuthPage', () => ({
  AuthPage: () => {
    throw thrown.error
  },
}))
// The real module, except that Reload doesn't reload (jsdom can't).
vi.mock('@/lib/staleChunks', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/staleChunks')>()),
  reloadPage: vi.fn<() => void>(),
}))

beforeEach(() => {
  // React logs every error a boundary catches; here they are expected.
  vi.spyOn(console, 'error').mockImplementation(() => {})
})

afterEach(() => {
  vi.restoreAllMocks()
  thrown.error = new Error('a bug in the page')
})

describe('RouteError', () => {
  it('replaces only the broken page: the shell and its rail stay', async () => {
    renderApp('/explore')

    const heading = await screen.findByRole('heading', {
      name: 'Something went wrong on this page',
    })
    // Focus moves in an effect, just after the heading appears: wait for it (it raced in CI).
    await waitFor(() => expect(heading).toHaveFocus())
    expect(screen.getByRole('navigation', { name: 'Main' })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Back to the canvas' })).toHaveAttribute('href', '/')
  })

  it('goes away when the user goes to another page', async () => {
    const user = userEvent.setup()
    const { router } = renderApp('/explore')
    await screen.findByRole('heading', { name: 'Something went wrong on this page' })

    await user.click(screen.getByRole('link', { name: 'Back to the canvas' }))

    expect(router.state.location.pathname).toBe('/')
    expect(await screen.findByRole('heading', { name: 'Ask about your data' })).toBeInTheDocument()
    expect(screen.queryByText('Something went wrong on this page')).not.toBeInTheDocument()
  })

  it('says a file did not load when the page broke for that reason', async () => {
    const failure = new TypeError('Failed to fetch dynamically imported module')
    // As main.tsx's listener sees it when it doesn't reload (here: offline).
    handleStaleChunk(
      Object.assign(new Event('vite:preloadError', { cancelable: true }), { payload: failure }),
      {
        reload: vi.fn<() => void>(),
        storage: () => null,
        now: () => 0,
        online: () => false,
      },
    )
    thrown.error = failure

    renderApp('/explore')

    expect(
      await screen.findByRole('heading', { name: 'This page needs a reload' }),
    ).toBeInTheDocument()
    expect(
      screen.getByText(/QueryMind may have been updated since you opened it/),
    ).toBeInTheDocument()
  })

  it('reloads the page from its button', async () => {
    const user = userEvent.setup()
    renderApp('/explore')

    await user.click(await screen.findByRole('button', { name: 'Reload' }))

    expect(reloadPage).toHaveBeenCalledOnce()
  })

  it('also catches a page outside the shell', async () => {
    renderApp('/login')

    expect(
      await screen.findByRole('heading', { name: 'Something went wrong on this page' }),
    ).toBeInTheDocument()
    expect(screen.queryByRole('navigation', { name: 'Main' })).not.toBeInTheDocument()
  })
})
