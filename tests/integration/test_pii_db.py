"""PII masking on the real database (5.4): the done-when, end to end.

Done when: masked output for a viewer, unmasked for an admin, in answers and in saved
conversations. Here on Northwind (its YAML layer flags customers.contact_name, phone, address...):
the same question as a viewer and as the workspace's admin, then the saved conversation and its
re-run. Also `SELECT *`: the masked positions must be Postgres's own column order.
"""

import logging
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from evals.golden_set import GOLDEN_DIR, load_golden_set
from querymind.agent.pipeline import Pipeline
from querymind.agent.schemas import SqlDraft
from querymind.api.explorer import create_explorer
from querymind.api.main import create_app
from querymind.config import Settings
from querymind.llm.fake import FakeLLMProvider
from querymind.safety.errors import UnsafeSqlError
from querymind.safety.pii import MASK
from querymind.semantic.examples import load_all_examples
from querymind.store.conversations import Owner, create_store
from tests.auth_helpers import signed_in, user_for

pytestmark = pytest.mark.integration

CONTACTS = SqlDraft(
    sql="SELECT company_name, contact_name FROM customers WHERE city = 'Berlin'",
    explanation="The Berlin customers and their contacts.",
    tables_used=["customers"],
)
QUESTION = {"question": "Who is the contact of our Berlin customer?"}


def client_as(
    settings: Settings, owner: Owner, role: str, *drafts: Any
) -> tuple[TestClient, FakeLLMProvider]:
    llm = FakeLLMProvider([*drafts, "Alfreds Futterkiste, contact hidden."])
    own = settings.model_copy(update={"schema_retrieval": "off"})  # not what this test is about
    app = create_app(
        pipeline=Pipeline(llm=llm, settings=own),
        explorer=create_explorer(own),
        store=create_store(own),
    )
    api = TestClient(signed_in(app, user_for(owner, role)), raise_server_exceptions=False)  # type: ignore[arg-type]
    return api, llm


def ask_and_reload(api: TestClient) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """The answer, its saved turn, and a re-run of it."""
    with api:
        answer = api.post("/ask", json=QUESTION).json()
        conversation = answer["conversation_id"]
        saved = api.get(f"/conversations/{conversation}").json()["saved_turns"][0]
        rerun = api.post(f"/conversations/{conversation}/turns/1/rerun").json()
    return answer, saved, rerun


def test_done_when_a_viewer_gets_masked_personal_data_and_an_admin_doesnt(
    settings: Settings, owner: Owner
) -> None:
    viewer, viewer_llm = client_as(settings, owner, "viewer", CONTACTS)
    admin, admin_llm = client_as(settings, owner, "admin", CONTACTS)

    answer, saved, rerun = ask_and_reload(viewer)
    boss, boss_saved, boss_rerun = ask_and_reload(admin)

    # The viewer: masked in the answer, the saved turn and the re-run.
    assert answer["rows"] == [["Alfreds Futterkiste", MASK]] and answer["masked_columns"] == [1]
    assert saved["reply"]["masked_columns"] == [1] and saved["reply"]["rows"] == []  # not stored
    assert "Maria Anders" not in str(saved)
    assert rerun["rows"] == [["Alfreds Futterkiste", MASK]] and rerun["masked_columns"] == [1]
    # Its LLM never saw the name: not in the SQL prompt's samples, not in the summary's rows.
    assert all("Maria Anders" not in call.prompt for call in viewer_llm.calls)
    # The admin, same question, same database: everything.
    assert boss["rows"] == [["Alfreds Futterkiste", "Maria Anders"]]
    assert boss["masked_columns"] == [] and boss_saved["reply"]["masked_columns"] == []
    assert boss_rerun["rows"] == [["Alfreds Futterkiste", "Maria Anders"]]
    assert any("Maria Anders" in call.prompt for call in admin_llm.calls)  # the summary's rows


