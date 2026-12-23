"""The SQL a failed question last tried, carried on its exception to the API's audit line.

    failed_sql.attach(exc, "SELECT …")   # agent/pipeline.py, when a run raises
    failed_sql.of(exc)                   # api/audit_trail.for_error: the line's `sql`

Audit QM-15: every SQL the agent writes is audited (CLAUDE.md §8.7), including a refused one: an
`unsafe_sql` line without the query doesn't say what was refused. The exception is the only thing
that leaves a failed run, so the SQL rides on it, under a private attribute name.
"""

from contextlib import suppress

_ATTRIBUTE = "_querymind_failed_sql"


def attach(exc: BaseException, sql: str | None) -> None:
    """Note `sql` on `exc` (nothing if None; an earlier note is kept: the innermost run's)."""
    if sql is None or of(exc) is not None:
        return
    # An exception type that takes no attributes: the line goes without.
    with suppress(AttributeError):
        setattr(exc, _ATTRIBUTE, sql)


def of(exc: BaseException) -> str | None:
    """The SQL noted on `exc`, if any."""
    sql = getattr(exc, _ATTRIBUTE, None)
    return sql if isinstance(sql, str) else None
