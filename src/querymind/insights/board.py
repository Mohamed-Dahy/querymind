"""A dashboard from one sentence (7.3): "build me a sales overview" → a title and a few questions.

    plan = plan_board(llm, "build me a sales overview", schema)   # one LLM call
    plan.title       # "Sales overview"
    plan.questions   # ["Total sales per month in 1997", "Sales per category", ...] (2 to 6)

Each question is then asked like any other (the web asks them one after another), so every chart
on the board is an ordinary answer: validated SQL, limits, row scope, masking, audit. This file
only plans: one structured LLM call that sees the table and column names the user may use, never
rows (§8.5).
"""

import logging

from pydantic import BaseModel, ConfigDict, Field

from querymind.agent.prompts.board_plan import SYSTEM_PROMPT, build_board_prompt
from querymind.db.schema import SchemaInfo
from querymind.llm import LLMProvider

logger = logging.getLogger(__name__)

# A board shows at most this many charts: each one is a question, with its own LLM calls.
MAX_QUESTIONS = 6
# Tables listed for the planner: enough for any real board, and a cap on the prompt's size.
MAX_TABLES = 40


class BoardNeedsOwnKeyError(Exception):
    """A board asked for on the demo key where BOARDS_ON_DEMO_KEY is off (11.2): its plan and
    questions would use up the small shared quota in one go. Safe to show."""


class BoardPlan(BaseModel):
    """What the LLM returns: a title and the questions to ask, each likely to make one chart."""

    model_config = ConfigDict(frozen=True)

    title: str = Field(min_length=1, max_length=80, description="The board's title, a few words")
    questions: list[str] = Field(
        min_length=1,
        description="2 to 6 short questions in plain language, each answered by one chart",
    )


def outline(schema: SchemaInfo) -> str:
    """One line per table: its name and its columns' names. No types, no rows: enough to plan."""
    lines = [
        f"{table.name}: {', '.join(column.name for column in table.columns)}"
        for table in sorted(schema.tables, key=lambda table: table.name)[:MAX_TABLES]
    ]
    return "\n".join(lines)


def plan_board(llm: LLMProvider, request: str, schema: SchemaInfo) -> BoardPlan:
    """The board for `request`, on the tables of `schema` (already only the user's own).

    A plan longer than MAX_QUESTIONS is cut to its first ones (the LLM puts the most useful
    first); blank or repeated questions are dropped.

    Raises:
        LLMProviderError / LLMOutputError: from the LLM interface, passed through unchanged.
    """
    plan = llm.generate_structured(
        build_board_prompt(request=request.strip(), outline=outline(schema)),
        BoardPlan,
        system=SYSTEM_PROMPT,
    )
    questions: list[str] = []
    for question in plan.questions:
        text = " ".join(question.split())
        if text and text.lower() not in {q.lower() for q in questions}:
            questions.append(text[:300])
    kept = questions[:MAX_QUESTIONS] or [request.strip()]
    logger.info("board planned", extra={"questions": len(kept), "offered": len(plan.questions)})
    return BoardPlan(title=plan.title.strip(), questions=kept)
