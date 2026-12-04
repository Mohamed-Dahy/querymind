import { useQueryClient } from '@tanstack/react-query'
import { Loader2, ThumbsDown, ThumbsUp } from 'lucide-react'
import { useId, useState, type FormEvent } from 'react'

import { asApiError, type ApiError } from '@/api/client'
import {
  RATINGS_KEY,
  rateTurn,
  unrateTurn,
  useMyRatings,
  type MyRating,
  type Rating,
} from '@/api/feedback'
import { FIELD } from '@/components/field'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'
import { FormError } from '@/settings/FormError'

const COMMENT_MAX = 500

type FeedbackButtonsProps = {
  conversationId: string
  /** The answer's saved turn number, or undefined when it wasn't saved (history off). */
  turn: number | undefined
  /** For aria-describedby: which question these buttons are for. */
  cellId: string
}

/**
 * "Good answer" and "Wrong answer" at the foot of an answer (U7.9b, PLAN 9.5): two toggles, so a
 * second click takes the rating back. After a 👎, an optional "What was wrong?" note. An admin
 * reviews them in Settings → Feedback; a good one can become an example the agent learns from.
 * Nothing when the answer has no saved turn: a rating is about a saved one. Never on the landing
 * page, which renders answers without this slot.
 */
export function FeedbackButtons({ turn, ...props }: FeedbackButtonsProps) {
  if (turn === undefined) return null
  return <Thumbs turn={turn} {...props} />
}

function Thumbs({ conversationId, turn, cellId }: FeedbackButtonsProps & { turn: number }) {
  const queryClient = useQueryClient()
  const ratings = useMyRatings(conversationId)
  const current = ratings.data?.get(turn)?.rating
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<ApiError | null>(null)
  const [message, setMessage] = useState('')
  const [noteOpen, setNoteOpen] = useState(false)
  const [note, setNote] = useState('')
  const ids = { note: useId(), error: useId(), hint: useId() }

  /** The conversation's ratings as the server now has them (null = this one taken back). */
  function remember(saved: MyRating | null) {
    queryClient.setQueryData<MyRating[]>([...RATINGS_KEY, conversationId], (old = []) => [
      ...old.filter((one) => one.n !== turn),
      ...(saved ? [saved] : []),
    ])
  }

  async function send(action: () => Promise<MyRating | null>, done: string) {
    // Not `disabled` while it runs: that would drop the keyboard focus from the button.
    if (busy) return
    setBusy(true)
    setError(null)
    try {
      remember(await action())
      setMessage(done)
    } catch (caught) {
      setError(asApiError(caught))
    } finally {
      setBusy(false)
    }
  }

  function choose(rating: Rating) {
    if (current === rating) {
      void send(async () => {
        await unrateTurn(conversationId, turn)
        setNoteOpen(false)
        return null
      }, 'Rating taken back.')
      return
    }
    void send(
      async () => {
        const saved = await rateTurn(conversationId, turn, rating)
        setNote('')
        setNoteOpen(rating === -1)
        return saved
      },
      rating === 1
        ? 'Thanks: marked as a good answer.'
        : 'Marked as wrong. You can say what was wrong below.',
    )
  }

  function sendNote(event: FormEvent) {
    event.preventDefault()
    const comment = note.trim()
    void send(async () => {
      const saved = await rateTurn(conversationId, turn, -1, comment || null)
      setNoteOpen(false)
      return saved
    }, 'Thanks: your note was sent with the rating.')
  }

  return (
    <>
      <div role="group" aria-label="Rate this answer" className="flex flex-wrap gap-2">
        <Thumb
          label="Good answer"
          Icon={ThumbsUp}
          pressed={current === 1}
          tone="good"
          cellId={cellId}
          onClick={() => choose(1)}
        />
        <Thumb
          label="Wrong answer"
          Icon={ThumbsDown}
          pressed={current === -1}
          tone="wrong"
          cellId={cellId}
          onClick={() => choose(-1)}
        />
      </div>
      {/* Always there, so what a click did is heard; empty until the first one. */}
      <p aria-live="polite" className="sr-only">
        {message}
      </p>
      {error && (
        <div className="basis-full">
          <FormError id={ids.error} error={error} />
        </div>
      )}
      {noteOpen && current === -1 && (
        <form onSubmit={sendNote} className="basis-full space-y-2">
          <label htmlFor={ids.note} className="text-sm font-medium">
            What was wrong? <span className="font-normal text-fg-muted">(optional)</span>
          </label>
          <textarea
            id={ids.note}
            value={note}
            maxLength={COMMENT_MAX}
            rows={2}
            aria-describedby={ids.hint}
            onChange={(event) => setNote(event.target.value)}
            className={cn(FIELD, 'h-auto min-h-16 py-2 text-sm')}
          />
          <p id={ids.hint} className="text-xs text-fg-muted">
            An admin of this workspace reads it with the question and its SQL.
          </p>
          <div className="flex flex-wrap gap-2">
            <Button type="submit" variant="outline" aria-busy={busy}>
              {busy && (
                <Loader2 aria-hidden="true" className="animate-spin motion-reduce:animate-none" />
              )}
              Send note
            </Button>
            <Button type="button" variant="ghost" onClick={() => setNoteOpen(false)}>
              No note
            </Button>
          </div>
        </form>
      )}
    </>
  )
}

function Thumb({
  label,
  Icon,
  pressed,
  tone,
  cellId,
  onClick,
}: {
  label: string
  Icon: typeof ThumbsUp
  pressed: boolean
  tone: 'good' | 'wrong'
  cellId: string
  onClick: () => void
}) {
  return (
    <Button
      type="button"
      variant="outline"
      aria-pressed={pressed}
      aria-describedby={`${cellId}-question`}
      onClick={onClick}
      // Pressed: a filled icon and a coloured edge (not colour alone).
      className={cn(pressed && (tone === 'good' ? 'border-signal' : 'border-danger'))}
    >
      <Icon aria-hidden="true" className={cn(pressed && 'fill-current')} />
      {label}
    </Button>
  )
}
