"""Looking for new model versions. Runs in the fetcher, which has no database.

A manifest that names a branch to follow (``[source] track = "main"``) is
checked against Hugging Face: if the branch now points at a newer commit, a
new manifest is made for it (same files, same settings, version
``<version>+<commit>``), locked from the listing at that commit, and fetched
into the store like any other version. Nothing is switched on here: the
controller tests the new version and the operator decides (see switch.py).

The check writes ``check.json`` in the models folder, as counts and codes
only, so the controller can show when it last ran and what it found. The web
page asks for a check now by leaving a file in ``requests/``.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import json
import os
import shutil
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from pydantic import ValidationError

from .. import safelog
from ..config import Config, UpdatePolicy
from ..failures import SiftarError
from ..safelog import Event, Ref
from .fetcher import Fetcher, Refused
from .manifest import Manifest, ManifestError, dump_manifest

CHECK_DONE = Event("models.check")
UPDATE_FOUND = Event("models.update_found")

CHECK_FILE = "check.json"
REQUEST_DIR = "requests"
REQUEST_FILE = "check-now"
# Versions deleted on the page, with their commit: not to be fetched again.
REMOVED_FILE = "removed.json"
# Keep this much disk free after a download.
DISK_MARGIN = 1024**3


@dataclass
class CheckReport:
    at: str = ""
    followed: int = 0  # model names that follow a branch
    up_to_date: int = 0
    found: int = 0  # new upstream commits this run
    fetched: int = 0
    failed: int = 0
    skipped: int = 0  # e.g. not enough disk space
    codes: dict[str, int] = field(default_factory=dict)

    def fail(self, code: str) -> None:
        self.failed += 1
        self.codes[code] = self.codes.get(code, 0) + 1


def candidate_version(base: str, commit: str) -> str:
    """``1.2.0`` (or ``1.2.0+aaaa``) at commit ``bbbb…`` becomes ``1.2.0+bbbbbbbb``."""
    stem = base.split("+", 1)[0][:23]
    return f"{stem}+{commit[:8]}"


def followed(manifests: list[Manifest], store_root: Path) -> dict[str, Manifest]:
    """Per model name, the newest manifest that follows a branch."""
    out: dict[str, tuple[float, Manifest]] = {}
    for m in manifests:
        if m.source.track is None:
            continue
        p = store_root / "manifests" / f"{m.key}.toml"
        t = p.stat().st_mtime if p.exists() else 0.0
        if m.name not in out or t >= out[m.name][0]:
            out[m.name] = (t, m)
    return {k: v[1] for k, v in sorted(out.items())}


def _code(exc: BaseException) -> str:
    if isinstance(exc, Refused):
        return f"refused_{exc.why.value}"
    if isinstance(exc, ValidationError | ManifestError):
        return "manifest"
    if isinstance(exc, SiftarError):
        return str(exc.code.value)
    return "error"


def _candidate(base: Manifest, commit: str) -> Manifest:
    raw = base.model_dump(mode="json")
    raw["version"] = candidate_version(base.version, commit)
    raw["source"]["revision"] = commit
    for f in raw["files"]:
        f["sha256"] = None
        f["bytes"] = None
    return Manifest.model_validate(raw)


def check_for_updates(fetcher: Fetcher, *, now: Callable[[], str] | None = None) -> CheckReport:
    """Look for, lock and fetch new versions of every followed model."""
    store = fetcher.store
    store.ensure()
    rep = CheckReport()
    known = store.list_manifests()
    for name, base in followed(known, store.root).items():
        rep.followed += 1
        try:
            head = fetcher.head(base)
            same = [
                m
                for m in known
                if m.name == name
                and m.source.repo == base.source.repo
                and m.source.revision == head
            ]
            if not same and head in removed_commits(store.root, name):
                rep.up_to_date += 1
                continue
            if same:
                cand = same[0]
            else:
                cand = Manifest.model_validate(
                    fetcher.lock(_candidate(base, head)).model_dump(mode="json")
                )
                path = store.manifest_path(cand.name, cand.version)
                if path.exists():
                    raise ManifestError("version exists")
                tmp = path.with_suffix(".tmp")
                tmp.write_text(dump_manifest(cand))
                os.replace(tmp, path)
                known.append(cand)
                rep.found += 1
                safelog.emit(UPDATE_FOUND, model=Ref(name))
            final = store.final_dir(cand)
            if final.exists() and store.verify_dir(cand, final).ok:
                rep.up_to_date += 1
                continue
            need = sum(f.bytes or 0 for f in cand.files)
            if shutil.disk_usage(store.root).free < need + DISK_MARGIN:
                rep.skipped += 1
                rep.codes["disk_space"] = rep.codes.get("disk_space", 0) + 1
                continue
            res = fetcher.fetch(cand)
            if res.ok:
                rep.fetched += 1
            else:
                rep.fail("refused")
        except (SiftarError, ValidationError, ManifestError, OSError) as exc:
            rep.fail(_code(exc))
    rep.at = now() if now else _utcnow()
    _write_check(store.root, rep)
    safelog.emit(
        CHECK_DONE,
        followed=rep.followed,
        found=rep.found,
        fetched=rep.fetched,
        failed=rep.failed,
        skipped=rep.skipped,
    )
    return rep


def _utcnow() -> str:
    return _dt.datetime.now(_dt.UTC).isoformat(timespec="seconds")


def _write_check(root: Path, rep: CheckReport) -> None:
    path = root / CHECK_FILE
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(rep), sort_keys=True))
    os.replace(tmp, path)


def read_check(root: Path) -> dict[str, object] | None:
    """The last check's counts, or None. Anything unexpected is dropped."""
    try:
        raw = json.loads((root / CHECK_FILE).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("at"), str):
        return None
    out: dict[str, object] = {"at": raw["at"][:32]}
    for k in ("followed", "up_to_date", "found", "fetched", "failed", "skipped"):
        v = raw.get(k)
        out[k] = v if isinstance(v, int) else 0
    codes = raw.get("codes")
    out["codes"] = (
        {str(k)[:40]: v for k, v in codes.items() if isinstance(v, int)}
        if isinstance(codes, dict)
        else {}
    )
    return out


