import { lazy, Suspense, type ReactNode } from 'react'

import { PageSkeleton } from '@/components/PageSkeleton'
import { Skeleton } from '@/components/ui/skeleton'

// Their own download: most visits are to the canvas, and these pages have a lot of their own.
const ExplorePage = lazy(() => import('./ExplorePage'))
const TablePage = lazy(() => import('@/explorer/TablePage'))
const GlossaryPage = lazy(() => import('@/explorer/GlossaryPage'))
const EvalsPage = lazy(() => import('./EvalsPage'))
const AblationsPage = lazy(() => import('@/evals/AblationsPage'))
const ModelsPage = lazy(() => import('@/evals/ModelsPage'))
const QuestionsPage = lazy(() => import('@/evals/QuestionsPage'))
const QuestionPage = lazy(() => import('@/evals/QuestionPage'))
const SettingsLayout = lazy(() => import('@/settings/SettingsLayout'))
const KeySettings = lazy(() => import('@/settings/KeySettings'))
const DatabasesSettings = lazy(() => import('@/settings/DatabasesSettings'))
const DictionaryReview = lazy(() => import('@/settings/DictionaryReview'))
const MembersSettings = lazy(() => import('@/settings/MembersSettings'))
const PermissionsSettings = lazy(() => import('@/settings/PermissionsSettings'))
const AuditSettings = lazy(() => import('@/settings/AuditSettings'))
const FeedbackSettings = lazy(() => import('@/settings/FeedbackSettings'))
const AlertsPage = lazy(() => import('./AlertsPage'))
const VerifyEmailPage = lazy(() => import('./VerifyEmailPage'))
// The public front page (U8.4): visitors only, so the app's users never download it.
const LandingPage = lazy(() => import('@/landing/LandingPage'))

/** While a page's code downloads, the page's shape shows, not an empty screen. */
function Page({ children }: { children: ReactNode }) {
  return <Suspense fallback={<PageSkeleton />}>{children}</Suspense>
}

export function LazyLandingPage() {
  return (
    <Page>
      <LandingPage />
    </Page>
  )
}

export function LazyAlertsPage() {
  return (
    <Page>
      <AlertsPage />
    </Page>
  )
}

export function LazyVerifyEmailPage() {
  return (
    <Page>
      <VerifyEmailPage />
    </Page>
  )
}

export function LazyExplorePage() {
  return (
    <Page>
      <ExplorePage />
    </Page>
  )
}

export function LazyTablePage() {
  return (
    <Page>
      <TablePage />
    </Page>
  )
}

export function LazyEvalsPage() {
  return (
    <Page>
      <EvalsPage />
    </Page>
  )
}

export function LazyAblationsPage() {
  return (
    <Page>
      <AblationsPage />
    </Page>
  )
}

export function LazyModelsPage() {
  return (
    <Page>
      <ModelsPage />
    </Page>
  )
}

export function LazyQuestionsPage() {
  return (
    <Page>
      <QuestionsPage />
    </Page>
  )
}

export function LazyQuestionPage() {
  return (
    <Page>
      <QuestionPage />
    </Page>
  )
}

export function LazyGlossaryPage() {
  return (
    <Page>
      <GlossaryPage />
    </Page>
  )
}

export function LazySettingsLayout() {
  return (
    <Page>
      <SettingsLayout />
    </Page>
  )
}

/** A tab's own code loads inside the Settings frame: the heading and side list stay on screen. */
export function LazyKeySettings() {
  return (
    <Suspense fallback={<TabSkeleton />}>
      <KeySettings />
    </Suspense>
  )
}

export function LazyDatabasesSettings() {
  return (
    <Suspense fallback={<TabSkeleton />}>
      <DatabasesSettings />
    </Suspense>
  )
}

export function LazyDictionaryReview() {
  return (
    <Suspense fallback={<TabSkeleton />}>
      <DictionaryReview />
    </Suspense>
  )
}

export function LazyMembersSettings() {
  return (
    <Suspense fallback={<TabSkeleton />}>
      <MembersSettings />
    </Suspense>
  )
}

export function LazyPermissionsSettings() {
  return (
    <Suspense fallback={<TabSkeleton />}>
      <PermissionsSettings />
    </Suspense>
  )
}

export function LazyAuditSettings() {
  return (
    <Suspense fallback={<TabSkeleton />}>
      <AuditSettings />
    </Suspense>
  )
}

export function LazyFeedbackSettings() {
  return (
    <Suspense fallback={<TabSkeleton />}>
      <FeedbackSettings />
    </Suspense>
  )
}

function TabSkeleton() {
  return <Skeleton aria-hidden="true" className="h-64 w-full motion-reduce:animate-none" />
}
