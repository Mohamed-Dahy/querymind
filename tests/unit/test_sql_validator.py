"""The SQL validator: real analyst queries pass, every attack is blocked, LIMIT is enforced.

Safety code needs attack tests (CLAUDE.md §10). Each rejected query below is something an LLM
could be tricked into writing, or a way to sneak past a naive check.
"""

import logging

import pytest
import sqlglot
from sqlglot import exp

from querymind.safety.allowed_functions import ALLOWED_TYPES
from querymind.safety.errors import UnsafeSqlError
from querymind.safety.sql_validator import (
    MAX_PAD_LENGTH,
    MAX_SQL_CHARS,
    ValidatedQuery,
    tables_read,
    validate_sql,
)

ALLOWED = frozenset({"orders", "customers", "products", "order_details", "employees"})
MAX_ROWS = 100
# The SQL may return one row more than the user sees: that's how the executor spots truncation.
SQL_LIMIT = MAX_ROWS + 1


def validate(sql: str, max_rows: int = MAX_ROWS) -> ValidatedQuery:
    return validate_sql(sql, allowed_tables=ALLOWED, max_rows=max_rows)


def assert_rejected(sql: str, reason: str) -> None:
    with pytest.raises(UnsafeSqlError, match=reason):
        validate(sql)


# --- Queries that must pass ----------------------------------------------------------------

GOOD_QUERIES = [
    "SELECT count(*) FROM customers",
    "sElEcT * FrOm Orders",  # unquoted names are case-insensitive in Postgres
    'SELECT * FROM "orders"',
    "SELECT * FROM public.orders",
    "SELECT * FROM orders;",  # one trailing semicolon is fine
    "SELECT * FROM orders -- the most recent ones",  # comments are fine (and dropped)
    "SELECT c.country, count(*) AS n FROM orders o JOIN customers c "
    "ON c.customer_id = o.customer_id GROUP BY c.country HAVING count(*) > 5 ORDER BY n DESC",
    "WITH totals AS (SELECT customer_id, sum(freight) AS f FROM orders GROUP BY customer_id) "
    "SELECT * FROM totals ORDER BY f DESC",
    "WITH a AS (SELECT 1 AS x), b AS (SELECT x FROM a) SELECT * FROM b",  # CTE uses earlier CTE
    "WITH RECURSIVE boss AS (SELECT employee_id, reports_to FROM employees "
    "UNION ALL SELECT e.employee_id, e.reports_to FROM employees e "
    "JOIN boss b ON e.reports_to = b.employee_id) SELECT * FROM boss",
    "SELECT customer_id FROM orders UNION SELECT customer_id FROM customers",
    "SELECT * FROM products WHERE category_id IN (SELECT category_id FROM products LIMIT 3)",
    "SELECT * FROM customers c WHERE EXISTS (SELECT 1 FROM orders o "
    "WHERE o.customer_id = c.customer_id)",
    "SELECT product_name, rank() OVER (ORDER BY unit_price DESC) FROM products",
    "SELECT employee_id, lag(order_date) OVER (PARTITION BY employee_id ORDER BY order_date) "
    "FROM orders",
    "SELECT date_trunc('month', order_date) AS m, round(sum(freight)::numeric, 2) FROM orders "
    "GROUP BY 1",
    "SELECT extract(year FROM order_date), to_char(order_date, 'YYYY-MM') FROM orders",
    "SELECT * FROM orders WHERE order_date >= DATE '1997-01-01' + interval '1 month'",
    "SELECT age(hire_date), make_date(1997, 1, 1) FROM employees",
    "SELECT CASE WHEN unit_price > 50 THEN 'premium' ELSE 'standard' END FROM products",
    "SELECT coalesce(region, 'n/a'), upper(country), length(city) FROM customers",
    "SELECT string_agg(product_name, ', ' ORDER BY product_name) FROM products",
    "SELECT count(*) FILTER (WHERE discount > 0) FROM order_details",
    "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY unit_price) FROM products",
    "SELECT * FROM customers WHERE company_name ILIKE '%market%'",
    "SELECT g.n FROM generate_series(1, 12) AS g(n)",  # a function as a table
    "SELECT '; DROP TABLE orders' AS just_text",  # dangerous-looking *text* is only a value
    "SELECT $$; DROP TABLE orders$$",  # same, with a dollar-quoted string
    # Conditions combined with AND / OR (blocked until step 1.8: sqlglot models them as Func).
    "SELECT count(*) FROM orders WHERE order_date >= DATE '1997-01-01' AND freight > 10",
    "SELECT * FROM customers WHERE country = 'Germany' OR country = 'France'",
    "SELECT * FROM products WHERE (unit_price > 10 AND units_in_stock = 0) OR discontinued = 1",
]


