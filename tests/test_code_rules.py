"""Static rules that keep content out of output.

* Only safelog.py may touch the logging or traceback modules.
* Only cli.py (JSON output), safelog.py (log lines) and the bench worker's
  JSON result may use stdout.
* No module calls print().
* No code formats an exception into a string (str(exc), f"{exc}", repr(exc)).
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).parent.parent / "src" / "siftar"
FILES = sorted(SRC.rglob("*.py"))


def _tree(p: Path) -> ast.AST:
    return ast.parse(p.read_text(), filename=str(p))


def test_no_print():
    for p in FILES:
        for node in ast.walk(_tree(p)):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "print":
                raise AssertionError(f"print() in {p.name}:{node.lineno}")


def test_logging_only_in_safelog():
    for p in FILES:
        if p.name == "safelog.py":
            continue
        for node in ast.walk(_tree(p)):
            if isinstance(node, ast.Import | ast.ImportFrom):
                names = [a.name for a in node.names] + [getattr(node, "module", "") or ""]
                for n in names:
                    assert n.split(".")[0] not in ("logging", "traceback", "warnings"), (
                        f"{n} imported in {p.name}:{node.lineno}"
                    )


def test_stdout_only_in_cli():
    for p in FILES:
        if p.name in ("cli.py", "safelog.py", "worker.py"):
            continue
        assert "sys.stdout" not in p.read_text(), p.name


def _exc_names(tree: ast.AST) -> set[str]:
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
    return names


def test_exceptions_never_formatted():
    for p in FILES:
        tree = _tree(p)
        exc_names = _exc_names(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) in ("str", "repr"):
                for a in node.args:
                    if isinstance(a, ast.Name) and a.id in exc_names:
                        raise AssertionError(f"{node.func.id}({a.id}) in {p.name}:{node.lineno}")
            if isinstance(node, ast.FormattedValue):
                v = node.value
                if isinstance(v, ast.Name) and v.id in exc_names:
                    raise AssertionError(f"f-string of {v.id} in {p.name}:{node.lineno}")
