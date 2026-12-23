import { http, HttpResponse } from 'msw'
import { afterEach, describe, expect, it } from 'vitest'

import { logOut } from './auth'
import { getSession, refreshSession, type TokenResponse } from './session'

import { AUTH_URL } from '@/mocks/handlers'
import { server } from '@/mocks/server'
import { mockUser } from '@/mocks/session'

// Audit QM-27: a refresh's reply could land after Log out and log the tab back in, and a logout
// that didn't reach the server was silent.

/** A promise the test resolves by hand: the fake API waits on it before answering. */
function gate() {
  let open = () => {}
  const opened = new Promise<void>((resolve) => {
    open = resolve
  })
  return { open, opened }
}

/** The order the fake API saw requests start in, by path. */
function requestOrder() {
  const order: string[] = []
  server.events.on('request:start', ({ request }) => {
    order.push(new URL(request.url).pathname)
  })
  return order
}

const RENEWED: TokenResponse = {
  access_token: 'renewed-token',
  token_type: 'bearer',
  expires_in: 900,
  user: mockUser,
}

afterEach(() => server.events.removeAllListeners())

describe('logOut', () => {
  it('waits for a refresh under way, so the session it brings is ended too', async () => {
    const refresh = gate()
    server.use(
      http.post(AUTH_URL.refresh, async () => {
        await refresh.opened
        return HttpResponse.json(RENEWED)
      }),
    )
    const order = requestOrder()

    const refreshing = refreshSession()
    const loggingOut = logOut()
    await new Promise((resolve) => setTimeout(resolve, 50))
    expect(order).toEqual([AUTH_URL.refresh]) // the logout waits

    refresh.open()
    await refreshing
    expect(await loggingOut).toBe(true)

    expect(order).toEqual([AUTH_URL.refresh, AUTH_URL.logout])
    expect(getSession()).toBeNull() // not logged back in by the refresh's reply
  })

  it('starts no refresh while it runs: one asked for meanwhile gets nothing', async () => {
    const logout = gate()
    server.use(
      http.post(AUTH_URL.logout, async () => {
        await logout.opened
        return new HttpResponse(null, { status: 204 })
      }),
    )
    const order = requestOrder()

    const loggingOut = logOut()
    expect(await refreshSession()).toBeNull()
    logout.open()
    expect(await loggingOut).toBe(true)

    expect(order).toEqual([AUTH_URL.logout])
    expect(getSession()).toBeNull()
  })

  it('says when the server could not end the session, and logs this tab out anyway', async () => {
    server.use(http.post(AUTH_URL.logout, () => HttpResponse.error()))

    expect(await logOut()).toBe(false)
    expect(getSession()).toBeNull()
  })

  it('says so for a server error too', async () => {
    server.use(
      http.post(AUTH_URL.logout, () =>
        HttpResponse.json({ error: 'internal_error', message: 'x' }, { status: 500 }),
      ),
    )

    expect(await logOut()).toBe(false)
  })

  it('lets refreshes run again afterwards', async () => {
    await logOut()
    server.use(http.post(AUTH_URL.refresh, () => HttpResponse.json(RENEWED)))

    expect(await refreshSession()).toMatchObject({ accessToken: 'renewed-token' })
  })
})
