import {
  Bell,
  Database,
  Gauge,
  LayoutGrid,
  Network,
  History,
  Search,
  SquarePen,
  type LucideIcon,
} from 'lucide-react'
import { LayoutGroup, m } from 'motion/react'
import { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react'
import { Link, Outlet, useLocation } from 'react-router'

import { useAuthStatus } from '@/api/session'
import { useInbox } from '@/api/watches'
import { UserMenu } from '@/auth/UserMenu'
import { CanvasProvider } from '@/canvas/CanvasProvider'
import { useNewConversation } from '@/canvas/useConversation'
import { Kbd } from '@/components/Kbd'
import { LogoMark } from '@/components/LogoMark'
import { OverlayLoading } from '@/components/OverlayLoading'
import { ThemeSwitcher } from '@/components/ThemeSwitcher'
import { Button } from '@/components/ui/button'
import { isPaletteShortcut, MODIFIER } from '@/lib/keys'
import { cn } from '@/lib/utils'
import { spring } from '@/motion'

import { ApiStatus } from './ApiStatus'
import { DatabaseSwitcher } from './DatabaseSwitcher'
import { HistoryRail } from './HistoryRail'
import { SkipLink } from './SkipLink'
import { DEMO_NAME, explorerPath, useDatabase } from './useDatabase'
import { useDeleteWithUndo, type DeleteWithUndo } from './useDeleteWithUndo'
import { useFocusOnRouteChange } from './useFocusOnRouteChange'
import { useWorkspaceChange } from './useWorkspaceChange'

type NavItem = { to: string; label: string; Icon: LucideIcon; matches: (path: string) => boolean }

const NAV_ITEMS: NavItem[] = [
  // A conversation (/c/…) is still the canvas.
  { to: '/', label: 'Canvas', Icon: LayoutGrid, matches: (p) => p === '/' || p.startsWith('/c/') },
  { to: '/explore', label: 'Explore', Icon: Network, matches: (p) => p.startsWith('/explore') },
  { to: '/evals', label: 'Evals', Icon: Gauge, matches: (p) => p.startsWith('/evals') },
]

// Only phones open it, so only they download it (and the dialog code it needs).
const HistorySheet = lazy(() =>
  import('./HistorySheet').then(({ HistorySheet }) => ({ default: HistorySheet })),
)

// Loaded the first time it opens: most visits never use it.
const CommandPalette = lazy(() => import('./CommandPalette'))

/** The frame around every page: top bar, left rail, and the page itself in <main>. */
export function AppShell() {
  // A new generation when the session moves to another workspace (U7.1d): the canvas starts over.
  const generation = useWorkspaceChange()
  return (
    // Above the routes, so the conversations survive `/` → `/c/<id>` and a visit to Explore; and
    // above the top bar, for its "New conversation" button. Keyed by workspace generation: one
    // workspace's conversations never show in another.
    <CanvasProvider key={generation}>
      <Frame />
    </CanvasProvider>
  )
}

function Frame() {
  const main = useRef<HTMLElement>(null)
  useFocusOnRouteChange(main)
  // Here, because this stays mounted: a delete waiting out its Undo must survive the phone's sheet
  // closing, and the palette must not list a conversation that is about to go.
  const deletes = useDeleteWithUndo()
  // Logged out, only the public pages (the evals lab) are reachable: no history, search or new
  // conversation, which all need a login. While the page-load check runs, show them (no flicker).
  const loggedIn = useAuthStatus() !== 'out'
  const palette = usePalette(loggedIn)

  return (
    <>
      <div className="flex min-h-dvh flex-col">
        <SkipLink target={main} />

        {/* Signal Lab's command bar (U8.2): graphite with a hairline, the mark, then the controls.
            On a phone: two short rows (logo and the two actions; status and theme), with the
            buttons' words kept for screen readers only. From 640 px: the words come back. */}
        <header className="flex flex-wrap items-center gap-x-4 gap-y-1 border-b bg-bg px-4 py-2 sm:gap-y-2">
          <Link
            to="/"
            className="flex min-h-11 items-center gap-2.5 rounded-lg font-heading text-[1.0625rem] font-semibold tracking-tight"
          >
            <LogoMark />
            QueryMind
          </Link>
          {/* Which database (U7.1b). Not on a phone: there it's at the top of the page. Logged
              out, only the demo's name, as before. */}
          {loggedIn ? (
            <DatabaseSwitcher place="bar" />
          ) : (
            <span className="hidden items-center gap-1.5 text-sm text-fg-muted sm:flex">
              <Database aria-hidden="true" className="size-4" />
              {DEMO_NAME}
            </span>
          )}
          <div className="ml-auto flex flex-wrap items-center gap-2 sm:gap-4">
            {loggedIn && (
              // Looks like a search field (a pill with the shortcut at its end) but is a button: the
              // palette is where the typing happens.
              <Button
                type="button"
                variant="outline"
                aria-haspopup="dialog"
                aria-keyshortcuts="Control+K Meta+K"
                className="border-border bg-muted text-fg-muted hover:text-fg pointer-coarse:min-w-11 sm:w-44 sm:justify-start lg:w-56"
                onClick={(event) => palette.show(event.currentTarget)}
              >
                <Search aria-hidden="true" />
                <span className="sr-only sm:not-sr-only">Search</span>
                {/* Not read out: aria-keyshortcuts says it. Hidden on phones, which have no Ctrl key. */}
                <span aria-hidden="true" className="hidden sm:ml-auto sm:inline">
                  <Kbd>{`${MODIFIER} K`}</Kbd>
                </span>
              </Button>
            )}
            {loggedIn && <NewConversationButton />}
            <UserMenu />
          </div>
          <div className="flex w-full flex-wrap items-center justify-between gap-x-4 gap-y-2 sm:w-auto">
            <ApiStatus />
            <ThemeSwitcher compact />
          </div>
        </header>

        <div className="flex flex-1 flex-col md:flex-row">
          <NavRail deletes={deletes} loggedIn={loggedIn} />
          {/* tabIndex -1: focusable by code (route change, skip link) but not a Tab stop itself.
              min-w-0: a flex item won't shrink below its content's width by default, so one wide
              table pushed the whole page sideways beside the rail (768 and 1024 px). */}
          <main
            id="main"
            ref={main}
            tabIndex={-1}
            className="canvas-grid min-w-0 flex-1 outline-none"
          >
            <Outlet />
          </main>
        </div>
      </div>

      {palette.loaded && (
        <Suspense fallback={<OverlayLoading />}>
          <CommandPalette
            open={palette.open}
            onOpenChange={palette.setOpen}
            opener={palette.opener}
            hidden={deletes.hidden}
          />
        </Suspense>
      )}
    </>
  )
}

function NewConversationButton() {
  const newConversation = useNewConversation()
  return (
    <Button
      type="button"
      variant="outline"
      className="pointer-coarse:min-w-11"
      onClick={newConversation}
    >
      <SquarePen aria-hidden="true" />
      {/* A phone shows "New"; the name stays "New conversation", which starts with what is seen
          (so voice control's "click New" works). */}
      <span aria-hidden="true" className="sm:hidden">
        New
      </span>
      <span className="sr-only sm:not-sr-only">New conversation</span>
    </Button>
  )
}

/** Ctrl+K / ⌘K anywhere opens the palette (and closes it again); `show` is for the button.
 * Off (no shortcut) when logged out: the palette lists conversations. */
function usePalette(enabled: boolean) {
  const [open, setOpenState] = useState(false)
  const [loaded, setLoaded] = useState(false)
  const opener = useRef<HTMLElement | null>(null)
  // The same as `open`, for the key listener, which is added once and would see an old `open`.
  const isOpen = useRef(false)

  const setOpen = useCallback((next: boolean) => {
    isOpen.current = next
    setOpenState(next)
  }, [])
  const show = useCallback(
    (from: Element | null) => {
      opener.current = from instanceof HTMLElement ? from : null
      setLoaded(true)
      setOpen(true)
    },
    [setOpen],
  )

  useEffect(() => {
    if (!enabled) return
    function onKeyDown(event: KeyboardEvent) {
      if (!isPaletteShortcut(event)) return
      // Not the browser's own Ctrl+K (its search box): this page has a use for it.
      event.preventDefault()
      if (isOpen.current) setOpen(false)
      else show(document.activeElement)
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [enabled, setOpen, show])

  return { open, loaded, opener, setOpen, show }
}

/**
 * Alerts (U7.8), logged in only: its link with how many inbox items are unread, asked again every
 * minute. The link's name is its visible text plus a word for screen readers ("Alerts 2 unread"):
 * no aria-label, because the name must contain what is seen ("Alerts 2"; axe's
 * label-content-name-mismatch), so voice control's "click Alerts 2" works too.
 */
function AlertsLink({ current }: { current: boolean }) {
  const unread = useInbox().data?.unread ?? 0
  return (
    <li>
      <Link
        to="/alerts"
        aria-current={current ? 'page' : undefined}
        className={cn(
          'relative flex min-h-11 min-w-11 items-center justify-center gap-2 rounded-lg px-2 text-sm transition-colors sm:justify-start sm:px-3',
          current ? 'font-medium text-fg' : 'text-fg-muted hover:bg-muted hover:text-fg',
        )}
      >
        {current && <NavIndicator />}
        <Bell aria-hidden="true" className={cn('relative size-4', current && 'text-signal')} />
        {/* On a phone the menu is one row (375 px fits Canvas, Explore, Evals and two icons): the
            bell with the count on its corner, the word for screen readers, as the top bar's
            buttons do. From 640 px the word comes back and the count sits at the end. */}
        <span className="relative sr-only sm:not-sr-only">Alerts</span>
        {unread > 0 && (
          <>
            {/* Real spaces between the parts (a space inside an sr-only span is trimmed). */}{' '}
            <span className="absolute top-1 right-0.5 rounded-full bg-signal px-1 text-[0.6875rem] leading-4 font-semibold text-on-signal tabular-nums sm:relative sm:top-auto sm:right-auto sm:ml-auto sm:px-1.5 sm:text-xs">
              {unread}
            </span>{' '}
            <span className="sr-only">unread</span>
          </>
        )}
      </Link>
    </li>
  )
}

/** The left rail (a row on phones): the three areas and Alerts, then the history (logged in only). */
function NavRail({ deletes, loggedIn }: { deletes: DeleteWithUndo; loggedIn: boolean }) {
  const { pathname } = useLocation()
  // Explore opens on the current database (U7.1b).
  const database = useDatabase().id
  const [sheetOpen, setSheetOpen] = useState(false)
  const [sheetLoaded, setSheetLoaded] = useState(false)
  const historyButton = useRef<HTMLButtonElement>(null)

  return (
    <nav aria-label="Main" className="border-b bg-bg md:w-58 md:shrink-0 md:border-r md:border-b-0">
      {/* One LayoutGroup: the indicator slides from the old page's link to the new one. */}
      <LayoutGroup id="nav">
        <ul className="flex flex-wrap gap-0.5 p-2 sm:gap-1 md:flex-col md:flex-nowrap">
          {NAV_ITEMS.map(({ to, label, Icon, matches }) => {
            const current = matches(pathname)
            return (
              <li key={to}>
                <Link
                  to={to === '/explore' ? explorerPath(to, database) : to}
                  // Tells screen readers which page this is; the look follows it (not colour alone:
                  // weight and the indicator too).
                  aria-current={current ? 'page' : undefined}
                  className={cn(
                    'relative flex min-h-11 items-center gap-2 rounded-lg px-2 text-sm transition-colors sm:px-3',
                    current ? 'font-medium text-fg' : 'text-fg-muted hover:bg-muted hover:text-fg',
                  )}
                >
                  {current && <NavIndicator />}
                  <Icon
                    aria-hidden="true"
                    className={cn('relative size-4', current && 'text-signal')}
                  />
                  <span className="relative">{label}</span>
                </Link>
              </li>
            )
          })}
          {loggedIn && <AlertsLink current={pathname.startsWith('/alerts')} />}
          {loggedIn && (
            <li className="ml-auto md:hidden">
              <button
                ref={historyButton}
                type="button"
                aria-haspopup="dialog"
                onClick={() => {
                  setSheetLoaded(true)
                  setSheetOpen(true)
                }}
                className="flex min-h-11 min-w-11 items-center justify-center gap-2 rounded-lg px-2 text-sm sm:px-3 text-fg-muted transition-colors hover:bg-muted hover:text-fg"
              >
                <History aria-hidden="true" className="size-4" />
                {/* Icon only below 640 px (the word for screen readers), so the row fits. */}
                <span className="sr-only sm:not-sr-only">History</span>
              </button>
            </li>
          )}
        </ul>
      </LayoutGroup>

      {loggedIn && (
        <section aria-labelledby="history-heading" className="hidden border-t px-3 py-3 md:block">
          <h2 id="history-heading" className="label-mono px-2">
            History
          </h2>
          <HistoryRail deletes={deletes} />
        </section>
      )}

      {sheetLoaded && (
        <Suspense fallback={<OverlayLoading />}>
          <HistorySheet
            open={sheetOpen}
            onOpenChange={setSheetOpen}
            deletes={deletes}
            opener={historyButton}
          />
        </Suspense>
      )}

      {import.meta.env.DEV && (
        <p className="hidden px-5 pb-3 md:block">
          <Link to="/styleguide" className="text-sm text-info underline underline-offset-4">
            Style guide (dev)
          </Link>
        </p>
      )}
    </nav>
  )
}

/**
 * The current page's mark in the rail: a raised pill with a lime edge. Motion's `layoutId` makes it
 * slide from the old link to the new one (U8.2); under reduced motion it simply appears there.
 */
function NavIndicator() {
  return (
    <m.span
      aria-hidden="true"
      layoutId="nav-indicator"
      transition={spring.snappy}
      className="absolute inset-0 rounded-lg border border-border bg-muted"
    >
      <span className="absolute top-2.5 bottom-2.5 left-0 hidden w-0.5 rounded-full bg-signal md:block" />
    </m.span>
  )
}
