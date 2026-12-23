"""How often does the answer cache help, and does it ever reuse the wrong SQL? (9.2)

    uv run python -m evals.cache                                     # thresholds 0.90 to 0.98
    uv run python -m evals.cache --similarity 0.95 --report docs/eval-reports/phase9-cache.md
    uv run python -m evals.cache --from-report docs/eval-reports/<golden run>.json   # + $ saved

The cache is filled with the Northwind golden questions and their reference SQL, as if each had
been answered once. Then the cases in evals/golden/cache_paraphrases.yaml are asked:
- **paraphrases** (`hit`) should reuse their golden question's SQL: the **hit rate**;
- **traps** (`miss`) must not reuse anything (another country, year or "top N", or a close question
  about something else): any hit there, or a paraphrase that reuses *another* question's SQL, is a
  **false hit**: a wrong answer served as if it were right. That's the number to keep at zero.

Embeddings only (our Google key, one call per question, a few seconds), no LLM, no database: the
same matching code as the app (`cache/answer_cache.py` `MemoryAnswerCache` → `pick`). With
`--from-report`, a golden run's mean tokens at its model's list price say what each hit saves.
"""

import argparse
import json
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict

from evals.golden_set import GOLDEN_DIR, GoldenQuestion, load_golden_set
from querymind.cache.answer_cache import CacheScope, MemoryAnswerCache
from querymind.config import ConfigError, get_settings
from querymind.llm.embeddings import EmbeddingProvider
from querymind.llm.factory import create_embedding_provider
from querymind.llm.prices import cost_usd, known_prices

CASES_FILE = GOLDEN_DIR / "cache_paraphrases.yaml"
GOLDEN_FILE = GOLDEN_DIR / "northwind.yaml"
SCOPE = CacheScope(connection_id=None, schema_tag="eval")
THRESHOLDS = (0.90, 0.92, 0.94, 0.95, 0.96, 0.98)


class Case(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    of: str  # the golden question's id
    expect: Literal["hit", "miss"]
    question: str


class CaseFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    cases: tuple[Case, ...]


@dataclass(frozen=True)
class Score:
    threshold: float
    paraphrases: int
    hits: int  # paraphrases that reused their own question's SQL
    traps: int
    false_hits: tuple[str, ...]  # the questions that reused SQL they shouldn't have

    @property
    def hit_rate(self) -> float:
        return self.hits / self.paraphrases if self.paraphrases else 0.0


def load_cases(path: Path = CASES_FILE) -> tuple[Case, ...]:
    return CaseFile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8"))).cases


def score(
    golden: Sequence[GoldenQuestion],
    cases: Sequence[Case],
    vectors: dict[str, list[float]],
    *,
    threshold: float,
    max_rows: int = 1000,
) -> Score:
    """Fill a fresh cache with the golden questions, then ask every case."""
    cache = MemoryAnswerCache(similarity=threshold, max_rows=max_rows)
    for item in golden:
        cache.store(item.question, sql=item.sql, tables=[], scope=SCOPE,
                    embedding=vectors[item.question], cost_usd=None)  # fmt: skip
    sql_of = {item.id: item.sql for item in golden}
    hits, false_hits = 0, []
    for case in cases:
        found = cache.lookup(case.question, scope=SCOPE, embedding=vectors[case.question])
        if found is None:
            continue
        if case.expect == "hit" and found.sql == sql_of[case.of]:
            hits += 1
        else:
            false_hits.append(case.question)
    return Score(
        threshold=threshold,
        paraphrases=sum(c.expect == "hit" for c in cases),
        hits=hits,
        traps=sum(c.expect == "miss" for c in cases),
        false_hits=tuple(false_hits),
    )


def embed_all(
    embeddings: EmbeddingProvider, texts: Sequence[str], *, delay: float
) -> dict[str, list[float]]:
    """One query embedding per distinct text (the app embeds questions the same way)."""
    vectors: dict[str, list[float]] = {}
    for text in dict.fromkeys(texts):
        vectors[text] = embeddings.embed_query(text)
        if delay:
            time.sleep(delay)
    return vectors


def cost_per_question(report: Path) -> float | None:
    """A golden run's mean cost per question: its mean tokens at its model's list price."""
    data = json.loads(report.read_text(encoding="utf-8"))
    provider, _, model = str(data["meta"]["LLM"]).partition(" / ")
    summary = data["summary"]
    return cost_usd(
        known_prices(),
        provider,
        model,
        round(summary["mean_input_tokens"]),
        round(summary["mean_output_tokens"]),
    )


def table(scores: Sequence[Score], per_question: float | None) -> list[str]:
    saved = "| $ saved per 1,000 paraphrases" if per_question is not None else ""
    lines = [
        f"| Similarity | Hit rate (paraphrases) | False hits (wrong SQL reused) {saved}|",
        "|---|---|---|" + ("---|" if per_question is not None else ""),
    ]
    for s in scores:
        money = f"| ${1000 * s.hit_rate * per_question:.4f} " if per_question is not None else ""
        lines.append(
            f"| {s.threshold:.2f} | {s.hits}/{s.paraphrases} ({100 * s.hit_rate:.0f}%) "
            f"| {len(s.false_hits)} of {s.paraphrases + s.traps} {money}|"
        )
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure the answer cache (9.2).")
    parser.add_argument("--similarity", type=float, nargs="+", default=list(THRESHOLDS))
    parser.add_argument("--from-report", type=Path, help="a golden run's .json: prices each hit")
    parser.add_argument("--delay", type=float, default=0.0, help="seconds between embeddings")
    parser.add_argument("--report", type=Path, help="write a markdown report to this file")
    args = parser.parse_args()
    try:
        settings = get_settings()
        embeddings = create_embedding_provider(settings)
        if embeddings is None:
            raise ConfigError("evals.cache needs embeddings: set GOOGLE_API_KEY")
    except ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    golden = load_golden_set(GOLDEN_FILE).questions
    cases = load_cases()
    unknown = {c.of for c in cases} - {g.id for g in golden}
    if unknown:
        print(f"Error: cases name unknown golden questions: {sorted(unknown)}", file=sys.stderr)
        return 1
    texts = [g.question for g in golden] + [c.question for c in cases]
    vectors = embed_all(embeddings, texts, delay=args.delay)
    scores = [
        score(golden, cases, vectors, threshold=t, max_rows=settings.max_rows)
        for t in sorted(args.similarity)
    ]
    per_question = cost_per_question(args.from_report) if args.from_report else None
    lines = [
        "# Answer cache (9.2): paraphrases and traps",
        "",
        f"{len(golden)} golden questions cached; {scores[0].paraphrases} paraphrases should "
        f"reuse their SQL, {scores[0].traps} traps must not. Embeddings: {embeddings.name}.",
        "",
        *table(scores, per_question),
    ]
    for s in scores:
        if s.false_hits:
            lines += ["", f"False hits at {s.threshold:.2f}:", *(f"- {q}" for q in s.false_hits)]
    text = "\n".join(lines) + "\n"
    print(text)
    if args.report:
        args.report.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
