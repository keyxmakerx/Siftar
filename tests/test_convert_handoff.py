"""The whole "Add" hand-off with the real converter as a real child process.

test_convert_service.py uses a pretend child, which is how beta 5 shipped
broken: the pretend child printed its answer differently from the real one.
Here nothing between the page's request and the self-test is pretend. The
child is started by ``start_child`` itself and runs the real ``siftar convert``,
its real output is read back, and the fetcher imports what it wrote. Only the
network's size is swapped (a tiny one with random weights; the published
model needs 9 GB of memory).

Needs torch, so it runs in the CI workflow "live" and is skipped elsewhere.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytest.importorskip("torch")
pytest.importorskip("safetensors")

from test_convert_service import FakeFetcher, roomy, state, tend  # noqa: E402
from test_hydra import LABELS, _tiny_source  # noqa: E402

import siftar.convert as convpkg  # noqa: E402
from siftar.convert import service as cs  # noqa: E402
from siftar.models import catalogue  # noqa: E402
from siftar.models import store as ms  # noqa: E402
from siftar.models.store import ModelStore  # noqa: E402
from siftar.scoring.selftest import run_self_test  # noqa: E402

# Runs in the child in place of "python -m siftar": the same command line,
# with this test's recipe and the tiny network.
CHILD = """
import functools, pathlib, sys
sys.path.insert(0, {tests!r})
from test_hydra import _tiny
import siftar.convert as pkg
from siftar.convert import hydra
pkg.RECIPES_DIR = pathlib.Path({recipes!r})
hydra.convert = functools.partial(hydra.convert, dims=_tiny())
from siftar.cli import main
assert sys.argv[1:3] == ["-m", "siftar"]
sys.exit(main(sys.argv[3:]))
"""


@pytest.fixture
def handoff(tmp_path, monkeypatch):
    src, rec = _tiny_source(tmp_path, LABELS)
    recipes = tmp_path / "recipes"
    recipes.mkdir()
    fields = {k: v for k, v in rec.model_dump().items() if v is not None}
    fields |= {"title": "Tiny tagger", "summary": "A generated test model."}
    fields |= {"name": "tiny-naflex", "out_bytes": 4096}
    (recipes / "tiny-1.toml").write_text("".join(f"{k} = {v!r}\n" for k, v in fields.items()))
    monkeypatch.setattr(convpkg, "RECIPES_DIR", recipes)

    child = tmp_path / "child.py"
    child.write_text(CHILD.format(tests=str(Path(__file__).parent), recipes=str(recipes)))
    python = tmp_path / "python"
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{child}" "$@"\n')
    python.chmod(0o755)
    monkeypatch.setattr(cs.sys, "executable", str(python))

    store = ModelStore(tmp_path / "models")
    store.ensure()
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv(cs.WORK_ENV, str(work))
    roomy(monkeypatch)
    converter = cs.Converter(work, store.sources, ram_need=0)
    return store, work, converter, src


def test_add_converts_imports_and_passes_its_self_test(handoff, conn):
    store, work, converter, src = handoff
    converter.beat(None)
    catalogue.request_add(store.root, "tiny-naflex")
    words, _ = tend(store, work, FakeFetcher(store, src.read_bytes()))
    assert words == {"tiny-naflex": ("converting", None)}

    assert converter.serve(rounds=1) == 1
    assert cs.read_status(work)["tiny-1"]["state"] == "converted"
    assert tend(store, work)[0] == {"tiny-naflex": ("fetched", None)}
    assert state(store)["state"] == "downloaded"
    assert cs.read_wants(work) == {} and not any((work / "out").iterdir())

    # The worker's side: record, verify again and self-test, as for any download.
    assert ms.sync_receipts(conn, store)["verified"] == 1
    m = store.get_manifest("tiny-naflex", "1.0.0")
    assert run_self_test(conn, store, m)["passed"]


def test_a_real_refusal_reaches_the_page_as_a_failed_check(handoff):
    store, work, converter, src = handoff
    converter.beat(None)
    catalogue.request_add(store.root, "tiny-naflex")
    tend(store, work, FakeFetcher(store, src.read_bytes()))
    # Same size, one byte changed after the fetcher checked it: the child refuses.
    f = store.sources / src.name
    data = bytearray(f.read_bytes())
    data[-1] ^= 1
    f.write_bytes(bytes(data))
    converter.serve(rounds=1)
    assert tend(store, work)[0] == {"tiny-naflex": ("failed", "check")}
    assert not store.manifest_path("tiny-naflex", "1.0.0").exists()
