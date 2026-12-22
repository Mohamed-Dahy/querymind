"""The answer cache (9.2): a question asked before reuses its checked SQL, with no LLM call.

    cache.store(question, sql=…, tables=…, scope=scope, embedding=vector, cost_usd=0.0006)
    hit = cache.lookup("how many customers do we have", scope=scope, embedding=vector)
    hit.sql   # the earlier answer's validated SQL, run again by the agent as *this* user

What is reused is only the SQL. It goes through the whole usual path again (validator with this
user's tables, masking, row scope, the cost check, a read-only run), so the rows are always
today's and always this user's. The answer sentence is the template's (no LLM): a hit costs $0.

Two ways to match, best first:
1. **The same question**, after `normalize` (case, spaces, punctuation): every database.
2. **A similar question** (cosine similarity of embeddings ≥ `CACHE_SIMILARITY`): only where the
   pipeline has embeddings (the demo database, on our key; own databases never embed, ADR 010).
   Similar isn't the same: "orders in 1997" and "orders in 1998" are very close in meaning-space.
   So a similar match must also pass **the literal guard** (`literals_ok`): every value the SQL
   filters on (a name, a year, a "top 5") must appear in the new question.

Scope: one cache per database. The demo's is shared by everyone (public sample data); an own
database's is its connection's, so its workspace's alone (a saved connection belongs to one).
`schema_tag` ties entries to the schema and definitions the SQL was written for: a changed schema
starts a fresh cache. Entries expire after `CACHE_TTL_DAYS`, and a scope keeps at most
`CACHE_MAX_ENTRIES` (the least recently used go first, audit QM-19). Only result-free facts are
kept: the question, its SQL, its tables, what it cost; never rows.
"""

import logging
import math
import re
import threading
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID, uuid4

import psycopg
import sqlglot
from psycopg.rows import dict_row
from sqlglot import exp

from querymind.config import Settings
from querymind.db.connection import AppConnect, connect_app
from querymind.db.errors import DatabaseUnavailableError
from querymind.semantic.index import to_vector

logger = logging.getLogger(__name__)

_WORDS = re.compile(r"[a-z0-9]+(?:\.[0-9]+)?|%")
# Numbers that are the SQL's own plumbing, not a value the question asked for: `= 1` on a flag,
# `> 0`, `100.0 *` for a percentage.
_PLUMBING_NUMBERS = frozenset({0.0, 1.0, 100.0})
_ISO_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
CANDIDATES = 3  # similar entries checked against the literal guard, best first


@dataclass(frozen=True)
class CacheScope:
    """Which cache: one per database. `connection_id` None = the demo database, shared by all."""

    connection_id: UUID | None
    schema_tag: str  # changes when the schema or its definitions change (Pipeline._schema_tag)


@dataclass(frozen=True)
class CachedAnswer:
    """A hit: the SQL to run again, and how it was found."""

    id: UUID
    sql: str
    tables: tuple[str, ...]
    similarity: float  # 1.0 = the same question
    source_cost_usd: float | None  # what answering it the first time cost (what a hit saves)


@dataclass(frozen=True)
class Candidate:
    """A stored entry, as a lookup sees it (with its similarity to the new question)."""

    id: UUID
    question: str
    sql: str
    tables: tuple[str, ...]
    similarity: float
    source_cost_usd: float | None


class AnswerCache(Protocol):
    """Where answers are kept: Postgres in the app, memory in tests and the eval."""

    def lookup(
        self, question: str, *, scope: CacheScope, embedding: Sequence[float] | None
    ) -> CachedAnswer | None: ...

    def store(
        self,
        question: str,
        *,
        sql: str,
        tables: Sequence[str],
        scope: CacheScope,
        embedding: Sequence[float] | None,
        cost_usd: float | None,
    ) -> None: ...

    def forget(self, connection_id: UUID | None, sql: str) -> None: ...


# --- Matching (pure: shared by both stores) ---------------------------------------------------


def normalize(question: str) -> str:
    """Lowercase words and numbers only: "How many customers?" = "how many customers"."""
    return " ".join(_WORDS.findall(question.lower()))


