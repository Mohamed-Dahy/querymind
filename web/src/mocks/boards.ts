/**
 * The fake API's board plan (7.3, POST /api/boards/plan): a fixed plan whose questions the fake
 * stream answers with its recorded replies (a bar chart, then follow-ups). Hand-written: no LLM.
 */
import type { BoardPlan } from '@/api/boards'

export const MOCK_BOARD: BoardPlan = {
  title: 'Sales overview',
  questions: [
    'What is the total sales amount per category?',
    'Total sales per month in 1997',
    'Top 10 customers by sales',
  ],
}
