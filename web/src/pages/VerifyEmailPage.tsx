import { CircleCheck, Loader2 } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { Link, Navigate, useLocation, useNavigate } from 'react-router'

import { asApiError } from '@/api/client'
import { PENDING_TOKEN_KEY, tokenFromHash, useConfirmEmail } from '@/api/emailCheck'
import { useAuthStatus } from '@/api/session'
import { PageSkeleton } from '@/components/PageSkeleton'
import { FormError } from '@/settings/FormError'

function readPending(): string | null {
  try {
    return sessionStorage.getItem(PENDING_TOKEN_KEY)
  } catch {
    return null
  }
}

function writePending(token: string | null) {
  try {
    if (token === null) sessionStorage.removeItem(PENDING_TOKEN_KEY)
    else sessionStorage.setItem(PENDING_TOKEN_KEY, token)
  } catch {
    // Private mode without storage: the link still works when opened logged in.
  }
}

/**
 * Where the email check link lands (8.3, U7.8b): `/verify-email#token=…`. The token is taken out
 * of the address bar at once (so it isn't left in the history), kept in this tab while its owner
 * logs in if they must (the login's redirect would drop the `#` part), then sent once.
 */
export default function VerifyEmailPage() {
  const status = useAuthStatus()
  const { hash, pathname } = useLocation()
  const navigate = useNavigate()
  // Read once: the hash first (a fresh click), kept in this tab at once (a login redirect may
  // follow in this very render); else the one kept while logging in.
  const [token] = useState(() => {
    const fresh = tokenFromHash(hash)
    if (fresh !== null) writePending(fresh)
    return fresh ?? readPending()
  })
  const confirm = useConfirmEmail()
  const sent = useRef(false)

  // Out of the address bar (and so out of the history).
  useEffect(() => {
    if (hash !== '') void navigate(pathname, { replace: true })
  }, [hash, pathname, navigate])

  // Logged in: send it once (StrictMode runs effects twice in development).
  useEffect(() => {
    if (status !== 'in' || token === null || sent.current) return
    sent.current = true
    confirm.mutate(token, { onSettled: () => writePending(null) })
  }, [status, token, confirm])

  if (status === 'checking') return <PageSkeleton />
  if (status === 'out') return <Navigate to="/login?next=%2Fverify-email" replace />

  return (
    <div className="mx-auto max-w-xl px-4 py-10">
      <p aria-hidden="true" className="label-mono">
        ALERTS · EMAIL
      </p>
      <h1 className="mt-1 text-3xl font-semibold tracking-tight">Email check</h1>
      <div className="mt-6 space-y-4">
        {token === null ? (
          <p>
            This page needs the link from the email we sent. Ask for a new one on the <AlertsLink />
            .
          </p>
        ) : confirm.isSuccess ? (
          <>
            <p role="status" className="flex items-start gap-2">
              <CircleCheck aria-hidden="true" className="mt-0.5 size-5 shrink-0 text-signal" />
              <span>
                <span className="font-medium">{confirm.data.email}</span> is checked. Watches that
                ask for it now also email you.
              </span>
            </p>
            <p>
              Back to your <AlertsLink />.
            </p>
          </>
        ) : confirm.isError ? (
          <>
            <FormError error={asApiError(confirm.error)} />
            <p>
              Ask for a new link on the <AlertsLink />.
            </p>
          </>
        ) : (
          <p role="status" className="flex items-center gap-2 text-fg-muted">
            <Loader2
              aria-hidden="true"
              className="size-4 animate-spin motion-reduce:animate-none"
            />
            Checking your link…
          </p>
        )}
      </div>
    </div>
  )
}

function AlertsLink() {
  return (
    <Link to="/alerts" className="text-info underline underline-offset-4">
      Alerts page
    </Link>
  )
}