def literals_ok(sql: str, question: str, *, max_rows: int) -> bool:
    """Every value the SQL depends on appears in `question` (see the module docstring).

    Checked: string literals ('Germany', 'Beverages'), numbers (1997, 50), a `LIMIT` the question
    asked for ("top 5"). Ignored: the row cap the validator adds (`LIMIT max_rows + 1`), ROUND's
    decimals, and the plumbing numbers 0, 1 and 100. A date `'YYYY-MM-DD'` passes when the question
    names its year (or, for a January 1st, the year before: the end of "in 1997" is 1998-01-01);
    any other date must be written out. Unparseable SQL never passes.
    """
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except sqlglot.errors.ParseError:
        return False
    words = set(normalize(question).split())
    padded = f" {normalize(question)} "
    for literal in tree.find_all(exp.Literal):
        if _ignored(literal, max_rows):
            continue
        if literal.is_string:
            if not _string_ok(literal.this, words, padded):
                return False
        elif not _number_ok(literal.this, words):
            return False
    return True


def _ignored(literal: exp.Literal, max_rows: int) -> bool:
    parent = literal.parent
    if isinstance(parent, exp.Limit) and not literal.is_string:
        return _as_number(literal.this) == max_rows + 1  # the validator's own cap
    if isinstance(parent, exp.Round) and parent.args.get("decimals") is literal:
        return True
    return not literal.is_string and _as_number(literal.this) in _PLUMBING_NUMBERS


def _string_ok(value: str, words: set[str], padded: str) -> bool:
    if match := _ISO_DATE.match(value):
        year, month, day = (int(part) for part in match.groups())
        if month == 1 and day == 1:
            return str(year) in words or str(year - 1) in words
        return normalize(value) in padded or value in padded
    wanted = normalize(value)
    return not wanted or f" {wanted} " in padded


def _number_ok(value: str, words: set[str]) -> bool:
    number = _as_number(value)
    if number is None:
        return False
    spelled = {value, f"{number:g}"} | ({str(int(number))} if number.is_integer() else set())
    return bool(spelled & words)