@pytest.mark.parametrize("sql", GOOD_QUERIES)
def test_real_analyst_queries_pass(sql: str) -> None:
    query = validate(sql)
    # The output is itself one valid SELECT.
    [reparsed] = sqlglot.parse(query.sql, read="postgres")
    assert reparsed is not None


def test_returns_real_tables_not_cte_names() -> None:
    query = validate(
        "WITH big AS (SELECT * FROM orders WHERE freight > 100) "
        "SELECT * FROM big JOIN customers USING (customer_id)"
    )
    assert query.tables == frozenset({"orders", "customers"})


def test_output_is_regenerated_without_comments() -> None:
    query = validate("SELECT order_id /* note */ FROM orders -- done")
    assert query.sql == f"SELECT order_id FROM orders LIMIT {SQL_LIMIT}"


# Every common operator must pass. sqlglot models some operators as Func subclasses (AND, OR,
# ~, COLLATE in v30), so the function allowlist would block them unless listed. This test makes
# a sqlglot upgrade that reclassifies another operator fail here, loudly.
OPERATORS = [
    "a AND b", "a OR b", "NOT a", "a = 1", "a <> 1", "a != 1", "a < 1", "a <= 1", "a > 1",
    "a >= 1", "a IS NULL", "a IS NOT NULL", "a IS DISTINCT FROM b", "a LIKE 'x%'",
    "a ILIKE 'x%'", "a NOT LIKE 'x'", "a BETWEEN 1 AND 2", "a IN (1, 2)", "a NOT IN (1, 2)",
    "a = ANY(ARRAY[1])", "a > ALL (SELECT 1)", "a || b", "a + 1", "a - 1", "a * 2", "a / 2",
    "a % 2", "-a", "a ^ 2", "a ~ 'x'", "a ~* 'x'", "a !~ 'x'", "a SIMILAR TO 'x'", "a::int",
    "a IS TRUE", "DATE '1997-01-01'", "a + interval '1 day'", "a COLLATE \"C\"",
    "a = 1 OR b = 2 AND c = 3",
]  # fmt: skip


@pytest.mark.parametrize("expression", OPERATORS)
def test_common_operators_are_allowed(expression: str) -> None:
    validate(f"SELECT {expression} FROM orders")


# --- Check 1: one statement, parseable -----------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1; DROP TABLE orders",
        "SELECT * FROM orders; SELECT * FROM customers",
        "SELECT 1; SELECT pg_sleep(10)",
        # Postgres reads '\' as a complete string, so this is really 3 statements. sqlglot
        # reads it the same way, so the hidden DROP is caught.
        r"SELECT '\'; DROP TABLE orders; --'",
    ],
)
def test_multiple_statements_rejected(sql: str) -> None:
    assert_rejected(sql, "Only one statement")


@pytest.mark.parametrize("sql", ["", "   ", "\n\t", "-- just a comment", ";"])
def test_empty_rejected(sql: str) -> None:
    assert_rejected(sql, "empty")


@pytest.mark.parametrize(
    "sql",
    ["SELECT * FROM orders WHERE name = 'unterminated", "SELECT (1", "SELECT * FROM (orders"],
)
def test_unparseable_rejected(sql: str) -> None:
    # Fail closed: if we can't parse it, we can't prove it's safe.
    assert_rejected(sql, "could not be parsed")


def test_too_long_rejected() -> None:
    assert_rejected("SELECT 1 " + " " * MAX_SQL_CHARS, "too long")


