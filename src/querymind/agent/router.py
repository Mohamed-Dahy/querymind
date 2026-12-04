"""Which model writes the SQL (9.3): the small, cheap one for easy questions, the strong one for
the rest. Rules only, no LLM call: a router that asked a model would cost what it saves.

    route("How many customers are there?", history=[], tables=["customers"])   # "easy"
    route("Why did sales drop in each region?", history=[], tables=[...])       # "hard"

A question is **easy** when all of these hold:
- it starts a conversation (a follow-up needs the earlier turns understood: hard);
- retrieval picked at most `EASY_MAX_TABLES` tables (one join at most);
- it is short (at most `EASY_MAX_WORDS` words);
- none of its words asks for analysis: comparing, ranking within groups, growth, shares,
  trends, "why" (`HARD_WORDS`).

Everything else is **hard**. Being wrong one way costs a little: a hard question routed easy
gets the small model's draft, and if that draft fails or looks wrong, the *repair* is always the
strong model's (agent/state.py `llm_for`). Wrong the other way costs only money.
"""

import re
from collections.abc import Sequence
from typing import Literal

from querymind.agent.schemas import Turn

Route = Literal["easy", "hard"]

EASY_MAX_TABLES = 2
EASY_MAX_WORDS = 14
# Words that ask for more than a lookup, a count or a simple total. Matched as whole words
# (lowercased), so "share" doesn't match "shared" and "each" doesn't match "reach".
HARD_WORDS = frozenset(
    {
        "why",
        "compare",
        "compared",
        "comparing",
        "versus",
        "vs",
        "growth",
        "grew",
        "trend",
        "trends",
        "change",
        "changed",
        "increase",
        "decrease",
        "drop",
        "dropped",
        "rank",
        "ranking",
        "each",
        "per",
        "share",
        "percent",
        "percentage",
        "ratio",
        "average",
        "median",
        "cumulative",
        "running",
        "rolling",
        "previous",
        "except",
        "without",
        "never",
    }
)
_WORD = re.compile(r"[a-z0-9]+")


def route(question: str, *, history: Sequence[Turn], tables: Sequence[str]) -> Route:
    """`easy` or `hard`: see the module docstring for the rules."""
    if history:
        return "hard"
    if len(tables) > EASY_MAX_TABLES:
        return "hard"
    words = _WORD.findall(question.lower())
    if len(words) > EASY_MAX_WORDS:
        return "hard"
    if "%" in question or HARD_WORDS.intersection(words):
        return "hard"
    return "easy"