def _as_number(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


def pick(
    question: str,
    candidates: Iterable[Candidate],
    *,
    similarity: float,
    max_rows: int,
) -> CachedAnswer | None:
    """The best candidate that is the same question, or similar enough and passes the guard."""
    wanted = normalize(question)
    ranked = sorted(candidates, key=lambda c: c.similarity, reverse=True)
    for candidate in ranked:
        same = normalize(candidate.question) == wanted
        if same or (
            candidate.similarity >= similarity
            and literals_ok(candidate.sql, question, max_rows=max_rows)
        ):
            return CachedAnswer(
                id=candidate.id,
                sql=candidate.sql,
                tables=candidate.tables,
                similarity=1.0 if same else candidate.similarity,
                source_cost_usd=candidate.source_cost_usd,
            )
    return None


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """Cosine similarity: 1.0 = the same direction (the vectors are unit length already)."""
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norms = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norms if norms else 0.0


# --- In memory (tests, the eval) -------------------------------------------------------------


@dataclass
class _Entry:
    id: UUID
    scope: CacheScope
    question: str
    sql: str
    tables: tuple[str, ...]
    embedding: tuple[float, ...] | None
    cost_usd: float | None
    created_at: datetime
    last_used: datetime  # stored, or last reused: what the cap keeps (newest first)


class MemoryAnswerCache:
    """The same matching as the app's cache, kept in a list: for unit tests and evals/cache.py."""

    def __init__(
        self,
        *,
        similarity: float = 0.95,
        max_rows: int = 1000,
        ttl: timedelta = timedelta(days=30),
        max_entries: int = 2000,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._similarity = similarity
        self._max_rows = max_rows
        self._ttl = ttl
        self._max_entries = max_entries
        self._now = now
        self._lock = threading.Lock()
        self.entries: list[_Entry] = []

    def lookup(
        self, question: str, *, scope: CacheScope, embedding: Sequence[float] | None
    ) -> CachedAnswer | None:
        fresh_after = self._now() - self._ttl
        with self._lock:
            live = [e for e in self.entries if e.scope == scope and e.created_at > fresh_after]
        candidates = [
            Candidate(
                id=e.id,
                question=e.question,
                sql=e.sql,
                tables=e.tables,
                similarity=(
                    cosine(embedding, e.embedding)
                    if embedding is not None and e.embedding is not None
                    else 0.0
                ),
                source_cost_usd=e.cost_usd,
            )
            for e in live
        ]
        hit = pick(question, candidates, similarity=self._similarity, max_rows=self._max_rows)
        if hit is not None:
            used = self._now()
            with self._lock:
                self.entries = [
                    replace(e, last_used=used) if e.id == hit.id else e for e in self.entries
                ]
        return hit

    def store(
        self,
        question: str,
        *,
        sql: str,
        tables: Sequence[str],
        scope: CacheScope,
        embedding: Sequence[float] | None,
        cost_usd: float | None,
    ) -> None:
        entry = _Entry(
            id=uuid4(),
            scope=scope,
            question=question,
            sql=sql,
            tables=tuple(tables),
            embedding=tuple(embedding) if embedding is not None else None,
            cost_usd=cost_usd,
            created_at=self._now(),
            last_used=self._now(),
        )
        wanted = normalize(question)
        with self._lock:
            self.entries = [
                e
                for e in self.entries
                if not (e.scope == scope and normalize(e.question) == wanted)
            ]
            self.entries.append(entry)
            # The same cap as the app's cache: past it, the least recently used of the scope go.
            in_scope = sorted(
                (e for e in self.entries if e.scope == scope),
                key=lambda e: e.last_used,
                reverse=True,
            )
            dropped = {e.id for e in in_scope[self._max_entries :]}
            self.entries = [e for e in self.entries if e.id not in dropped]

    def delete(self, entry_id: UUID) -> None:
        with self._lock:
            self.entries = [e for e in self.entries if e.id != entry_id]

    def forget(self, connection_id: UUID | None, sql: str) -> None:
        with self._lock:
            self.entries = [
                e
                for e in self.entries
                if not (e.scope.connection_id == connection_id and e.sql == sql)
            ]


# --- In the app's database (querymind_app.answer_cache, data/setup_app_db.py) -----------------


def same_database(connection_id: UUID | None) -> str:
    """The SQL test for "kept for this database" (`%(connection)s` = `connection_id`).

    NULL is the demo database. `IS NOT DISTINCT FROM` would say it in one line, but no index can
    serve it, so every lookup read the whole cache (audit QM-19). `IS NULL` and `=` both use the
    index the UNIQUE (connection_id, schema_tag, norm_question) constraint already has."""
    return "connection_id IS NULL" if connection_id is None else "connection_id = %(connection)s"


def candidates_query(connection_id: UUID | None, *, similar: bool) -> str:
    """The lookup `PostgresAnswerCache` runs: the same question in the scope and, with an
    embedding (`similar`), the CANDIDATES closest ones. Named parameters: connection, tag, ttl,
    norm, and with `similar` vector and limit. The integration tests EXPLAIN it (no Seq Scan)."""
    same_scope = f"""
        {same_database(connection_id)}
        AND schema_tag = %(tag)s
        AND created_at > now() - make_interval(days => %(ttl)s)
    """
    exact = f"""
        SELECT id, question, sql, tables, 1.0 AS similarity, source_cost_usd
        FROM querymind_app.answer_cache WHERE {same_scope} AND norm_question = %(norm)s
    """
    if not similar:
        return exact
    # `<=>` is pgvector's cosine distance: 0 = the same direction, so similarity = 1 - it.
    # pgvector lives in `public`, which the app role's search_path leaves out on purpose (only
    # its own schema), so its type and operator are named in full.
    closest = f"""
        SELECT id, question, sql, tables,
               1 - (embedding OPERATOR(public.<=>) %(vector)s::public.vector) AS similarity,
               source_cost_usd
        FROM querymind_app.answer_cache
        WHERE {same_scope} AND embedding IS NOT NULL
        ORDER BY embedding OPERATOR(public.<=>) %(vector)s::public.vector LIMIT %(limit)s
    """
    return f"({exact}) UNION ALL ({closest})"


class PostgresAnswerCache:
    """The app's cache, in its own database with pgvector. A failure is logged and reads as a
    miss (or a skipped store): the cache must never cost an answer."""

    def __init__(
        self,
        settings: Settings,
        *,
        connect: AppConnect = connect_app,
    ) -> None:
        self._settings = settings
        self._connect = connect
        self._similarity = settings.cache_similarity
        self._ttl_days = settings.cache_ttl_days
        self._max_entries = settings.cache_max_entries
        self._max_rows = settings.max_rows

    def lookup(
        self, question: str, *, scope: CacheScope, embedding: Sequence[float] | None
    ) -> CachedAnswer | None:
        try:
            candidates = self._candidates(question, scope, embedding)
        except (psycopg.Error, DatabaseUnavailableError):
            logger.warning("answer cache lookup failed", exc_info=True)
            return None
        hit = pick(question, candidates, similarity=self._similarity, max_rows=self._max_rows)
        if hit is not None:
            self._count_hit(hit.id)
        return hit

    def store(
        self,
        question: str,
        *,
        sql: str,
        tables: Sequence[str],
        scope: CacheScope,
        embedding: Sequence[float] | None,
        cost_usd: float | None,
    ) -> None:
        try:
            with self._connect(self._settings) as conn, conn.transaction():
                conn.execute(
                    """
                    INSERT INTO querymind_app.answer_cache
                        (connection_id, schema_tag, question, norm_question, sql, tables,
                         embedding, source_cost_usd)
                    VALUES (%s, %s, %s, %s, %s, %s, %s::public.vector, %s)
                    ON CONFLICT (connection_id, schema_tag, norm_question)
                    DO UPDATE SET question = EXCLUDED.question, sql = EXCLUDED.sql,
                        tables = EXCLUDED.tables, embedding = EXCLUDED.embedding,
                        source_cost_usd = EXCLUDED.source_cost_usd, created_at = now(),
                        hits = 0, last_hit_at = NULL
                    """,
                    (
                        scope.connection_id,
                        scope.schema_tag,
                        question,
                        normalize(question),
                        sql,
                        list(tables),
                        to_vector(embedding) if embedding is not None else None,
                        cost_usd,
                    ),
                )
                # Expired entries go when new ones come: no job to run.
                conn.execute(
                    "DELETE FROM querymind_app.answer_cache "
                    "WHERE created_at < now() - make_interval(days => %s)",
                    (self._ttl_days,),
                )
                # At most CACHE_MAX_ENTRIES per scope (audit QM-19): a similar-question lookup
                # reads every entry of its scope (no approximate index, on purpose), so this is
                # what bounds its work. The least recently used go first: stored or reused.
                conn.execute(
                    f"""
                    DELETE FROM querymind_app.answer_cache WHERE id IN (
                        SELECT id FROM querymind_app.answer_cache
                        WHERE {same_database(scope.connection_id)} AND schema_tag = %(tag)s
                        ORDER BY greatest(created_at, last_hit_at) DESC, id
                        OFFSET %(keep)s
                    )
                    """,
                    {
                        "connection": scope.connection_id,
                        "tag": scope.schema_tag,
                        "keep": self._max_entries,
                    },
                )
        except (psycopg.Error, DatabaseUnavailableError):
            logger.warning("answer cache store failed", exc_info=True)

    def delete(self, entry_id: UUID) -> None:
        """Drop one entry."""
        with self._connect(self._settings) as conn:
            conn.execute("DELETE FROM querymind_app.answer_cache WHERE id = %s", (entry_id,))

    def forget(self, connection_id: UUID | None, sql: str) -> None:
        """9.5: an answer was marked wrong: never reuse its SQL on that database again (until
        it is answered, and kept, anew). Whatever question it was kept under."""
        with self._connect(self._settings) as conn:
            conn.execute(
                "DELETE FROM querymind_app.answer_cache "
                f"WHERE {same_database(connection_id)} AND sql = %(sql)s",
                {"connection": connection_id, "sql": sql},
            )

    def _candidates(
        self, question: str, scope: CacheScope, embedding: Sequence[float] | None
    ) -> list[Candidate]:
        """The same question, and the few most similar ones, in this scope and still fresh."""
        params: dict[str, object] = {
            "connection": scope.connection_id,
            "tag": scope.schema_tag,
            "ttl": self._ttl_days,
            "norm": normalize(question),
            "vector": to_vector(embedding) if embedding is not None else None,
            "limit": CANDIDATES,
        }
        query = candidates_query(scope.connection_id, similar=embedding is not None)
        with self._connect(self._settings) as conn, conn.cursor(row_factory=dict_row) as cursor:
            rows = cursor.execute(query, params).fetchall()
        return [
            Candidate(
                id=row["id"],
                question=row["question"],
                sql=row["sql"],
                tables=tuple(row["tables"]),
                similarity=float(row["similarity"]),
                source_cost_usd=(
                    float(row["source_cost_usd"]) if row["source_cost_usd"] is not None else None
                ),
            )
            for row in rows
        ]

    def _count_hit(self, entry_id: UUID) -> None:
        try:
            with self._connect(self._settings) as conn:
                conn.execute(
                    "UPDATE querymind_app.answer_cache SET hits = hits + 1, last_hit_at = now() "
                    "WHERE id = %s",
                    (entry_id,),
                )
        except (psycopg.Error, DatabaseUnavailableError):
            logger.warning("answer cache hit not counted", exc_info=True)
