"""Query result → short plain-language answer, checked so it never invents numbers.

    summary = summarize(llm, question="How many customers?", result=result)
    summary.text      # "There are 91 customers."
    summary.from_llm  # True; False if the safe fallback was used

Only the first SUMMARY_ROWS rows go to the LLM, each value cut to CELL_CHARS and the whole
result kept under RESULT_CHARS (CLAUDE.md §8.5: send no more data than needed; audit QM-01).
"""

import json
import logging
import unicodedata
from typing import NamedTuple

from pydantic import JsonValue

from querymind.agent.grounding import find_ungrounded_numbers
from querymind.agent.prompts.summarize import SYSTEM_PROMPT, build_user_prompt
from querymind.agent.schemas import AnswerSummary
from querymind.db.executor import QueryResult
from querymind.llm import LLMError, LLMProvider

logger = logging.getLogger(__name__)

SUMMARY_ROWS = 20
# Audit QM-01: one `string_agg` or `array_agg` cell can be megabytes. The LLM needs to see
# what a value looks like, not all of it, so each value is cut to CELL_CHARS and rows are
# dropped from the end until the result's JSON fits in RESULT_CHARS (about 2,000 tokens).
CELL_CHARS = 500
RESULT_CHARS = 8_000
# A row too wide for RESULT_CHARS (many columns) is sent with ever shorter values instead.
_SHORTER_CELLS = (200, 100, 50, 20)
# Marks a value that was cut. No digits, so the LLM can't repeat a "number" the grounding
# check would then reject.
CUT_MARK = "…"


class LlmView(NamedTuple):
    """What the LLM is shown of a result: the JSON, how many rows that is, and whether some
    values were cut."""

    json: str
    shown: int
    cut: bool


def summarize(llm: LLMProvider, *, question: str, result: QueryResult) -> AnswerSummary:
    """Ask the LLM to answer `question` from `result`; fall back to a template if it can't.

    Never raises for LLM problems: the data is already there, so a failed summary should not
    fail the whole question. The fallback is logged instead.
    """
    if not result.rows:
        # Nothing to explain, so no LLM call (saves a request and can't hallucinate).
        return AnswerSummary(text="No data matched the question.", from_llm=False)

    view = result_for_llm(result)
    if view.shown == 0:
        # Not even one row fits the budget (thousands of columns): the template is safer.
        logger.warning("result too wide for the summary, using fallback")
        return AnswerSummary(text=fallback_answer(result), from_llm=False)
    prompt = build_user_prompt(
        question=question,
        result_json=view.json,
        shown=view.shown,
        total=result.row_count,
        truncated=result.truncated,
        masked=bool(result.masked_columns),  # 5.4: "*** is hidden, don't guess"
        cut=view.cut,
    )
    try:
        text = clean_text(llm.generate_text(prompt, system=SYSTEM_PROMPT))
    except LLMError as exc:
        logger.warning("summary failed, using fallback", extra={"error": str(exc)})
        return AnswerSummary(text=fallback_answer(result), from_llm=False)

    # The prompt itself says how many rows were shown ("Showing the first 20 of 21 rows"), so
    # the LLM may repeat that number too.
    ungrounded = find_ungrounded_numbers(
        text, result=result, question=question, also_known=[view.shown]
    )
    if ungrounded:
        # The numbers that matched nothing and the answer's length, never its text: it is
        # written from the rows, so it can quote names, emails or amounts (audit QM-16).
        logger.warning(
            "summary used numbers not in the result, using fallback",
            extra={"ungrounded": ungrounded, "answer_chars": len(text)},
        )
        return AnswerSummary(
            text=fallback_answer(result),
            from_llm=False,
            rejected_text=text,
            ungrounded=tuple(ungrounded),
        )
    return AnswerSummary(text=text, from_llm=True)


def result_for_llm(result: QueryResult) -> LlmView:
    """The part of `result` the LLM may see, as JSON, and how many rows that is.

    Only the columns and the first SUMMARY_ROWS rows (CLAUDE.md §8.5), each value at most
    CELL_CHARS long and the JSON at most RESULT_CHARS. The answer-quality eval
    (evals/quality.py) gives its judge exactly this, so an answer is checked against the data
    its writer saw, not rows it was never shown. `shown` is 0 only when even one row with
    20-character values doesn't fit: then nothing is worth sending.
    """
    rows: list[list[JsonValue]] = []
    cut = False
    for row in result.rows[:SUMMARY_ROWS]:
        cells = [_cut_value(value, CELL_CHARS) for value in row]
        if len(_json(result.columns, [*rows, cells])) > RESULT_CHARS:
            break
        rows.append(cells)
        cut = cut or cells != row
    if not rows and result.rows:
        # The first row alone is too wide: send it with shorter values, if any length fits.
        for limit in _SHORTER_CELLS:
            cells = [_cut_value(value, limit) for value in result.rows[0]]
            if len(_json(result.columns, [cells])) <= RESULT_CHARS:
                rows, cut = [cells], cells != result.rows[0]
                break
    if not rows:
        return LlmView(json=_json(result.columns, []), shown=0, cut=False)
    return LlmView(json=_json(result.columns, rows), shown=len(rows), cut=cut)


def _cut_value(value: JsonValue, limit: int) -> JsonValue:
    """`value`, or its first `limit` characters + CUT_MARK if it is longer.

    Lists and objects (array_agg, json columns) and huge numbers are measured as JSON text, so
    every kind of value has the same limit. A cut value becomes text.
    """
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if len(text) <= limit:
        return value
    return text[:limit] + CUT_MARK


def _json(columns: list[str], rows: list[list[JsonValue]]) -> str:
    return json.dumps({"columns": columns, "rows": rows}, ensure_ascii=False)


def clean_text(text: str) -> str:
    """Plain spaces and hyphens instead of the typographic ones LLMs like (e.g. U+202F).

    NFKC turns the special spaces into normal ones and keeps accents (Côte stays Côte). This
    makes the text easier to display, and lets the grounding check read "28,245" reliably.
    """
    text = unicodedata.normalize("NFKC", text)
    return text.replace("\u2010", "-").replace("\u2011", "-").strip()


def fallback_answer(result: QueryResult) -> str:
    """A plain sentence built only from the data, so it can't contain invented numbers."""
    if not result.rows:
        return "No data matched the question."
    if len(result.columns) == 1 and result.row_count == 1:
        # Cut too: the answer is saved and shown, and one value can be megabytes (QM-01).
        return f"{result.columns[0]}: {_cut_value(result.rows[0][0], CELL_CHARS)}"
    rows = f"{result.row_count} rows" if result.row_count != 1 else "1 row"
    if result.truncated:
        return f"The query returned more than {rows}; the first {rows} are in the table."
    return f"The query returned {rows}; see the table for the details."
