import { useMutation } from '@tanstack/react-query'
import {
  BellRing,
  CalendarClock,
  CheckCheck,
  FileText,
  Mail,
  MailCheck,
  PauseCircle,
  Play,
  RotateCw,
  Trash2,
  TriangleAlert,
  type LucideIcon,
} from 'lucide-react'
import { useState } from 'react'
import { toast } from 'sonner'

import { ApiError, asApiError } from '@/api/client'
import { useEmailStatus, useSendCheckLink } from '@/api/emailCheck'
import { errorTitle } from '@/api/errors'
import {
  deleteWatch,
  markRead,
  resumeWatch,
  runWatch,
  scheduleInWords,
  useInbox,
  useRefreshAlerts,
  useWatches,
  type InboxItem,
  type Watch,
} from '@/api/watches'
import { ChannelBar } from '@/components/Instrument'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { FormError } from '@/settings/FormError'

// Each kind with its own icon and words: colour is never the only signal.
const ITEM_KINDS: Record<InboxItem['kind'], { Icon: LucideIcon; word: string; colour: string }> = {
  anomaly: { Icon: BellRing, word: 'Unusual value', colour: 'text-warn' },
  report: { Icon: FileText, word: 'Report', colour: 'text-info' },
  paused: { Icon: PauseCircle, word: 'Paused', colour: 'text-danger' },
}

function when(iso: string) {
  return new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(
    new Date(iso),
  )
}

function showFailure(error: unknown) {
  toast.error(errorTitle(error instanceof ApiError ? error.code : 'unexpected'))
}

/**
 * Alerts (U7.8): what the watches found (the inbox), then the watches themselves. A watch is made on
 * an answer ("Watch for unusual values", "Schedule a report"); here it is run, resumed or removed.
 */
export default function AlertsPage() {
  return (
    <div className="mx-auto max-w-4xl px-4 py-10">
      <p aria-hidden="true" className="label-mono">
        WATCHES · INBOX
      </p>
      <h1 className="mt-1 text-3xl font-semibold tracking-tight">Alerts</h1>
      <p className="mt-2 text-fg-muted">
        Answers you asked QueryMind to keep an eye on. Their SQL runs again on a schedule, as you,
        with no AI involved.
      </p>
      <div className="mt-8 space-y-8">
        <Inbox />
        <Watches />
        <EmailPanel />
      </div>
    </div>
  )
}

function Inbox() {
  const inbox = useInbox()
  const refresh = useRefreshAlerts()
  const read = useMutation({ mutationFn: markRead, onSuccess: refresh, onError: showFailure })
  const unread = inbox.data?.unread ?? 0

  return (
    <section aria-labelledby="inbox-heading" className="rounded-cell border bg-surface">
      <ChannelBar
        live={unread > 0}
        label={
          <span id="inbox-heading" role="heading" aria-level={2}>
            Inbox
          </span>
        }
        className="rounded-t-cell"
      >
        <div className="flex items-center gap-3">
          <span className="text-sm text-fg-muted" aria-live="polite">
            {unread === 0 ? 'All read' : `${unread} unread`}
          </span>
          {unread > 0 && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => {
                if (!read.isPending) read.mutate(null)
              }}
            >
              <CheckCheck aria-hidden="true" />
              Mark all read
            </Button>
          )}
        </div>
      </ChannelBar>
      <div className="p-4">
        {inbox.isPending ? (
          <Skeleton className="h-20 w-full motion-reduce:animate-none" />
        ) : inbox.isError ? (
          <LoadError error={inbox.error} />
        ) : inbox.data.items.length === 0 ? (
          <p className="text-sm text-fg-muted">
            Nothing yet. When a watch finds an unusual value, or a report runs, it shows here.
          </p>
        ) : (
          <ul className="divide-y">
            {inbox.data.items.map((item) => (
              <InboxRow
                key={item.id}
                item={item}
                onRead={() => {
                  if (!read.isPending) read.mutate(item.id)
                }}
              />
            ))}
          </ul>
        )}
      </div>
    </section>
  )
}

