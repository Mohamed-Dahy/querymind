import { QueryClientProvider } from '@tanstack/react-query'
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
// From react-router/dom, not react-router: only this one can use ReactDOM.flushSync, which a
// navigation with `flushSync: true` needs (New conversation, CanvasProvider).
import { RouterProvider } from 'react-router/dom'

import { createQueryClient } from './api/queryClient.ts'
import { Toaster } from './components/ui/sonner.tsx'
import './index.css'
import { listenForStaleChunks } from './lib/staleChunks.ts'
import { initTheme } from './lib/theme.ts'
import { MotionProvider } from './motion/MotionProvider.tsx'
import { createAppRouter } from './router.tsx'

// First, before anything lazy loads: a tab left open over a deploy reloads once when a file of the
// old build is gone (lib/staleChunks.ts, audit QM-24).
listenForStaleChunks()

const root = document.getElementById('root')
if (!root) {
  throw new Error('index.html has no #root element')
}

// Mock mode (`npm run dev:mock`): a service worker answers /api from the recorded fixtures, so the
// UI runs with no API, database or LLM. Started before the first render, so even the first health
// check is answered. In every other mode the bundler drops this import: MSW never ships.
if (import.meta.env.MODE === 'mock') {
  const { startMockApi } = await import('./mocks/browser.ts')
  await startMockApi()
}

initTheme()
const queryClient = createQueryClient()
// Every page has a URL (router.tsx); in dev the style guide is at /styleguide.
const router = createAppRouter()

// StrictMode runs effects twice in dev, to surface missing cleanups early.
createRoot(root).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      {/* One motion set-up for the whole app: lazy engine, shared timing, reduced motion (ADR 026) */}
      <MotionProvider>
        <RouterProvider router={router} />
      </MotionProvider>
      <Toaster />
    </QueryClientProvider>
  </StrictMode>,
)