# --- Check 2: only SELECT ------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO orders (order_id) VALUES (1)",
        "UPDATE products SET unit_price = 0",
        "DELETE FROM orders",
        "DROP TABLE customers",
        "ALTER TABLE products ADD COLUMN hacked int",
        "TRUNCATE order_details",
        "CREATE TABLE stolen AS SELECT * FROM customers",
        "GRANT SELECT ON orders TO public",
        "COPY customers TO '/tmp/customers.csv'",
        "SET statement_timeout = 0",
        "EXPLAIN ANALYZE SELECT * FROM orders",
        "VALUES (1), (2)",
        "TABLE orders",
        "BEGIN",
        "SELEC * FRM orders",  # sqlglot reads typos leniently, but it's still not a SELECT
        "dElEtE FrOm orders",  # mixed case changes nothing
        "/* harmless */ DELETE FROM orders",  # comment before the statement
        # Audit A, task 4: statements that lock tables or run code.
        "LOCK TABLE orders",
        "LOCK orders IN ACCESS EXCLUSIVE MODE",
        "CALL refresh_stats()",
        "DO $$ BEGIN PERFORM pg_sleep(10); END $$",
    ],
)
def test_non_select_statements_rejected(sql: str) -> None:
    with pytest.raises(UnsafeSqlError):
        validate(sql)


# --- Check 3: no writes or locks hidden inside a SELECT --------------------------------------


@pytest.mark.parametrize(
    ("sql", "found"),
    [
        # Postgres runs data-modifying CTEs even though the outer statement is a SELECT.
        ("WITH gone AS (DELETE FROM orders RETURNING *) SELECT * FROM gone", "DELETE"),
        ("WITH x AS (UPDATE products SET unit_price = 0 RETURNING *) SELECT * FROM x", "UPDATE"),
        (
            "WITH x AS (INSERT INTO orders (order_id) VALUES (1) RETURNING *) SELECT * FROM x",
            "INSERT",
        ),
        ("SELECT * INTO stolen FROM customers", "INTO"),  # creates a new table
        ("SELECT * FROM orders FOR UPDATE", "FOR UPDATE"),  # locks rows
        ("SELECT * FROM orders FOR SHARE", "FOR UPDATE / FOR SHARE"),
        # Audit A, task 4: the weaker lock modes, and a lock inside a subquery.
        ("SELECT * FROM orders FOR NO KEY UPDATE", "FOR UPDATE / FOR SHARE"),
        ("SELECT * FROM orders FOR KEY SHARE", "FOR UPDATE / FOR SHARE"),
        ("SELECT * FROM orders FOR SHARE NOWAIT", "FOR UPDATE / FOR SHARE"),
        ("SELECT * FROM (SELECT * FROM orders FOR UPDATE SKIP LOCKED) AS o", "FOR UPDATE"),
    ],
)
def test_hidden_writes_and_locks_rejected(sql: str, found: str) -> None:
    assert_rejected(sql, f"only read data \\({found}")


# --- Check 4: only allowed tables, only the public schema ------------------------------------


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("SELECT * FROM pg_catalog.pg_authid", "Table pg_catalog.pg_authid"),  # password hashes
        ("SELECT * FROM pg_class", "Table pg_class"),  # catalogs are found without a schema too
        ("SELECT * FROM pg_stat_activity", "Table pg_stat_activity"),  # other users' queries
        ("SELECT * FROM information_schema.tables", "Table information_schema.tables"),
        ("SELECT * FROM secret.salaries", "Table secret.salaries"),
        ("SELECT * FROM northwind.public.orders", "Table northwind.public.orders"),
        ("SELECT * FROM suppliers", "Table suppliers"),  # real, but not allowed for this user
        ('SELECT * FROM "Orders"', "Table Orders"),  # quoted = exact name, a different table
        ("SELECT * FROM orders o JOIN pg_roles r ON true", "Table pg_roles"),
        ("SELECT * FROM orders WHERE 1 = (SELECT 1 FROM pg_shadow)", "Table pg_shadow"),
    ],
)
def test_disallowed_tables_rejected(sql: str, reason: str) -> None:
    assert_rejected(sql, reason)


def test_cte_cannot_shadow_a_catalog_inside_its_own_body() -> None:
    # Not RECURSIVE, so inside the CTE body "pg_class" is the real system catalog.
    assert_rejected("WITH pg_class AS (SELECT * FROM pg_class) SELECT * FROM pg_class", "pg_class")


def test_cte_name_does_not_leak_out_of_its_subquery() -> None:
    # The CTE only exists inside the subquery; the outer pg_roles is the real catalog.
    assert_rejected(
        "SELECT * FROM (WITH pg_roles AS (SELECT 1 AS x) SELECT * FROM pg_roles) s, pg_roles",
        "pg_roles",
    )


