import { screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import { PENDING_TOKEN_KEY } from '@/api/emailCheck'
import { resetAuth } from '@/api/session'
import { MOCK_LOGGED_OUT_KEY } from '@/mocks/session'
import { MOCK_CHECK_TOKEN } from '@/mocks/watches'
import { renderApp } from '@/test/render'

// The mock API checks any token that starts with "mock-" and refuses the others.

afterEach(() => sessionStorage.clear())

describe('VerifyEmailPage', () => {
  it('checks the address, and takes the token out of the address bar', async () => {
    const { router } = renderApp(`/verify-email#token=${MOCK_CHECK_TOKEN}`)

    expect(await screen.findByText(/is checked\. Watches that ask for it/)).toBeInTheDocument()
    expect(router.state.location.hash).toBe('')
    expect(sessionStorage.getItem(PENDING_TOKEN_KEY)).toBeNull() // used: gone from the tab too
  })

  it('says why a link doesn’t work, and where to get a new one', async () => {
    renderApp('/verify-email#token=not-a-real-token-0123456789')

    expect(await screen.findByRole('alert')).toHaveTextContent("That link doesn't work.")
    expect(screen.getByRole('link', { name: 'Alerts page' })).toHaveAttribute('href', '/alerts')
  })

  it('without a token, says it needs the link from the email', async () => {
    renderApp('/verify-email')

    expect(await screen.findByText(/needs the link from the email/)).toBeInTheDocument()
  })

  it('logged out: keeps the token in this tab while sending you to log in', async () => {
    resetAuth()
    localStorage.setItem(MOCK_LOGGED_OUT_KEY, '1')
    const { router } = renderApp(`/verify-email#token=${MOCK_CHECK_TOKEN}`)

    expect(await screen.findByRole('heading', { level: 1, name: 'Log in' })).toBeVisible()
    await waitFor(() => expect(router.state.location.search).toBe('?next=%2Fverify-email'))
    expect(sessionStorage.getItem(PENDING_TOKEN_KEY)).toBe(MOCK_CHECK_TOKEN)
  })
})