def _read_removed(root: Path) -> dict[str, dict[str, str]]:
    """Per model name: the deleted versions, each with its commit."""
    try:
        raw = json.loads((root / REMOVED_FILE).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        str(n): {str(v): str(c) for v, c in vs.items()}
        for n, vs in raw.items()
        if isinstance(vs, dict)
    }


def _write_removed(root: Path, doc: dict[str, dict[str, str]]) -> None:
    path = root / REMOVED_FILE
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, sort_keys=True))
    os.replace(tmp, path)


def removed_commits(root: Path, name: str) -> set[str]:
    return set(_read_removed(root).get(name, {}).values())


def note_removed(root: Path, m: Manifest) -> None:
    """A followed version was deleted: don't fetch that commit again by itself."""
    doc = _read_removed(root)
    doc.setdefault(m.name, {})[m.version] = m.source.revision
    _write_removed(root, doc)


def forget_removed(root: Path, name: str, version: str | None = None) -> None:
    """It was added again (or, with no version, the model isn't followed any more)."""
    doc = _read_removed(root)
    if name not in doc or (version is not None and version not in doc[name]):
        return
    if version is not None:
        doc[name].pop(version)
    if version is None or not doc[name]:
        doc.pop(name)
    _write_removed(root, doc)


def request_path(root: Path) -> Path:
    return root / REQUEST_DIR / REQUEST_FILE


def request_check(root: Path) -> None:
    """Ask the fetcher to check now (the web page's "Check for updates")."""
    p = request_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(_utcnow())


def _last_check_epoch(root: Path) -> float:
    c = read_check(root)
    if c is None:
        return 0.0
    try:
        return _dt.datetime.fromisoformat(str(c["at"])).timestamp()
    except ValueError:
        return 0.0


def watch(
    cfg: Config,
    make_fetcher: Callable[[], Fetcher],
    *,
    poll_s: float = 30.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
    rounds: int | None = None,
) -> int:
    """The fetcher's loop: check on schedule (unless updates are off) and on request.

    Returns the number of checks made (``rounds`` limits the loop, for tests).
    """
    root = cfg.models.dir
    every = cfg.models.check_every_h * 3600.0
    last = _last_check_epoch(root)
    checks = 0
    n = 0
    while rounds is None or n < rounds:
        n += 1
        asked = request_path(root).exists()
        due = cfg.models.update_policy is not UpdatePolicy.OFF and clock() - last >= every
        from . import catalogue
        from .delete import take_deletes
        from .store import ModelStore

        # "Delete" on the web page comes first: it may make room for the rest.
        take_deletes(ModelStore(root))
        # Then "Add models": add and download those.

        if catalogue.requested(root):
            with make_fetcher() as f:
                catalogue.fetch_requested(f, catalogue.take_requests(f.store))
        # Converted models (Hydra): hand over to the converter service, then
        # import what it made. Cheap when there is nothing to do.
        from ..convert import service as conv

        with contextlib.suppress(OSError):
            catalogue.note_conversions(
                root,
                conv.tend(
                    ModelStore(root),
                    make_fetcher,
                    publish=lambda w: catalogue.note_conversions(root, w),
                ),
            )
        if asked or due:
            with contextlib.suppress(OSError):
                request_path(root).unlink()
            with make_fetcher() as f:
                check_for_updates(f)
            last = clock()
            checks += 1
        if rounds is None or n < rounds:
            sleep(poll_s)
    return checks