def test_cte_with_a_catalog_name_is_fine_where_it_is_visible() -> None:
    query = validate("WITH pg_roles AS (SELECT * FROM orders) SELECT * FROM pg_roles")
    assert query.tables == frozenset({"orders"})


# --- Check 5: only allowlisted functions ---------------------------------------------------


@pytest.mark.parametrize(
    ("sql", "function"),
    [
        ("SELECT pg_sleep(10)", "pg_sleep"),  # hangs the connection
        ("SELECT * FROM orders WHERE order_id IN (SELECT pg_sleep(10))", "pg_sleep"),
        ("SELECT pg_catalog.pg_sleep(10)", "pg_catalog.pg_sleep"),
        ('SELECT "pg_sleep"(10)', "pg_sleep"),
        ("SELECT PG_SLEEP(10)", "PG_SLEEP"),
        ("SELECT set_config('statement_timeout', '0', false)", "set_config"),  # kills timeout
        ("SELECT current_setting('data_directory')", "current_setting"),
        ("SELECT pg_read_file('/etc/passwd')", "pg_read_file"),  # reads server files
        ("SELECT lo_import('/etc/passwd')", "lo_import"),
        ("SELECT * FROM dblink('host=evil', 'SELECT 1') AS t(x int)", "dblink"),
        ("SELECT pg_terminate_backend(123)", "pg_terminate_backend"),  # kills sessions
        ("SELECT version()", "current_version"),  # sqlglot knows this one: typed, still blocked
        ("SELECT current_user", "current_user"),
        ("SELECT txid_current()", "txid_current"),
    ],
)
def test_disallowed_functions_rejected(sql: str, function: str) -> None:
    assert_rejected(sql, f"Function {function} is not allowed")


@pytest.mark.parametrize(
    ("sql", "function"),
    [
        # Same name as an allowed function, but a different function in another schema.
        ("SELECT other.age(hire_date) FROM employees", "other.age"),
        ("SELECT public.age(hire_date) FROM employees", "public.age"),
        ('SELECT "etl"."age"(hire_date) FROM employees', '"etl".age'),
        ("SELECT pg_catalog.upper(country) FROM customers", "pg_catalog.upper"),
    ],
)
def test_schema_qualified_functions_rejected(sql: str, function: str) -> None:
    with pytest.raises(UnsafeSqlError, match="call functions without a schema") as info:
        validate(sql)
    assert info.value.reason.startswith(f"Function {function} ")


# --- Check 5b: lpad / rpad lengths (audit QM-01, defence in depth) --------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT lpad(CAST(order_id AS TEXT), 8, '0') FROM orders",  # zero-padded codes
        "SELECT rpad(company_name, 40) FROM customers",
        f"SELECT lpad('', {MAX_PAD_LENGTH}, '-')",  # the limit itself
    ],
)
def test_short_pads_pass(sql: str) -> None:
    validate(sql)


@pytest.mark.parametrize(
    ("sql", "function"),
    [
        ("SELECT lpad('', 1000000000, 'x')", "lpad"),  # 1 GB from nothing
        (f"SELECT rpad(company_name, {MAX_PAD_LENGTH + 1}) FROM customers", "rpad"),
        ("SELECT * FROM orders WHERE ship_city = lpad('', 99999999, 'x')", "lpad"),  # in WHERE
        ("SELECT lpad(lpad('', 5, 'x'), 50000, 'y')", "lpad"),  # the outer one, nested
        # A length the validator can't know is refused, whatever it would come to.
        ("SELECT lpad('', 5000 + 5000 + 1, 'x')", "lpad"),
        ("SELECT lpad('', employee_id * 100000, 'x') FROM employees", "lpad"),
        ("SELECT lpad('', CAST(1e9 AS INT), 'x')", "lpad"),
        ("SELECT lpad('', '1000000000', 'x')", "lpad"),  # a string Postgres turns into a number
        ("SELECT lpad('', 1e9, 'x')", "lpad"),
        ("SELECT lpad('', -5, 'x')", "lpad"),
        ("SELECT rpad('', (SELECT count(*) FROM orders) * 1000000)", "rpad"),
    ],
)
def test_long_or_unknown_pads_rejected(sql: str, function: str) -> None:
    assert_rejected(sql, f"{function} needs a length written as a whole number up to 10,000")


# --- Check 5c: only everyday types; no TABLESAMPLE (audit QM-02) ----------------------------

