"""Editing the rules file from the web page.

The page sends the whole list of rules. Siftar checks it with the rules model
(the same checks ``siftar rules check`` uses), compares it with the file on
disk, and only then writes:

* **Check first.** :func:`check` is the dry run of a save: it changes
  nothing and returns problems (fixed codes, never server text) and counts of
  what the save would change.
* **No lost edits.** A save names the version of the file the page started
  from. If the file changed on disk since (someone edited it by hand), the
  save is refused.
* **Backup and ledger.** The file being replaced is copied into the data
  folder first, and every save gets a row in ``rules_saves`` (hashes and
  counts only) plus a line in the audit table.
* **Undo.** :func:`undo` puts the backed-up file back, but only while the
  file is still the one that save wrote. An undo is a save of its own, so it
  can be undone too.
* **Trash stays gated.** A new or changed trash rule is refused while
  ``rules.allow_trash`` is off. Writing a trash rule for real still needs the
  server's name typed, as before.

Tag pickers suggest only the tag paths in the operator's own mapping file,
and a tag whose group is not in the mapping is refused.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import tomllib
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .. import safelog
from ..config import Config
from ..db import tx, utcnow
from ..safelog import Event
from .model import AlbumRule, Duplicates, Rule, Rules, load_rules

SAVED = Event("rules.file.saved")
RESTORED = Event("rules.file.restored")

BACKUP_DIR = "rules-backups"
MAX_FILE_BYTES = 512 * 1024

# Problem codes the page turns into plain words. Fixed in code, never data.
CODES = frozenset(
    {
        "title",  # missing, too long or odd characters
        "title_taken",  # two rules with the same name
        "needs_tags",  # no "any" or "all" tags
        "tag_format",  # not like Group/Name
        "tag_group_unknown",  # the group isn't in the operator's mapping
        "type",
        "album_name",
        "rating_range",
        "share_range",  # a video share outside 0 to 1
        "needs_action",
        "trash_alone",  # trash goes in a rule of its own
        "trash_off",  # a new or changed trash rule while allow_trash is off
        "not_a_rule",  # unknown fields or wrong shapes
        "too_many",
        # Album clean-ups ([[albums]] and [duplicates]).
        "album_action",  # one of rename, merge or adopt, with its new name
        "album_allow",  # merge and adopt need "I understand" ticked
        "album_link",  # not an Immich album link or id
        "album_twice",  # one old album going two places, or a name adopted twice
        "album_loop",  # names that go round in a loop
        # Conditions on more than tags.
        "person_link",  # not a person's Immich link or id
        "person_server",  # people without a server Siftar knows
        "place_name",
        "camera_name",
        "date_format",
        "date_order",  # the first day is after the last
        "trash_more",  # a trash rule on people, places or "in no album"
        "duplicates_choice",  # stack them, or an album: one of the two
    }
)
FIELDS = frozenset(
    {"title", "all", "any", "none", "type", "share", "album", "rating", "then"}
    | {"people", "places", "cameras", "taken"}
)
_MORE = {
    "people": ("person_link", "people"),
    "server": ("person_server", "people"),
    "places": ("place_name", "places"),
    "cameras": ("camera_name", "cameras"),
    "taken_from": ("date_format", "taken"),
    "taken_to": ("date_format", "taken"),
}


class EditRefused(Exception):  # noqa: N818 - reads better at the call site
    """A save or undo that Siftar won't do. ``code`` is fixed text."""

    def __init__(self, code: str, problems: list[dict[str, Any]] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.problems = problems or []


def _sha(data: bytes | None) -> str | None:
    return None if data is None else hashlib.sha256(data).hexdigest()


def version_of(data: bytes | None) -> str | None:
    """The same version string the rules job uses (``rules_version``)."""
    return None if data is None else "rules-" + hashlib.sha256(data).hexdigest()[:16]


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def vocab(cfg: Config) -> dict[str, Any]:
    """Tag paths for the pickers: only what the operator's mapping file names."""
    from ..tagging.vocab import load_mapping

    try:
        m = load_mapping(cfg.tagging.mapping)
    except (OSError, ValueError):
        return {"present": False, "tags": [], "groups": []}
    return {
        "present": True,
        "tags": sorted({x.tag for x in m.labels}),
        "groups": sorted(m.families),
    }


# -- checking ------------------------------------------------------------------


def _problem(e: dict[str, Any], raw: dict[str, Any]) -> tuple[str, str | None]:
    loc = [str(p) for p in e.get("loc", ())]
    kind = e.get("type", "")
    if kind == "value_error" and not loc:
        return "trash_more", "then"
    if kind == "extra_forbidden" or not loc:
        return "not_a_rule", None
    if loc[0] == "title":
        return "title", "title"
    if loc[0] == "enabled":
        return "not_a_rule", None
    if loc[0] == "when":
        if len(loc) == 1:
            if kind != "value_error":
                return "not_a_rule", None
            w = raw.get("when") if isinstance(raw.get("when"), dict) else {}
            if not (w.get("any") or w.get("all")):
                return "needs_tags", "any"
            if bool(w.get("people")) != bool(w.get("server")):
                return "person_server", "people"
            return "date_order", "taken"
        if loc[1] in _MORE:
            return _MORE[loc[1]]
        if loc[1] in ("all", "any", "none"):
            return "tag_format", loc[1]
        if loc[1] == "type":
            return "type", "type"
        if loc[1] == "share":
            return "share_range", "share"
        return "not_a_rule", None
    if loc[0] == "then":
        if len(loc) == 1:
            if kind != "value_error":
                return "not_a_rule", None
            then = raw.get("then") if isinstance(raw.get("then"), dict) else {}
            return ("trash_alone" if then.get("trash") else "needs_action"), "then"
        if loc[1] == "album":
            return "album_name", "album"
        if loc[1] == "rating":
            return "rating_range", "rating"
        return "not_a_rule", "then"
    return "not_a_rule", None


def _same(a: Rule, b: Rule) -> bool:
    return a.model_dump() == b.model_dump()


def check(cfg: Config, body: dict[str, Any]) -> dict[str, Any]:
    """The dry run of a save: problems and counts, nothing written."""
    current_bytes = _read(cfg.rules.file)
    current: Rules | None = None
    if current_bytes is not None:
        try:
            current = load_rules(cfg.rules.file)
        except (OSError, ValueError):
            current = None  # a broken file can still be replaced from the page
    raw_rules = body.get("rules")
    problems: list[dict[str, Any]] = []
    if not isinstance(raw_rules, list):
        return {"ok": False, "problems": [{"rule": None, "code": "not_a_rule"}], "summary": None}
    if len(raw_rules) > 500:
        return {"ok": False, "problems": [{"rule": None, "code": "too_many"}], "summary": None}

    parsed: list[Rule] = []
    for i, raw in enumerate(raw_rules):
        if not isinstance(raw, dict):
            problems.append({"rule": i, "code": "not_a_rule"})
            continue
        try:
            parsed.append(Rule.model_validate(raw))
        except ValidationError as exc:
            seen: set[tuple[str, str | None]] = set()
            for e in exc.errors():
                seen.add(_problem(dict(e), raw))
            for code, field in sorted(seen, key=lambda x: (x[0], x[1] or "")):
                problems.append({"rule": i, "code": code, "field": field})
            parsed.append(None)  # type: ignore[arg-type]  # keeps indexes lined up

    v = vocab(cfg)
    groups = set(v["groups"])
    servers = {i.name for i in cfg.instances}
    titles: dict[str, int] = {}
    old_trash = [r for r in (current.rules if current else []) if r.then.trash and r.enabled]
    for i, r in enumerate(parsed):
        if r is None:
            continue
        key = r.title.casefold()
        if key in titles:
            problems.append({"rule": i, "code": "title_taken", "field": "title"})
        titles.setdefault(key, i)
        if v["present"]:
            for field in ("all", "any", "none"):
                if any(t.split("/", 1)[0] not in groups for t in getattr(r.when, field)):
                    problems.append({"rule": i, "code": "tag_group_unknown", "field": field})
        if r.when.server is not None and r.when.server not in servers:
            problems.append({"rule": i, "code": "person_server", "field": "people"})
        if (
            r.then.trash
            and r.enabled
            and not cfg.rules.allow_trash
            and not any(_same(r, o) for o in old_trash)
        ):
            problems.append({"rule": i, "code": "trash_off", "field": "then"})

    albums, dups = _album_parts(body, current, problems)

    stack_s = body.get("stack_within_s", current.stack_within_s if current else 10)
    new: Rules | None = None
    if not problems:
        try:
            new = Rules(
                album_prefix=current.album_prefix if current else "Siftar: ",
                stack_within_s=stack_s,
                rules=parsed,
                albums=albums,
                duplicates=dups,
            )
        except ValidationError as exc:
            msgs = " ".join(str(e.get("msg", "")) for e in exc.errors())
            if "loop" in msgs:
                problems.append({"album": None, "code": "album_loop"})
            elif "twice" in msgs:
                problems.append({"album": None, "code": "album_twice"})
            else:
                problems.append({"rule": None, "code": "not_a_rule"})
    summary = _summary(current, new) if new is not None else None
    return {
        "ok": not problems,
        "problems": problems,
        "summary": summary,
        "version": version_of(current_bytes),
        "_rules": new,
    }


def _album_problem(e: dict[str, Any]) -> tuple[str, str | None]:
    loc = [str(p) for p in e.get("loc", ())]
    msg = str(e.get("msg", ""))
    if e.get("type") == "extra_forbidden":
        return "not_a_rule", None
    if loc and loc[0] == "adopt":
        return "album_link", "adopt"
    if loc and loc[0] in ("rename", "to", "into", "name", "merge"):
        return "album_name", loc[0]
    if "allow" in msg:
        return "album_allow", "allow"
    return "album_action", None


def _album_parts(
    body: dict[str, Any], current: Rules | None, problems: list[dict[str, Any]]
) -> tuple[list[AlbumRule], Duplicates | None]:
    """Album clean-ups from the page, or the file's own when the page sent none."""
    if "albums" not in body:
        albums = list(current.albums) if current else []
    else:
        raw = body.get("albums")
        albums = []
        if not isinstance(raw, list) or len(raw) > 100:
            problems.append({"album": None, "code": "too_many" if raw else "not_a_rule"})
            raw = []
        for i, a in enumerate(raw):
            if not isinstance(a, dict):
                problems.append({"album": i, "code": "not_a_rule"})
                continue
            try:
                albums.append(AlbumRule.model_validate(a))
            except ValidationError as exc:
                seen = {_album_problem(dict(e)) for e in exc.errors()}
                for code, field in sorted(seen, key=lambda x: (x[0], x[1] or "")):
                    problems.append({"album": i, "code": code, "field": field})
    if "duplicates" not in body:
        return albums, current.duplicates if current else None
    raw_d = body.get("duplicates")
    if raw_d is None:
        return albums, None
    try:
        return albums, Duplicates.model_validate(raw_d)
    except ValidationError:
        problems.append({"album": None, "code": "duplicates_choice", "field": "duplicates"})
        return albums, None


def _summary(old: Rules | None, new: Rules) -> dict[str, int]:
    before = (
        {r.title.casefold(): (i, r) for i, r in reversed(list(enumerate(old.rules)))} if old else {}
    )
    after = {r.title.casefold(): (i, r) for i, r in enumerate(new.rules)}
    added = sum(1 for k in after if k not in before)
    removed = sum(1 for k in before if k not in after)
    changed = sum(1 for k, (_, r) in after.items() if k in before and not _same(r, before[k][1]))
    # Moved: rules kept from before whose order among the kept ones changed.
    kept_old = [k for k, _ in sorted(before.items(), key=lambda x: x[1][0]) if k in after]
    kept_new = [k for k, _ in sorted(after.items(), key=lambda x: x[1][0]) if k in before]
    moved = sum(1 for a, b in zip(kept_old, kept_new, strict=True) if a != b)
    return {
        "rules": len(new.rules),
        "added": added,
        "removed": removed,
        "changed": changed,
        "moved": moved,
        "off": sum(1 for r in new.rules if not r.enabled),
        "trash_rules": sum(1 for r in new.rules if r.then.trash and r.enabled),
        "settings_changed": int(old is not None and old.stack_within_s != new.stack_within_s),
        "album_rules": len(new.albums),
        "album_rules_changed": int(
            [a.model_dump() for a in (old.albums if old else [])]
            != [a.model_dump() for a in new.albums]
        ),
        "duplicates_changed": int((old.duplicates if old else None) != new.duplicates),
    }


# -- writing the file ------------------------------------------------------------


def _s(v: str) -> str:
    # A TOML basic string. JSON string escapes are valid TOML escapes.
    return json.dumps(v, ensure_ascii=False)


def _val(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int | float):
        return repr(v)
    if isinstance(v, str):
        return _s(v)
    if isinstance(v, list):
        return "[" + ", ".join(_val(x) for x in v) + "]"
    raise TypeError("unsupported value")


def _table(d: dict[str, Any]) -> str:
    return "{ " + ", ".join(f"{k} = {_val(v)}" for k, v in d.items()) + " }"


def dump(rules: Rules) -> str:
    """The rules as TOML, in the same layout as rules.example.toml."""
    lines = [
        "# Siftar rules. Written by Siftar's web page; the file it replaced is kept",
        "# in the data folder under rules-backups/, and undo on the Rules page puts",
        "# it back. You can still edit it by hand; the page then asks you to load",
        "# the new file before it saves again.",
        "",
        f"album_prefix = {_s(rules.album_prefix)}",
        f"stack_within_s = {_val(rules.stack_within_s)}",
    ]
    for r in rules.rules:
        when = r.when.model_dump(exclude_none=True, exclude_defaults=True)
        then = r.then.model_dump(exclude_none=True)
        lines += ["", "[[rules]]", f"title = {_s(r.title)}"]
        if not r.enabled:
            lines.append("enabled = false")
        lines += [f"when = {_table(when)}", f"then = {_table(then)}"]
    for a in rules.albums:
        lines += ["", "[[albums]]"]
        d = a.model_dump(exclude_none=True, exclude_defaults=True)
        if not a.enabled:
            d["enabled"] = False
        for k in ("rename", "to", "merge", "into", "adopt", "name", "allow", "enabled"):
            if k in d:
                lines.append(f"{k} = {_val(d[k])}")
    if rules.duplicates is not None:
        lines += ["", "[duplicates]"]
        d = rules.duplicates.model_dump(exclude_none=True)
        for k in ("stack", "album", "enabled"):
            if k in d and not (k == "enabled" and d[k]):
                lines.append(f"{k} = {_val(d[k])}")
    return "\n".join(lines) + "\n"


def _atomic_write(path: Path, data: bytes) -> None:
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o640
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".rules-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _backup(cfg: Config, save_id: int, data: bytes | None) -> str | None:
    if data is None:
        return None
    d = cfg.siftar.data_dir / BACKUP_DIR
    d.mkdir(mode=0o700, exist_ok=True)
    name = f"{save_id:06d}.toml"
    p = d / name
    with p.open("xb") as fh:
        fh.write(data)
    p.chmod(0o600)
    return name


def _count(data: bytes | None) -> int:
    if data is None:
        return 0
    try:
        return len(tomllib.loads(data.decode()).get("rules", []))
    except (ValueError, UnicodeDecodeError):
        return 0


def _replace(
    conn: sqlite3.Connection,
    cfg: Config,
    kind: str,
    old: bytes | None,
    new: bytes | None,
) -> int:
    """Back up ``old``, put ``new`` in place (None: no file), record it. Returns the save id."""
    path = cfg.rules.file
    if new is not None and len(new) > MAX_FILE_BYTES:
        raise EditRefused("too_many")
    with tx(conn):
        cur = conn.execute(
            "INSERT INTO rules_saves(at, kind, before_sha, after_sha, rules_before, rules_after)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (utcnow(), kind, _sha(old), _sha(new) or "", _count(old), _count(new)),
        )
        save_id = int(cur.lastrowid)
        try:
            name = _backup(cfg, save_id, old)
            if new is None:
                path.unlink(missing_ok=True)
            else:
                _atomic_write(path, new)
        except OSError:
            raise EditRefused("rules_readonly") from None
        conn.execute("UPDATE rules_saves SET backup = ? WHERE id = ?", (name, save_id))
        conn.execute(
            "INSERT INTO audit(at, actor, action, job_id) VALUES (?, 'api', ?, NULL)",
            (utcnow(), f"rules.{kind}"),
        )
    return save_id


def save(conn: sqlite3.Connection, cfg: Config, body: dict[str, Any]) -> int:
    """Check, then write the rules file. Returns the save id."""
    res = check(cfg, body)
    if not res["ok"]:
        raise EditRefused("rule_invalid", res["problems"])
    if body.get("base") != res["version"]:
        raise EditRefused("rules_changed_on_disk")
    new: Rules = res["_rules"]
    text = dump(new).encode()
    # Safety rail: what goes on disk must read back as exactly these rules.
    if Rules.model_validate(tomllib.loads(text.decode())) != new:
        raise EditRefused("not_a_rule")
    old = _read(cfg.rules.file)
    if old == text:
        raise EditRefused("no_change")
    save_id = _replace(conn, cfg, "save", old, text)
    s = res["summary"]
    safelog.emit(
        SAVED,
        save=save_id,
        rules=s["rules"],
        added=s["added"],
        removed=s["removed"],
        changed=s["changed"],
        moved=s["moved"],
    )
    return save_id


def link_job(conn: sqlite3.Connection, save_id: int, job_id: int) -> None:
    with tx(conn):
        conn.execute("UPDATE rules_saves SET job_id = ? WHERE id = ?", (job_id, save_id))


def undo(conn: sqlite3.Connection, cfg: Config, save_id: int) -> int:
    """Put back the file a save replaced. Returns the new save id."""
    row = conn.execute("SELECT * FROM rules_saves WHERE id = ?", (save_id,)).fetchone()
    if row is None:
        raise KeyError(save_id)
    if row["undone_by"] is not None:
        raise EditRefused("already_undone")
    current = _read(cfg.rules.file)
    if (_sha(current) or "") != row["after_sha"]:
        # Changed since (by hand or a later save): leave it alone.
        raise EditRefused("rules_changed_since")
    old: bytes | None = None
    if row["before_sha"] is not None:
        try:
            old = (cfg.siftar.data_dir / BACKUP_DIR / row["backup"]).read_bytes()
        except (OSError, TypeError):
            raise EditRefused("backup_missing") from None
        if _sha(old) != row["before_sha"]:
            raise EditRefused("backup_missing")
    new_id = _replace(conn, cfg, "undo", current, old)
    with tx(conn):
        conn.execute("UPDATE rules_saves SET undone_by = ? WHERE id = ?", (new_id, save_id))
    safelog.emit(RESTORED, save=new_id, undone=save_id)
    return new_id


def saves(conn: sqlite3.Connection, cfg: Config, limit: int = 10) -> list[dict[str, Any]]:
    current = _sha(_read(cfg.rules.file)) or ""
    rows = conn.execute("SELECT * FROM rules_saves ORDER BY id DESC LIMIT ?", (limit,))
    return [
        {
            "id": r["id"],
            "at": r["at"],
            "kind": r["kind"],
            "rules_before": r["rules_before"],
            "rules_after": r["rules_after"],
            "undone_by": r["undone_by"],
            "job": r["job_id"],
            "can_undo": r["undone_by"] is None and r["after_sha"] == current,
        }
        for r in rows
    ]
