"""The extra instructions for a "Why did it change?" run (7.2).

The agent writes its SQL with the usual prompts (sql_generation.py, sql_repair.py); for this run
the question it is given has these instructions added. They ask for the rows that
insights/change.py breaks down: one row per value of 2 or 3 dimensions, with the measure before and
after. The earlier answer (in the conversation history the LLM sees) defines the measure.
"""

from querymind.insights.change import COLUMNS, ChangeRequest


def change_question(question: str, request: ChangeRequest) -> str:
    """`question` (what the user sees) + what the SQL must return, for the LLM only."""
    dimension, value, before, after = COLUMNS
    return f"""{question}

How to answer: explain why {request.measure} changed between {request.period_column} = \
{request.before!r} and {request.period_column} = {request.after!r}. The previous answer in this
conversation defines {request.measure}: keep its tables, joins and filters.
Write ONE SELECT that splits that change by 2 or 3 dimensions that could explain it, chosen from
the schema (for example country, city, category, product, employee, customer, shipper).
Combine the dimensions with UNION ALL. Return exactly these 4 columns, in this order, one row per
value of each dimension:
- {dimension}: the dimension's name as text, e.g. 'country'
- {value}: the dimension's value, cast to text
- {before}: {request.measure} when {request.period_column} = {request.before!r}
- {after}: {request.measure} when {request.period_column} = {request.after!r}
Use COALESCE(..., 0) so a value missing in one period counts as 0, never NULL."""