# Every allowed type, in the spellings an LLM writes. Each case is one value cast to one type.
ALLOWED_CASTS = [
    "int", "integer", "int4", "smallint", "int2", "bigint", "int8",
    "numeric", "numeric(10, 2)", "decimal(5, 2)", "real", "float4", "float", "float8",
    "double precision",
    "text", "varchar", "varchar(20)", "character varying", "char(3)", "bpchar",
    "date", "time", "timetz", "time with time zone", "timestamp", "timestamp(3)",
    "timestamptz", "timestamp with time zone", "interval", "boolean", "bool",
    "int[]", "text[]", "int[][]",
]  # fmt: skip


@pytest.mark.parametrize("type_name", ALLOWED_CASTS)
def test_everyday_types_pass(type_name: str) -> None:
    validate(f"SELECT freight::{type_name}, CAST(freight AS {type_name}) FROM orders")


def test_every_allowed_type_has_a_passing_case() -> None:
    # The list above reaches every member of ALLOWED_TYPES, so none is allowed untested.
    reached = {
        node.this
        for type_name in ALLOWED_CASTS
        for node in sqlglot.parse_one(f"SELECT x::{type_name}", read="postgres").find_all(
            exp.DataType
        )
    }
    assert reached == ALLOWED_TYPES


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM orders WHERE order_date >= DATE '1997-01-01'",  # typed literals
        "SELECT * FROM orders WHERE order_date < TIMESTAMP '1998-01-01 00:00'",
        "SELECT order_date + INTERVAL '7 days' FROM orders",
    ],
)
def test_typed_literals_of_everyday_types_pass(sql: str) -> None:
    validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        # A reg* cast looks the name up in the system catalogs: an oracle for hidden tables.
        "SELECT 'pg_authid'::regclass",
        "SELECT 'zz_hidden_salaries'::regclass IS NOT NULL",
        "SELECT CAST('pg_authid' AS regclass)",
        "SELECT regclass 'pg_authid'",  # the typed-literal form
        "SELECT g::oid::regrole FROM generate_series(1, 20000) AS g",  # lists roles
        "SELECT 'public'::regnamespace",
        "SELECT 'pg_sleep'::regproc",
        "SELECT 'now()'::regprocedure",
        "SELECT 'int4'::regtype",
        "SELECT '+'::regoper",
        "SELECT 'english'::regconfig",
        "SELECT order_id::oid FROM orders",
        # Spelled other ways, or hidden deeper.
        "SELECT 'pg_authid'::\"regclass\"",
        "SELECT 'pg_authid'::pg_catalog.regclass",
        "SELECT order_id::text::regclass FROM orders",  # chained
        "WITH t AS (SELECT 'pg_authid'::regclass AS r) SELECT * FROM t",  # in a CTE
        "SELECT * FROM orders WHERE 'pg_authid'::regclass IS NOT NULL",  # in WHERE
        "SELECT * FROM orders WHERE order_id IN (SELECT 'x'::regclass::oid::int)",  # subquery
        "SELECT * FROM orders ORDER BY 'pg_authid'::regclass",
        # Fail closed: types sqlglot knows only by name (enums, system types).
        "SELECT ship_country::country_enum FROM orders",
        "SELECT '1'::xid",
        "SELECT '(0,1)'::tid",
        "SELECT '0/0'::pg_lsn",
        # Not needed by analyst SQL (compare with a quoted value instead): refused too.
        "SELECT '{}'::json",
        "SELECT '{}'::jsonb",
        "SELECT 'a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11'::uuid",
        "SELECT '1'::money",
        "SELECT 'x'::name",
    ],
)
def test_other_types_rejected(sql: str) -> None:
    assert_rejected(sql, "Converting to .+ is not allowed")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM orders TABLESAMPLE SYSTEM (50)",
        "SELECT * FROM orders TABLESAMPLE BERNOULLI (1) REPEATABLE (42)",
        "SELECT count(*) FROM (SELECT * FROM orders TABLESAMPLE SYSTEM (10)) AS s",
    ],
)
def test_tablesample_rejected(sql: str) -> None:
    assert_rejected(sql, "TABLESAMPLE is not allowed")


