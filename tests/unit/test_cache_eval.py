"""The answer cache's eval data (9.2, evals/cache.py), checked without any embedding call.

Made-up vectors put every case exactly on its golden question (similarity 1.0): the worst case
for the guard. Then every paraphrase must still hit (it kept the question's values), and every
value trap (another country, year, "top N") must be stopped by the literal guard alone. Only the
"something else" traps, which have no value to compare, get through: similarity is their only
defence, which the real eval measures.
"""

from evals.cache import GOLDEN_FILE, load_cases, score
from evals.golden_set import load_golden_set

# The traps with no value in their SQL to compare: only a lower similarity tells them apart.
NO_VALUE_TRAPS = {
    "How many Northwind suppliers are there?",
    "What is the average freight cost of all orders?",
    "What are the company names of all suppliers?",
    "What is the lowest freight cost of any single order?",
    "How many orders were shipped before their required date?",
}


def test_every_case_names_a_golden_question() -> None:
    golden = {g.id for g in load_golden_set(GOLDEN_FILE).questions}
    assert {case.of for case in load_cases()} <= golden


def test_paraphrases_keep_their_values_and_the_guard_stops_value_traps() -> None:
    golden = load_golden_set(GOLDEN_FILE).questions
    cases = load_cases()
    position = {g.id: i for i, g in enumerate(golden)}

    def axis(i: int) -> list[float]:
        return [1.0 if j == i else 0.0 for j in range(len(golden))]

    vectors = {g.question: axis(position[g.id]) for g in golden}
    vectors |= {c.question: axis(position[c.of]) for c in cases}

    result = score(golden, cases, vectors, threshold=0.95)

    assert result.hits == result.paraphrases
    assert set(result.false_hits) == NO_VALUE_TRAPS
