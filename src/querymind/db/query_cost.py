"""How heavy a query is, before it runs (9.4): Postgres's own estimate, from EXPLAIN.

    cost = explain(conn, query)        # inside the query's own transaction, see executor.py
    judge(cost, limits)                # "ok", "warn" or "refuse"

`EXPLAIN (FORMAT JSON)` asks the planner how it *would* run the query, without running it (no
ANALYZE, so nothing is read and no function is called). Its top node gives two estimates:

- `Total Cost`: the planner's own units (roughly "pages read + rows handled"), comparable only
  within one database: they depend on its size, its statistics and its server settings;
- `Plan Rows`: how many rows the query is expected to return.

A missing join condition (a cross join of three big tables) shows up here as a huge cost before
it can tie up the database for the whole statement timeout.

The top node is usually the `LIMIT` the validator adds, and its cost counts only the rows it will
fetch: a cross join that just lists rows stops early, so it's cheap, and really is. A sort or a
total over it must read every row first, and that is what makes the cost explode.

`refuse` turns that into an error the agent repairs like any other ("add a filter or aggregate");
`warn` only tells the user.
"""

from typing import Literal

import psycopg
from pydantic import BaseModel, ConfigDict

from querymind.config import Settings
from querymind.safety.sql_validator import ValidatedQuery

Verdict = Literal["ok", "warn", "refuse"]


class QueryCost(BaseModel):
    """The planner's estimate for one query."""

    model_config = ConfigDict(frozen=True)

    total_cost: float  # planner units, see the module docstring
    plan_rows: int  # rows it expects to return


class CostLimits(BaseModel):
    """When a query is heavy enough to warn about, or to refuse. `refuse_above` None = warn only
    (users' own databases: their units differ, and a refusal would spend their key on repairs)."""

    model_config = ConfigDict(frozen=True)

    warn_above: float
    refuse_above: float | None


def cost_limits(settings: Settings) -> CostLimits | None:
    """The limits these settings ask for, or None when the check is off."""
    if not settings.query_cost_check:
        return None
    return CostLimits(warn_above=settings.query_cost_warn, refuse_above=settings.query_cost_max)


def explain(conn: psycopg.Connection, query: ValidatedQuery) -> QueryCost:
    """The planner's estimate for `query`, on `conn`.

    The statement is built here from the *validated* SQL, never from user text: the validator
    itself refuses EXPLAIN, so no one can send one through the agent. Plain EXPLAIN only plans.
    """
    row = conn.execute("EXPLAIN (FORMAT JSON) " + query.sql).fetchone()
    if row is None:
        raise ValueError("EXPLAIN returned nothing")
    return parse_plan(row[0])


def parse_plan(plan: object) -> QueryCost:
    """The top node's estimates from EXPLAIN's JSON: `[{"Plan": {"Total Cost": …, …}}]`."""
    if not isinstance(plan, list) or not plan or not isinstance(plan[0], dict):
        raise ValueError("not an EXPLAIN (FORMAT JSON) result")
    top = plan[0].get("Plan")
    if not isinstance(top, dict):
        raise ValueError("EXPLAIN result without a plan")
    total, rows = top.get("Total Cost"), top.get("Plan Rows")
    if not isinstance(total, int | float) or not isinstance(rows, int | float):
        raise ValueError("EXPLAIN plan without its estimates")
    return QueryCost(total_cost=float(total), plan_rows=int(rows))


def judge(cost: QueryCost, limits: CostLimits) -> Verdict:
    """Above `refuse_above`: refuse; above `warn_above`: warn; else fine."""
    if limits.refuse_above is not None and cost.total_cost > limits.refuse_above:
        return "refuse"
    return "warn" if cost.total_cost > limits.warn_above else "ok"