function InboxRow({ item, onRead }: { item: InboxItem; onRead: () => void }) {
  const { Icon, word, colour } = ITEM_KINDS[item.kind]
  const unread = item.read_at === null
  return (
    <li className="flex items-start gap-3 py-3 first:pt-0 last:pb-0">
      <Icon aria-hidden="true" className={`mt-0.5 size-4 shrink-0 ${colour}`} />
      <div className="min-w-0 flex-1">
        <p className="flex flex-wrap items-center gap-x-2 gap-y-1">
          <span className={unread ? 'font-semibold' : 'font-medium text-fg-muted'}>
            {item.title}
          </span>
          {/* Words, not only a dot or bold text: "New" is read out and seen. */}
          {unread && <Badge>New</Badge>}
          <span className="label-mono">{word}</span>
        </p>
        <p className="mt-1 text-sm break-words">{item.body}</p>
        <p className="mt-1 text-xs text-fg-muted">{when(item.created_at)}</p>
      </div>
      {unread && (
        <Button type="button" variant="ghost" size="sm" onClick={onRead}>
          Mark read
          <span className="sr-only">: {item.title}</span>
        </Button>
      )}
    </li>
  )
}

function Watches() {
  const watches = useWatches()
  return (
    <section aria-labelledby="watches-heading" className="rounded-cell border bg-surface">
      <ChannelBar
        label={
          <span id="watches-heading" role="heading" aria-level={2}>
            Your watches
          </span>
        }
        className="rounded-t-cell"
      >
        {watches.data && <span className="text-sm text-fg-muted">{watches.data.length} of 10</span>}
      </ChannelBar>
      <div className="p-4">
        {watches.isPending ? (
          <Skeleton className="h-20 w-full motion-reduce:animate-none" />
        ) : watches.isError ? (
          <LoadError error={watches.error} />
        ) : watches.data.length === 0 ? (
          <p className="text-sm text-fg-muted">
            No watches yet. On an answer, choose <strong>Watch for unusual values</strong> (a line
            over time) or <strong>Schedule a report</strong>.
          </p>
        ) : (
          <ul className="divide-y">
            {watches.data.map((watch) => (
              <WatchRow key={watch.id} watch={watch} />
            ))}
          </ul>
        )}
      </div>
    </section>
  )
}

function WatchRow({ watch }: { watch: Watch }) {
  const refresh = useRefreshAlerts()
  const [confirming, setConfirming] = useState(false)
  const run = useMutation({
    mutationFn: () => runWatch(watch.id),
    onSuccess: async (ran) => {
      await refresh()
      toast(`${ran.name} ran.`, { description: ran.last_status ?? undefined })
    },
    onError: showFailure,
  })
  const resume = useMutation({
    mutationFn: () => resumeWatch(watch.id),
    onSuccess: refresh,
    onError: showFailure,
  })
  const remove = useMutation({
    mutationFn: () => deleteWatch(watch.id),
    onSuccess: async () => {
      await refresh()
      toast(`${watch.name} deleted.`)
    },
    onError: showFailure,
  })
  const Icon = watch.kind === 'alert' ? BellRing : CalendarClock
  const busy = run.isPending || resume.isPending || remove.isPending

  return (
    <li className="py-3 first:pt-0 last:pb-0" aria-busy={busy}>
      <div className="flex items-start gap-3">
        <Icon aria-hidden="true" className="mt-0.5 size-4 shrink-0 text-fg-muted" />
        <div className="min-w-0 flex-1">
          <p className="flex flex-wrap items-center gap-x-2">
            <span className="font-medium">{watch.name}</span>
            <span className="label-mono">{watch.kind === 'alert' ? 'Alert' : 'Report'}</span>
          </p>
          <p className="mt-1 text-sm text-fg-muted">
            {scheduleInWords(watch.schedule)} ({watch.schedule.timezone})
            {watch.last_run_at ? ` · last run ${when(watch.last_run_at)}` : ' · not run yet'}
          </p>
          {watch.paused_reason ? (
            <p className="mt-1 flex items-start gap-1.5 text-sm">
              <PauseCircle aria-hidden="true" className="mt-0.5 size-4 shrink-0 text-danger" />
              {watch.paused_reason}
            </p>
          ) : (
            watch.last_status && <p className="mt-1 text-sm break-words">{watch.last_status}</p>
          )}
        </div>
      </div>
      <div className="mt-2 flex flex-wrap gap-2 pl-7">
        {confirming ? (
          <>
            <span className="self-center text-sm">Delete this watch and its inbox items?</span>
            <Button
              type="button"
              variant="destructive"
              size="sm"
              onClick={() => {
                if (!busy) remove.mutate()
              }}
            >
              <Trash2 aria-hidden="true" />
              Delete
            </Button>
            <Button type="button" variant="outline" size="sm" onClick={() => setConfirming(false)}>
              Keep it
            </Button>
          </>
        ) : (
          <>
            <Button
              type="button"
              variant="outline"
              size="sm"
              aria-disabled={busy || undefined}
              className="aria-disabled:opacity-50"
              onClick={() => {
                if (!busy) run.mutate()
              }}
            >
              <Play aria-hidden="true" />
              {run.isPending ? 'Running…' : 'Run now'}
              <span className="sr-only">: {watch.name}</span>
            </Button>
            {watch.paused_reason && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => {
                  if (!busy) resume.mutate()
                }}
              >
                <RotateCw aria-hidden="true" />
                Resume
                <span className="sr-only">: {watch.name}</span>
              </Button>
            )}
            <Button type="button" variant="ghost" size="sm" onClick={() => setConfirming(true)}>
              <Trash2 aria-hidden="true" />
              Delete
              <span className="sr-only">: {watch.name}</span>
            </Button>
          </>
        )}
      </div>
    </li>
  )
}

