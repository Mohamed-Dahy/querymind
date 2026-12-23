import { useId, useState, type FormEvent, type RefObject } from 'react'
import { Link } from 'react-router'
import { toast } from 'sonner'

import { asApiError, type ApiError } from '@/api/client'
import { useEmailStatus } from '@/api/emailCheck'
import {
  browserTimeZone,
  hourLabel,
  scheduleInWords,
  useCreateWatch,
  WEEKDAYS,
  type Schedule,
  type WatchKind,
} from '@/api/watches'
import { FIELD } from '@/components/field'
import { SubmitButton } from '@/components/SubmitButton'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { FormError } from '@/settings/FormError'

const HOURS = Array.from({ length: 24 }, (_, hour) => hour)
const NAME_LENGTH = 100

const WORDS: Record<WatchKind, { title: string; description: string; save: string }> = {
  alert: {
    title: 'Watch for unusual values',
    description:
      "This answer's SQL runs again on a schedule, as you. When its newest point is far from the " +
      'usual, it lands in your Alerts. No AI is involved.',
    save: 'Start watching',
  },
  report: {
    title: 'Schedule a report',
    description:
      "This answer's SQL runs again on a schedule, as you, and its numbers land in your Alerts " +
      'each time. No AI is involved.',
    save: 'Schedule it',
  },
}

/**
 * Turn a saved answer into a watch (U7.8): a name, how often, and when. Only which answer is sent;
 * the server takes its question and SQL from the saved turn. Times are the browser's own zone.
 */
export function WatchDialog({
  open,
  onOpenChange,
  kind,
  conversationId,
  turn,
  question,
  opener,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  kind: WatchKind
  conversationId: string
  /** The answer's turn number in its conversation. */
  turn: number
  /** The answer's question: the name it starts with. */
  question: string
  /** Where focus goes back to when the dialog closes. */
  opener: RefObject<HTMLButtonElement | null>
}) {
  const ids = {
    name: useId(),
    every: useId(),
    weekday: useId(),
    hour: useId(),
    zone: useId(),
    email: useId(),
    emailHint: useId(),
    error: useId(),
  }
  const words = WORDS[kind]
  const timezone = browserTimeZone()
  const [name, setName] = useState(question.slice(0, NAME_LENGTH))
  const [schedule, setSchedule] = useState<Schedule>({
    every: kind === 'alert' ? 'day' : 'week',
    hour: 9,
    weekday: 0,
    timezone,
  })
  const [error, setError] = useState<ApiError | null>(null)
  const [retryAt, setRetryAt] = useState<number>()
  const create = useCreateWatch()
  const emailStatus = useEmailStatus().data
  const emailReady = emailStatus?.email_on === true && emailStatus.checked_at !== null
  const [emailMe, setEmailMe] = useState(false)

  function onSubmit(event: FormEvent) {
    event.preventDefault()
    if (create.isPending) return
    setError(null)
    create.mutate(
      {
        conversation_id: conversationId,
        n: turn,
        kind,
        name: name.trim(),
        schedule,
        // Only a checked address gets email (8.3); the server checks again at every run.
        email: emailMe && emailReady,
      },
      {
        onSuccess: (watch) => {
          onOpenChange(false)
          toast.success(`${watch.name}: ${scheduleInWords(watch.schedule).toLowerCase()}.`, {
            description: 'What it finds lands in your Alerts.',
            action: <Link to="/alerts">Open Alerts</Link>,
          })
        },
        onError: (caught) => {
          const failure = asApiError(caught)
          setError(failure)
          if (failure.retryAfterSeconds !== undefined) {
            setRetryAt(Date.now() + failure.retryAfterSeconds * 1000)
          }
        },
      },
    )
  }

  const timed = schedule.every !== 'hour'
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        className="sm:max-w-md"
        onCloseAutoFocus={(event) => {
          event.preventDefault()
          opener.current?.focus()
        }}
      >
        <form onSubmit={onSubmit} className="grid gap-4">
          <DialogHeader>
            <DialogTitle>{words.title}</DialogTitle>
            <DialogDescription>{words.description}</DialogDescription>
          </DialogHeader>

          <div>
            <label htmlFor={ids.name} className="text-sm font-medium">
              Name
            </label>
            <input
              id={ids.name}
              value={name}
              required
              maxLength={NAME_LENGTH}
              onChange={(event) => setName(event.target.value)}
              aria-invalid={name.trim() === '' || undefined}
              aria-describedby={error ? ids.error : undefined}
              className={FIELD}
            />
          </div>

          <div className="grid gap-4 sm:grid-cols-3">
            <div>
              <label htmlFor={ids.every} className="text-sm font-medium">
                How often
              </label>
              <select
                id={ids.every}
                value={schedule.every}
                onChange={(event) =>
                  setSchedule({ ...schedule, every: event.target.value as Schedule['every'] })
                }
                className={FIELD}
              >
                <option value="hour">Every hour</option>
                <option value="day">Every day</option>
                <option value="week">Every week</option>
              </select>
            </div>
            {schedule.every === 'week' && (
              <div>
                <label htmlFor={ids.weekday} className="text-sm font-medium">
                  Day
                </label>
                <select
                  id={ids.weekday}
                  value={schedule.weekday}
                  onChange={(event) =>
                    setSchedule({ ...schedule, weekday: Number(event.target.value) })
                  }
                  className={FIELD}
                >
                  {WEEKDAYS.map((day, index) => (
                    <option key={day} value={index}>
                      {day}
                    </option>
                  ))}
                </select>
              </div>
            )}
            {timed && (
              <div>
                <label htmlFor={ids.hour} className="text-sm font-medium">
                  Time
                </label>
                <select
                  id={ids.hour}
                  value={schedule.hour}
                  onChange={(event) =>
                    setSchedule({ ...schedule, hour: Number(event.target.value) })
                  }
                  className={`${FIELD} tabular-nums`}
                >
                  {HOURS.map((hour) => (
                    <option key={hour} value={hour}>
                      {hourLabel(hour)}
                    </option>
                  ))}
                </select>
              </div>
            )}
          </div>

          <p id={ids.zone} className="text-sm text-fg-muted">
            {scheduleInWords(schedule)}
            {timed && (
              <>
                , in <span className="font-mono text-fg">{timezone}</span> (this browser&apos;s time
                zone)
              </>
            )}
            .
          </p>

          {/* Only when this server sends email at all (8.3). */}
          {emailStatus?.email_on && (
            <div>
              <div className="flex items-center gap-2">
                <input
                  id={ids.email}
                  type="checkbox"
                  checked={emailMe && emailReady}
                  disabled={!emailReady}
                  aria-describedby={ids.emailHint}
                  onChange={(event) => setEmailMe(event.target.checked)}
                  className="size-4 accent-signal disabled:opacity-50"
                />
                <label htmlFor={ids.email} className="text-sm font-medium">
                  Also email me
                </label>
              </div>
              <p id={ids.emailHint} className="mt-1 text-xs text-fg-muted">
                {emailReady ? (
                  <>To {emailStatus.email}: the numbers only, never rows.</>
                ) : (
                  <>
                    {emailStatus.email} isn&apos;t checked yet: check it on the{' '}
                    <Link to="/alerts" className="text-info underline underline-offset-4">
                      Alerts page
                    </Link>{' '}
                    first.
                  </>
                )}
              </p>
            </div>
          )}

          {error && <FormError id={ids.error} error={error} />}

          <DialogFooter>
            <SubmitButton
              label={words.save}
              busyLabel="Checking the answer…"
              busy={create.isPending}
              retryAt={retryAt}
            />
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
