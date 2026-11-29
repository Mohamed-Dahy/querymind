/**
 * The fake API's "Why did it change?" reply (7.2, POST /api/ask/change/stream): hand-written, in
 * the shape the real API sends (insights/change.py), so mock mode and the tests can show the
 * breakdown without an LLM. The numbers are made up but add up: total 2,000 → 1,000, and by
 * country USA alone lost 700 of it.
 */
import type { AskResponse } from '@/api/client'
import type { ChangeAskRequest } from '@/api/stream'

import { answer } from './fixtures'

const ROWS: [string, string, number, number][] = [
  ['country', 'USA', 1000, 300],
  ['country', 'Germany', 500, 300],
  ['country', 'France', 500, 400],
  ['category', 'Beverages', 700, 300],
  ['category', 'Dairy Products', 800, 500],
  ['category', 'Grains/Cereals', 500, 200],
]

export function changeAnswer(request: ChangeAskRequest): AskResponse {
  const { measure, before, after } = request.change
  const sentence =
    `${measure} fell by 50% (2,000 → 1,000) from ${before} to ${after}. ` +
    'Most of the drop came from country USA (-700, 70% of it).'
  return {
    ...answer,
    question: request.question,
    conversation_id: request.conversation_id,
    answer: sentence,
    answer_from_llm: false,
    explanation: `${measure} in both periods, split by country and by category.`,
    columns: ['dimension', 'value', 'before', 'after'],
    rows: ROWS,
    row_count: ROWS.length,
    truncated: false,
    warnings: [],
    chart: {
      kind: 'none',
      series: [],
      reason: 'No chart fits these columns; the table shows them all.',
    },
    change: {
      measure,
      before_label: String(before),
      after_label: String(after),
      total_before: 2000,
      total_after: 1000,
      total_change: -1000,
      percent_change: -0.5,
      sentence,
      dimensions: [
        {
          dimension: 'country',
          top_share: 0.7,
          contributors: [
            { value: 'USA', before: 1000, after: 300, change: -700, share: 0.7 },
            { value: 'Germany', before: 500, after: 300, change: -200, share: 0.2 },
            { value: 'France', before: 500, after: 400, change: -100, share: 0.1 },
          ],
        },
        {
          dimension: 'category',
          top_share: 0.4,
          contributors: [
            { value: 'Beverages', before: 700, after: 300, change: -400, share: 0.4 },
            { value: 'Dairy Products', before: 800, after: 500, change: -300, share: 0.3 },
            { value: 'Grains/Cereals', before: 500, after: 200, change: -300, share: 0.3 },
          ],
        },
      ],
    },
  }
}