/**
 * Email (8.3): whether this server sends any, and whether the user's address is checked. Watches
 * email only a checked address; the check is a link sent to it.
 */
function EmailPanel() {
  const status = useEmailStatus()
  const send = useSendCheckLink()

  return (
    <section aria-labelledby="email-heading" className="rounded-cell border bg-surface">
      <ChannelBar
        label={
          <span id="email-heading" role="heading" aria-level={2}>
            Email
          </span>
        }
        className="rounded-t-cell"
      />
      <div className="space-y-3 p-4 text-sm">
        {status.isPending ? (
          <Skeleton className="h-10 w-full motion-reduce:animate-none" />
        ) : status.isError ? (
          <LoadError error={status.error} />
        ) : !status.data.email_on ? (
          <p className="text-fg-muted">
            This server doesn&apos;t send email, so everything stays in the inbox above.
          </p>
        ) : status.data.checked_at ? (
          <p className="flex items-start gap-2">
            <MailCheck aria-hidden="true" className="mt-0.5 size-4 shrink-0 text-signal" />
            <span>
              <span className="font-medium">{status.data.email}</span> is checked (
              {when(status.data.checked_at)}). Watches with <strong>Also email me</strong> send
              their findings there: the numbers only, never rows.
            </span>
          </p>
        ) : (
          <>
            <p>
              <span className="font-medium">{status.data.email}</span> isn&apos;t checked yet.
              Before QueryMind emails it, open the link we send there.
            </p>
            {send.isSuccess ? (
              <p role="status" className="flex items-start gap-2">
                <MailCheck aria-hidden="true" className="mt-0.5 size-4 shrink-0 text-signal" />
                Link sent to {status.data.email}. It works once, for 24 hours.
              </p>
            ) : (
              <Button
                type="button"
                variant="outline"
                aria-disabled={send.isPending || undefined}
                className="aria-disabled:opacity-50"
                onClick={() => {
                  if (!send.isPending) send.mutate()
                }}
              >
                <Mail aria-hidden="true" />
                {send.isPending ? 'Sending…' : 'Send me a link'}
              </Button>
            )}
            {send.isError && <FormError error={asApiError(send.error)} />}
          </>
        )}
      </div>
    </section>
  )
}

function LoadError({ error }: { error: Error }) {
  return (
    <p role="alert" className="flex items-start gap-1.5 text-sm text-danger">
      <TriangleAlert aria-hidden="true" className="mt-0.5 size-4 shrink-0" />
      {errorTitle(error instanceof ApiError ? error.code : 'unexpected')}
    </p>
  )
}
