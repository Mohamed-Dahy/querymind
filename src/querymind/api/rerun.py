"""Run saved SQL again as one user, with that user's permissions of today (no LLM call).

Shared by the re-run route (api/conversations.py), creating a watch (api/watches.py) and the
scheduler (scheduler/runner.py), so all three apply the same checks: the database's own pipeline
(5.11) or the demo's, the tables this user may use (5.2), their masking (5.4) and their rows (5.3).
The SQL comes from storage, so the pipeline validates it again before it runs.
"""

from uuid import UUID

from querymind.agent.registry import PipelineRegistry
from querymind.api.deps import ManagesConversations, allowed_tables, masks_pii, row_scope_of
from querymind.auth.tokens import AuthUser
from querymind.db.executor import QueryResult
from querymind.store.row_scope import RowScopeStore
from querymind.store.table_access import TableAccessStore


def rerun_for(
    user: AuthUser,
    *,
    question: str,
    sql: str,
    database: UUID | None,
    conversation_id: UUID | None,
    pipeline: ManagesConversations,
    pipelines: PipelineRegistry | None,
    access: TableAccessStore | None,
    scopes: RowScopeStore | None,
) -> QueryResult:
    """Fresh rows for `sql` on `database` (None = the demo), as `user` may see them today.

    Raises:
        UnsafeSqlError / QueryExecutionError / QueryTimeoutError / DatabaseUnavailableError: as for
            any question. StoreUnavailableError: a permission store can't be read (fails closed).
    """
    # No LLM call, so no key needed: the database's own pipeline, or the demo's.
    runner: ManagesConversations = (
        pipelines.for_database(user.workspace_id, database)
        if pipelines is not None and database is not None
        else pipeline
    )
    return runner.rerun(
        question,
        sql,
        conversation_id=str(conversation_id) if conversation_id is not None else None,
        allowed_tables=allowed_tables(access, user, database),  # 5.2
        mask_pii=masks_pii(user),  # 5.4
        row_scope=row_scope_of(scopes, user),  # 5.3
    )