# --- Check 6: row limit --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sql", "expected_end"),
    [
        ("SELECT * FROM orders", f"LIMIT {SQL_LIMIT}"),  # added
        ("SELECT * FROM orders LIMIT 5", "LIMIT 5"),  # smaller: kept
        ("SELECT * FROM orders LIMIT 999999", f"LIMIT {SQL_LIMIT}"),  # bigger: lowered
        ("SELECT * FROM orders LIMIT ALL", f"LIMIT {SQL_LIMIT}"),
        ("SELECT * FROM orders LIMIT NULL", f"LIMIT {SQL_LIMIT}"),
        ("SELECT * FROM orders LIMIT (SELECT 5000)", f"LIMIT {SQL_LIMIT}"),
        ("SELECT * FROM orders LIMIT 5 OFFSET 10", "LIMIT 5 OFFSET 10"),
        ("SELECT * FROM orders FETCH FIRST 3 ROWS ONLY", "FETCH FIRST 3 ROWS ONLY"),
        ("SELECT * FROM orders FETCH FIRST 5000 ROWS ONLY", f"LIMIT {SQL_LIMIT}"),
        # A LIMIT inside a subquery doesn't limit the result: the outer query still gets one.
        ("SELECT * FROM (SELECT * FROM orders LIMIT 5) t", f"t LIMIT {SQL_LIMIT}"),
        # On a UNION the LIMIT applies to the whole result.
        ("SELECT order_id FROM orders UNION SELECT 1", f"SELECT 1 LIMIT {SQL_LIMIT}"),
        ("SELECT order_id FROM orders UNION SELECT 1 LIMIT 7", "SELECT 1 LIMIT 7"),
    ],
)
def test_row_limit_enforced(sql: str, expected_end: str) -> None:
    assert validate(sql).sql.endswith(expected_end)


@pytest.mark.parametrize("limit", [MAX_ROWS, SQL_LIMIT])
def test_limit_up_to_max_plus_one_is_kept(limit: int) -> None:
    assert validate(f"SELECT * FROM orders LIMIT {limit}").sql.endswith(f"LIMIT {limit}")


def test_fetch_with_ties_rejected() -> None:
    # WITH TIES returns every row tied with the last one: no fixed maximum.
    assert_rejected(
        "SELECT * FROM products ORDER BY category_id FETCH FIRST 3 ROWS WITH TIES", "WITH TIES"
    )


def test_validated_query_carries_max_rows() -> None:
    assert validate("SELECT * FROM orders", max_rows=7).max_rows == 7


# --- ValidatedQuery and reporting ----------------------------------------------------------


def test_validated_query_cannot_be_forged() -> None:
    with pytest.raises(TypeError, match="only be created by validate_sql"):
        ValidatedQuery(sql="DROP TABLE orders", tables=frozenset(), max_rows=1, _key=object())


def test_reason_is_available_for_the_user() -> None:
    with pytest.raises(UnsafeSqlError) as info:
        validate("DELETE FROM orders")
    assert info.value.reason == "Only SELECT queries are allowed."


def test_rejections_are_logged(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING), pytest.raises(UnsafeSqlError):
        validate("SELECT pg_sleep(1)")
    [record] = [r for r in caplog.records if r.message == "unsafe sql rejected"]
    assert record.reason == "Function pg_sleep is not allowed."  # type: ignore[attr-defined]
    assert record.sql == "SELECT pg_sleep(1)"  # type: ignore[attr-defined]


# --- tables_read (5.2): which tables trusted SQL reads, to compare with a role's tables ----------


@pytest.mark.parametrize(
    ("sql", "tables"),
    [
        ("SELECT * FROM orders", {"orders"}),
        ("SELECT * FROM orders o JOIN customers c USING (customer_id)", {"orders", "customers"}),
        (
            "SELECT * FROM orders WHERE customer_id IN (SELECT customer_id FROM customers)",
            {"orders", "customers"},
        ),
        ("WITH big AS (SELECT * FROM orders) SELECT * FROM big", {"orders"}),  # big isn't a table
        ("SELECT 1", set()),
    ],
)
def test_tables_read_lists_every_table_and_no_cte(sql: str, tables: set[str]) -> None:
    assert tables_read(sql) == tables


@pytest.mark.parametrize(
    "sql", ["DELETE FROM orders", "SELECT 1; SELECT 2", "SELECT * FROM pg_catalog.pg_user"]
)
def test_tables_read_still_refuses_what_isnt_one_public_select(sql: str) -> None:
    with pytest.raises(UnsafeSqlError):
        tables_read(sql)


def test_tables_read_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    tables_read("SELECT * FROM salaries")

    assert caplog.records == []