def test_a_star_is_masked_at_postgres_own_column_positions(
    settings: Settings, owner: Owner
) -> None:
    star = SqlDraft(
        sql="SELECT * FROM customers WHERE customer_id = 'ALFKI'",
        explanation="One customer.",
        tables_used=["customers"],
    )
    viewer, _ = client_as(settings, owner, "viewer", star)
    with viewer:
        answer = viewer.post("/ask", json=QUESTION).json()

    columns, [row] = answer["columns"], answer["rows"]
    personal = {"contact_name", "contact_title", "address", "postal_code", "phone", "fax"}
    assert [columns[i] for i in answer["masked_columns"]] == [c for c in columns if c in personal]
    for column, value in zip(columns, row, strict=True):
        assert (value == MASK) == (column in personal and value is not None), column
    assert row[columns.index("company_name")] == "Alfreds Futterkiste"  # the rest is real
    assert row[columns.index("contact_name")] == MASK


def test_a_filter_on_a_personal_column_is_refused_for_a_viewer_only(
    settings: Settings, owner: Owner
) -> None:
    by_name = SqlDraft(
        sql="SELECT company_name FROM customers WHERE contact_name = 'Maria Anders'",
        explanation="Whose contact is Maria Anders.",
        tables_used=["customers"],
    )
    viewer, _ = client_as(settings, owner, "viewer", by_name, by_name, by_name)
    admin, _ = client_as(settings, owner, "admin", by_name)
    with viewer:
        refused = viewer.post("/ask", json=QUESTION)
    with admin:
        answered = admin.post("/ask", json=QUESTION)

    assert (refused.status_code, refused.json()["error"]) == (422, "unsafe_sql")
    assert "customers.contact_name is personal data" in refused.json()["message"]
    assert answered.status_code == 200 and answered.json()["rows"] == [["Alfreds Futterkiste"]]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM products WHERE product_id = 1",
        "SELECT c.category_name, count(*), round(avg(p.unit_price)::numeric, 2) "
        "FROM products AS p JOIN categories AS c ON c.category_id = p.category_id "
        "GROUP BY 1 ORDER BY 1",
        "SELECT p.*, d.quantity FROM products AS p "
        "JOIN order_details AS d ON d.product_id = p.product_id WHERE d.order_id = 10248",
        "SELECT EXTRACT(YEAR FROM order_date) AS year, count(*) FROM orders GROUP BY 1 ORDER BY 1",
    ],
)
def test_a_viewer_s_ordinary_queries_come_back_unmasked(
    settings: Settings, owner: Owner, sql: str
) -> None:
    # Audit QM-04: a viewer's result columns are now compared with the saved schema's for every
    # query (a column added since is masked). Postgres's own names must match sqlglot's, or the
    # viewer would get *** everywhere.
    draft = SqlDraft(sql=sql, explanation="An ordinary question.", tables_used=[])
    viewer, _ = client_as(settings, owner, "viewer", draft)
    with viewer:
        reply = viewer.post("/ask", json=QUESTION)

    assert reply.status_code == 200, reply.text
    answer = reply.json()
    assert answer["masked_columns"] == []
    assert all(value != MASK for row in answer["rows"] for value in row)


# Audit QM-04: every reference query, as a masked user, on real Postgres. The new column check
# reaches every non-admin query, so none of these may now be refused for an unknown column or
# come back masked whole because Postgres names a column differently from sqlglot.
REFERENCES = [
    (item.id, item.sql)
    for name in ("northwind.yaml", "northwind_business.yaml", "chinook.yaml")
    for item in load_golden_set(GOLDEN_DIR / name).questions
] + [
    (f"example {example.id}", example.sql)
    for example in load_all_examples(
        [Path("semantic_layer/northwind.yaml"), Path("semantic_layer/chinook.yaml")]
    )
]


@pytest.fixture(scope="module")
def masked_runs(settings: Settings) -> Pipeline:
    return Pipeline(llm=FakeLLMProvider([]), settings=settings)  # rerun: no LLM call


@pytest.mark.parametrize(("name", "sql"), REFERENCES, ids=[name for name, _ in REFERENCES])
def test_every_reference_query_runs_for_a_masked_user_with_its_names_matching(
    masked_runs: Pipeline, name: str, sql: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="querymind.safety.pii"):
        try:
            masked_runs.rerun(name, sql, mask_pii=True)
        except UnsafeSqlError as exc:
            # Refusing a filter or sort on a personal column is the guard doing its job; refusing
            # a column the schema knows would be a regression.
            assert "isn't in the schema" not in str(exc), exc
    assert not [m for m in caplog.messages if m.startswith("masking every column")]
