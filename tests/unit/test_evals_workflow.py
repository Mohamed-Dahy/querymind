"""The evals gate's path filters cover everything its job runs (audit QM-32).

The gate only starts when a pull request (or a push to main) changes a path in
`.github/workflows/evals.yml`'s filters. A file the job imports but the filters miss is a change
that can break accuracy without the gate ever running. So this test follows the job's code: the
scripts and modules its steps run, the eval runs the gate starts, and every `querymind`, `evals`,
`data` and `scripts` module they import (by reading the source, nothing is executed). Each of those
files must match the filters.
"""

import ast
import re
from pathlib import Path
from typing import Any

import yaml

from evals.gate import run_commands

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "evals.yml"
OUR_PACKAGES = ("querymind", "evals", "data", "scripts")


def _workflow() -> dict[Any, Any]:
    with WORKFLOW.open(encoding="utf-8") as handle:
        workflow: dict[Any, Any] = yaml.safe_load(handle)
    return workflow


def _filters() -> dict[str, list[str]]:
    # PyYAML reads the key `on:` as True (YAML 1.1 booleans).
    triggers = _workflow()[True]
    return {event: triggers[event]["paths"] for event in ("pull_request", "push")}


def _module_file(module: str) -> Path | None:
    for base in (ROOT / "src", ROOT):
        stem = base.joinpath(*module.split("."))
        if stem.with_suffix(".py").is_file():
            return stem.with_suffix(".py")
        if (stem / "__init__.py").is_file():
            return stem / "__init__.py"
    return None


def _imports(module: str, file: Path) -> set[str]:
    """Our modules named by `file`'s imports, anywhere in it (also inside functions)."""
    package = module if file.name == "__init__.py" else module.rpartition(".")[0]
    found: set[str] = set()
    for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:  # from . import x / from ..y import z
                parts = package.split(".")[: len(package.split(".")) - node.level + 1]
                base = ".".join([*parts, base] if base else parts)
            found.add(base)
            # `from pkg import name`: name may be a module of its own.
            found.update(f"{base}.{alias.name}" for alias in node.names)
    return {name for name in found if name.split(".")[0] in OUR_PACKAGES}


def _with_parents(module: str) -> list[str]:
    """Importing a.b.c runs a/__init__.py and a/b/__init__.py first."""
    parts = module.split(".")
    return [".".join(parts[:n]) for n in range(1, len(parts) + 1)]


def _job_starts() -> tuple[list[str], list[str]]:
    """What the job's steps start: script files, and modules (`-m`), plus the gate's own runs."""
    files: list[str] = []
    modules: list[str] = []
    for step in _workflow()["jobs"]["evals"]["steps"]:
        for line in str(step.get("run", "")).splitlines():
            modules += re.findall(r"python -m ([\w.]+)", line)
            files += re.findall(r"python ([\w/]+\.py)", line)
    for command in run_commands():  # the eval runs the gate starts, one per suite
        modules.append(command[command.index("-m") + 1])
    return files, modules


def _files_the_job_runs() -> set[str]:
    files, modules = _job_starts()
    todo = [*modules, *(name for module in modules for name in _with_parents(module))]
    # A script run by its path doesn't import its folder's __init__.py.
    todo += [Path(file).with_suffix("").as_posix().replace("/", ".") for file in files]
    seen: set[str] = set()
    paths: set[str] = set()
    while todo:
        module = todo.pop()
        if module in seen:
            continue
        seen.add(module)
        file = _module_file(module)
        if file is None:  # a name inside a module (a function or class), not a module
            continue
        paths.add(file.relative_to(ROOT).as_posix())
        for name in _imports(module, file):
            todo += _with_parents(name)
    return paths


def _matches(path: str, pattern: str) -> bool:
    """GitHub's path filter syntax: `**` crosses folders, `*` doesn't."""
    regex = re.escape(pattern).replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
    return re.fullmatch(regex, path) is not None


def _included(path: str, filters: list[str]) -> bool:
    """As GitHub reads them: in order; the last pattern that matches decides (`!` = leave out)."""
    included = False
    for pattern in filters:
        if pattern.startswith("!"):
            if _matches(path, pattern[1:]):
                included = False
        elif _matches(path, pattern):
            included = True
    return included


def test_the_job_starts_what_we_expect() -> None:
    """The test itself works: it finds the job's steps and the gate's runs."""
    files, modules = _job_starts()
    seeds_and_index = {"data/seed_northwind.py", "data/seed_chinook.py", "scripts/build_index.py"}
    assert seeds_and_index <= set(files)
    assert {"evals.gate", "evals.run"} <= set(modules)
    reached = _files_the_job_runs()
    assert "src/querymind/agent/graph.py" in reached
    assert "src/querymind/safety/sql_validator.py" in reached


def test_every_file_the_job_runs_starts_the_gate() -> None:
    filters = _filters()["pull_request"]
    missing = sorted(path for path in _files_the_job_runs() if not _included(path, filters))
    assert missing == [], f"add these to evals.yml's paths (both lists): {missing}"


def test_pull_requests_and_pushes_to_main_use_the_same_filters() -> None:
    filters = _filters()
    assert filters["pull_request"] == filters["push"]


def test_library_versions_start_the_gate() -> None:
    assert _included("uv.lock", _filters()["pull_request"])


def test_the_evals_page_numbers_do_not() -> None:
    """The left-out files really are left out: they can't change what the gate measures."""
    filters = _filters()["pull_request"]
    assert not _included("evals/snapshot.json", filters)
    assert _included("evals/golden/northwind.yaml", filters)


def test_the_filter_syntax_as_github_reads_it() -> None:
    assert _matches("src/querymind/llm/groq_provider.py", "src/querymind/llm/**")
    assert not _matches("src/querymind/llm/x.py", "src/querymind/*.py")
    assert _matches("src/querymind/config.py", "src/querymind/*.py")
    assert _included("a/b.py", ["a/**", "!a/b.py", "a/b.py"])  # the last match wins
    assert not _included("a/b.py", ["a/**", "!a/b.py"])
