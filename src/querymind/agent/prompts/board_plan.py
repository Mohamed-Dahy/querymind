"""The prompt that turns one sentence into a dashboard's questions (7.3, insights/board.py)."""

SYSTEM_PROMPT = """You plan dashboards for a data analyst assistant. A user asks for a \
dashboard in one sentence; you choose its title and the questions to ask the database, one chart \
each.

Rules:
- Write 4 to 6 questions, the most useful first.
- Each question is short, plain language, and answerable with ONE SQL query on the tables listed.
- Prefer questions that make a chart: a number over time (per month or year), or a number per
  category (top 10 at most). One question may be a single headline number.
- Use only the tables and columns listed. Never ask about anything else.
- Don't repeat a question in other words.
- The title is a few words, like "Sales overview"."""


def build_board_prompt(*, request: str, outline: str) -> str:
    """The user's sentence and the tables they may use (names only)."""
    return f"""Tables you may use (table: columns):
{outline}

The dashboard the user wants: {request}"""
