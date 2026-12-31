"""Command line interface.

Every command prints JSON with counts, states and ids only, so its output is
as safe to share as the logs.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from . import __version__, safelog
from .config import Config, load
from .db import connect, kv_set, migrate, tx, utcnow
from .failures import SiftarError
from .instances import make_client, pin
from .inventory import run_inventory
from .models import store as mstore
from .models.fetcher import Fetcher
from .models.manifest import dump_manifest
from .rails import PAUSE_KV
from .safelog import Event, Level
from .tagging.job import DryRunRequired, TagsUnanswered, check_mapping, run_tag_job
from .tagging.undo import run_undo
from .tagging.vocab import load_mapping

CLI_ERROR = Event("cli.error", Level.ERROR)
CONVERT_STEP = Event("convert.step")


def _out(obj: Any) -> None:
    sys.stdout.write(json.dumps(obj, sort_keys=True, indent=2) + "\n")


def _open(cfg: Config):  # noqa: ANN202
    cfg.siftar.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    conn = connect(cfg.db_path)
    migrate(conn, backup_dir=cfg.siftar.data_dir / "backups")
    return conn


def _with_saved_servers(cfg: Config) -> Config:
    """Add the Immich servers saved on the web page, when the database exists."""
    if not cfg.db_path.exists():
        return cfg
    from .server_settings import effective

    conn = connect(cfg.db_path)
    try:
        return effective(cfg, conn)
    finally:
        conn.close()


def cmd_check_config(cfg: Config, args: argparse.Namespace) -> int:
    _out(
        {
            "instances": len(cfg.instances),
            "roles": sorted({r.value for i in cfg.instances for r in i.roles}),
            "batch_size": cfg.siftar.batch_size,
            "max_writes_per_run": cfg.rails.max_writes_per_run,
        }
    )
    return 0


def cmd_migrate(cfg: Config, args: argparse.Namespace) -> int:
    conn = _open(cfg)
    _out({"schema_version": conn.execute("PRAGMA user_version").fetchone()[0]})
    return 0


def cmd_status(cfg: Config, args: argparse.Namespace) -> int:
    conn = _open(cfg)
    jobs = [
        {
            "id": r["id"],
            "kind": r["kind"],
            "instance": r["instance"],
            "mode": r["mode"],
            "state": r["state"],
            "pause_reason": r["pause_reason"],
            "batch": r["batch"],
            "counters": json.loads(r["counters"]),
        }
        for r in conn.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 20")
    ]
    assets: dict[str, dict[str, int]] = {}
    for r in conn.execute(
        "SELECT instance, status, COUNT(*) AS n FROM assets GROUP BY instance, status"
    ):
        assets.setdefault(r["instance"], {})[r["status"]] = r["n"]
    paused = conn.execute("SELECT value FROM kv WHERE key = ?", (PAUSE_KV,)).fetchone()
    _out({"paused": bool(paused and paused[0] == "1"), "assets": assets, "jobs": jobs})
    return 0


def cmd_pause(cfg: Config, args: argparse.Namespace) -> int:
    conn = _open(cfg)
    with tx(conn):
        kv_set(conn, PAUSE_KV, "1" if args.command == "pause" else None)
    _out({"paused": args.command == "pause"})
    return 0


def cmd_auth(cfg: Config, args: argparse.Namespace) -> int:
    from .auth import store as auth_store

    conn = _open(cfg)
    if args.auth_command == "reset":
        if not args.yes:
            _out({"error": "confirm_with_yes"})
            return 2
        auth_store.reset_all(conn)
        with tx(conn):
            conn.execute(
                "INSERT INTO audit(at, actor, action, job_id)"
                " VALUES (?, 'cli', 'auth.reset', NULL)",
                (utcnow(),),
            )
        _out({"reset": True, "next": "open the web page to set up sign-in again"})
        return 0
    if args.auth_command == "unlock":
        with tx(conn):
            auth_store.clear_failures(conn)
            conn.execute(
                "INSERT INTO audit(at, actor, action, job_id)"
                " VALUES (?, 'cli', 'auth.unlock', NULL)",
                (utcnow(),),
            )
        _out({"unlocked": True})
        return 0
    _out(auth_store.summary(conn))
    return 0


def cmd_pin(cfg: Config, args: argparse.Namespace) -> int:
    conn = _open(cfg)
    inst = cfg.instance(args.instance)
    with make_client(cfg, inst) as client:
        pin(conn, inst.name, client.identity())
        _out({"pinned": inst.name, "permissions": client.key_permissions()})
    return 0


def cmd_inventory(cfg: Config, args: argparse.Namespace) -> int:
    conn = _open(cfg)
    inst = cfg.instance(args.instance)
    with make_client(cfg, inst) as client:
        job_id, result = run_inventory(conn, cfg, inst.name, client, job_id=args.resume)
    _out(
        {
            "job": job_id,
            "state": result.state.value,
            "reason": result.reason.value if result.reason else None,
            "counts": result.report.counts(),
        }
    )
    return 0 if result.state.value == "done" else 2


def _job_out(job_id: int, result) -> int:  # noqa: ANN001
    _out(
        {
            "job": job_id,
            "state": result.state.value,
            "reason": result.reason.value if result.reason else None,
            "counts": result.report.counts(),
        }
    )
    return 0 if result.state.value == "done" else 2


def cmd_tag(cfg: Config, args: argparse.Namespace) -> int:
    sc = args.tag_command
    if sc == "check-mapping":
        path = args.mapping or cfg.tagging.mapping
        _out(check_mapping(load_mapping(path)))
        return 0
    conn = _open(cfg)
    inst = cfg.instance(args.instance)
    with make_client(cfg, inst) as client:
        if sc == "undo":
            job_id, result = run_undo(conn, cfg, inst.name, client, args.job, live=args.live)
            return _job_out(job_id, result)
        try:
            job_id, result = run_tag_job(
                conn,
                cfg,
                inst.name,
                client,
                live=sc == "apply",
                mapping_path=args.mapping,
                job_id=args.resume,
                force_shift=getattr(args, "accept_shift", False),
            )
        except (DryRunRequired, TagsUnanswered) as exc:
            _out({"error": exc.code.value})
            return 2
    return _job_out(job_id, result)


def _split_key(key: str) -> tuple[str, str]:
    name, _, version = key.partition("@")
    if not name or not version:
        raise KeyError("use name@version")
    return name, version


def cmd_models(cfg: Config, args: argparse.Namespace) -> int:
    store = mstore.ModelStore(cfg.models.dir)
    sub = args.models_command
    if sub == "add":
        m = store.add_manifest(args.manifest)
        _out({"added": m.key, "locked": m.locked})
        return 0
    if sub == "lock":
        # Network: run in the fetcher role. Writes the locked manifest back.
        name, version = _split_key(args.key)
        m = store.get_manifest(name, version)
        with Fetcher(store) as f:
            locked = f.lock(m)
        store.manifest_path(name, version).write_text(dump_manifest(locked))
        _out({"locked": locked.key, "files": len(locked.files)})
        return 0
    if sub == "fetch":
        # Network: run in the fetcher role. Never opens the database.
        # Converted models are made locally (siftar models import), never downloaded.
        todo = [
            m
            for m in store.list_manifests()
            if args.key in (None, m.key) and not m.source.converted
        ]
        results = {}
        with Fetcher(store) as f:
            for m in todo:
                if store.final_dir(m).exists() and store.verify_dir(m, store.final_dir(m)).ok:
                    results[m.key] = "present"
                    continue
                rep = f.fetch(m)
                results[m.key] = "ok" if rep.ok else "refused"
        _out({"fetched": results})
        return 0 if all(v != "refused" for v in results.values()) else 2
    if sub == "catalogue":
        # No network and no database: lists the starter models, or adds one's manifest.
        from .models import catalogue

        if args.action == "add":
            if not args.name:
                _out({"error": "name_required"})
                return 2
            try:
                m = catalogue.add(store, args.name)
            except catalogue.NotInCatalogue:
                _out({"error": "not_in_catalogue"})
                return 2
            _out({"added": m.key, "next": "siftar models fetch " + m.key})
            return 0
        rows = []
        for e in catalogue.entries():
            m = e.manifest
            added = store.manifest_path(m.name, m.version).exists()
            fetched = added and store.final_dir(m).exists()
            rows.append({**e.card(), "added": added, "downloaded": fetched})
        _out({"catalogue": rows})
        return 0
    if sub in ("check", "watch"):
        # Network: run in the fetcher role. Never opens the database.
        from .models.update import check_for_updates, watch

        if sub == "watch":
            watch(cfg, lambda: Fetcher(store))
            return 0
        with Fetcher(store) as f:
            rep = check_for_updates(f)
        _out(
            {
                "followed": rep.followed,
                "found": rep.found,
                "fetched": rep.fetched,
                "failed": rep.failed,
                "skipped": rep.skipped,
            }
        )
        return 0 if not rep.failed else 2
    if sub == "fetch-source":
        # Network: run in the fetcher role. Downloads a converter recipe's one
        # pinned safetensors file into <models>/sources; never opens the database.
        from .convert import ConvertError, load_recipe

        try:
            recipe = load_recipe(args.recipe)
        except ConvertError:
            _out({"error": "unknown_recipe"})
            return 2
        with Fetcher(store) as f:
            path = f.fetch_source(recipe)
        _out({"fetched": recipe.filename, "next": f"convert {args.recipe}"})
        return 0 if path is not None else 2
    if sub == "import":
        # Run in the fetcher role: it is the only one that may write the store.
        # Never opens the database (the fetcher has none): it leaves a receipt,
        # and the worker or "models test" re-verifies and records the model.
        try:
            m, res = store.import_converted(args.folder)
        except mstore.ModelError as e:
            _out({"error": "import_refused", "code": e.code.value})
            return 2
        except OSError:
            _out({"error": "io", "hint": "run it in the fetcher: the store is read-only elsewhere"})
            return 2
        if res.ok:
            store.write_receipt(m, files=res.files, nbytes=res.bytes)
        _out(
            {
                "imported": m.key,
                "ok": res.ok,
                "problems": len(res.problems),
                "next": f"siftar models test {m.key}" if res.ok else None,
            }
        )
        return 0 if res.ok else 2
    conn = _open(cfg)
    if sub == "sync":
        _out(mstore.sync_receipts(conn, store))
        return 0
    if sub in ("tend", "updates", "switch", "undo-switch", "keep"):
        return _models_update(cfg, conn, args)
    if sub == "list":
        rows = {
            f"{r['name']}@{r['version']}": r["status"]
            for r in conn.execute("SELECT name, version, status FROM models ORDER BY name, version")
        }
        for m in store.list_manifests():
            rows.setdefault(m.key, "not_fetched" if m.locked else "unlocked")
        _out({"models": rows})
        return 0
    name, version = _split_key(args.key) if sub != "rollback" else (args.key, "")
    if sub == "test":
        from .scoring.job import make_scorer
        from .scoring.scorer import pick_backend
        from .scoring.selftest import run_self_test

        # Record anything the fetcher stored since the worker last looked
        # (a fresh import or download), so it can be tested straight away.
        mstore.sync_receipts(conn, store)
        if not store.manifest_path(name, version).is_file():
            _out({"error": "not_in_store", "next": "siftar models import <folder> (fetcher)"})
            return 2
        m = store.get_manifest(name, version)
        if m.task.value in ("caption", "speech"):
            from .models.switch import _test_caption

            ok = _test_caption(conn, store, m)
            # The captioner service tests it on generated pictures when it starts it.
            _out({"tested": m.key, "files_ok": ok})
            return 0 if ok else 2
        if m.task.value == "ocr":
            from .ocr.selftest import run_ocr_self_test

            res = run_ocr_self_test(conn, store, m)
            _out({"tested": m.key, **res})
            return 0 if res["passed"] else 2
        try:
            sc = make_scorer(
                store, m, backend=pick_backend(conn, cfg, name), threads=cfg.accel.cpu_threads
            )
        except SiftarError:
            sc = None
        res = run_self_test(conn, store, m, images=args.images, scorer=sc)
        _out({"tested": m.key, **res})
        return 0 if res["passed"] else 2
    if sub == "activate":
        mstore.activate(conn, name, version)
    elif sub == "hold":
        mstore.hold(conn, name, version)
    elif sub == "rollback":
        _out({"active": mstore.rollback(conn, name)})
        return 0
    _out({sub: f"{name}@{version}"})
    return 0


def _models_update(cfg: Config, conn, args: argparse.Namespace) -> int:  # noqa: ANN001
    from .models import switch as msw

    sub = args.models_command
    try:
        if sub == "tend":
            _out(msw.tend(conn, cfg))
        elif sub == "updates":
            _out(msw.overview(conn, cfg))
        elif sub == "switch":
            name, version = _split_key(args.key)
            if not args.live:
                jid, p = msw.plan_switch(conn, cfg, name, version, actor="cli")
                _out({"job": jid, "mode": "dry_run", "preview": p})
            else:
                _out({"job": msw.switch(conn, cfg, name, version, actor="cli"), "mode": "live"})
        elif sub == "undo-switch":
            _out(msw.undo_switch(conn, cfg, args.job, live=args.live, actor="cli"))
        else:
            name, version = _split_key(args.key)
            _out(msw.keep_current(conn, cfg, name, version, undo=args.undo, actor="cli"))
    except msw.SwitchRefused as exc:
        _out({"refused": exc.why.value})
        return 2
    return 0


def cmd_rules(cfg: Config, args: argparse.Namespace) -> int:
    from .rules.job import ConfirmRequired as RulesConfirm
    from .rules.job import DryRunRequired as RulesDryRun
    from .rules.job import check_rules, run_rules_job
    from .rules.model import load_rules

    sc = args.rules_command
    if sc == "check":
        try:
            found = load_rules(args.file or cfg.rules.file)
        except ValidationError as exc:
            # Where it is wrong, without a key that isn't Siftar's: it may be a name.
            _out(
                {
                    "invalid": [
                        ".".join(str(p) for p in e["loc"][: -1 if odd else None])
                        for e in exc.errors()
                        for odd in [e["type"] == "extra_forbidden"]
                    ]
                }
            )
            return 2
        _out(check_rules(found))
        return 0
    conn = _open(cfg)
    inst = cfg.instance(args.instance)
    with make_client(cfg, inst) as client:
        if sc == "undo":
            job_id, result = run_undo(conn, cfg, inst.name, client, args.job, live=args.live)
            return _job_out(job_id, result)
        try:
            job_id, result = run_rules_job(
                conn,
                cfg,
                inst.name,
                client,
                live=sc == "apply",
                rules_path=args.file,
                job_id=args.resume,
                confirm_large=getattr(args, "confirm_large", False),
                confirm_trash=getattr(args, "confirm_trash", None) == inst.name,
            )
        except RulesDryRun:
            _out({"error": "dry_run_required"})
            return 2
        except RulesConfirm:
            _out({"error": "confirm_trash"})
            return 2
    return _job_out(job_id, result)


def cmd_transfer(cfg: Config, args: argparse.Namespace) -> int:
    from .transfer import DryRunRequired as TransferDryRun
    from .transfer import TransferSpec, run_transfer_job

    conn = _open(cfg)
    if args.transfer_command == "undo":
        import contextlib

        from .worker import _moved_from

        inst = cfg.instance(args.target)
        with make_client(cfg, inst) as client, contextlib.ExitStack() as stack:
            others = {
                n: stack.enter_context(make_client(cfg, cfg.instance(n)))
                for n in _moved_from(conn, args.job)
            }
            job_id, result = run_undo(
                conn, cfg, inst.name, client, args.job, live=args.live, others=others
            )
        return _job_out(job_id, result)
    spec = TransferSpec(
        source=args.source,
        target=args.target,
        album=args.album,
        tags=args.tag or [],
        match="any" if args.any else "all",
        carry=args.with_tag or ("all" if args.with_tags else None),
        into=args.into,
        mode="move" if args.move else "copy",
    )
    if (
        spec.mode == "move"
        and args.transfer_command == "apply"
        and args.confirm_target != spec.target
    ):
        _out({"error": "confirm_target", "hint": "add --confirm-target with the target's name"})
        return 2
    with (
        make_client(cfg, cfg.instance(spec.source)) as source,
        make_client(cfg, cfg.instance(spec.target)) as target,
    ):
        try:
            job_id, result = run_transfer_job(
                conn,
                cfg,
                spec,
                source,
                target,
                live=args.transfer_command == "apply",
                job_id=args.resume,
            )
        except TransferDryRun:
            _out({"error": "dry_run_required"})
            return 2
    return _job_out(job_id, result)


def cmd_autotag(cfg: Config, args: argparse.Namespace) -> int:
    from . import autorules, autotag
    from .server_settings import effective

    conn = _open(cfg)
    cfg = effective(cfg, conn)
    cfg.instance(args.instance)  # KeyError for an unknown server
    it = autorules if args.command == "autorules" else autotag
    if args.autotag_command == "on":
        try:
            it.switch_on(conn, cfg, args.instance)
        except it.CannotSwitchOn as exc:
            _out({"refused": exc.reason.value})
            return 2
    elif args.autotag_command == "off":
        it.switch_off(conn, args.instance)
    if args.autotag_command != "status":
        with tx(conn):
            conn.execute(
                "INSERT INTO audit(at, actor, action) VALUES (?, 'cli', ?)",
                (utcnow(), f"{args.command}.{args.autotag_command}"),
            )
    _out(it.view(conn, cfg, args.instance))
    return 0


def cmd_ocr(cfg: Config, args: argparse.Namespace) -> int:
    from .describe import state as dstate
    from .describe.blocks import Kind
    from .describe.job import DryRunRequired as TextDryRunRequired
    from .describe.job import SwitchedOff, is_on, set_on

    conn = _open(cfg)
    verb = args.ocr_command
    if verb in ("on", "off", "status"):
        if verb != "status":
            set_on(conn, Kind.OCR, verb == "on")
            with tx(conn):
                conn.execute(
                    "INSERT INTO audit(at, actor, action) VALUES (?, 'cli', ?)",
                    (utcnow(), f"ocr.{verb}"),
                )
        _out({"on": is_on(conn, Kind.OCR), **dstate.counts(conn, None, Kind.OCR)})
        return 0
    inst = cfg.instance(args.instance)
    with make_client(cfg, inst) as client:
        if verb == "undo":
            job_id, result = run_undo(conn, cfg, inst.name, client, args.job, live=args.live)
            return _job_out(job_id, result)
        from .ocr.job import run_ocr_job

        try:
            job_id, result = run_ocr_job(
                conn, cfg, inst.name, client, live=verb == "apply", job_id=args.resume
            )
        except SwitchedOff:
            _out({"error": "switched_off"})
            return 2
        except TextDryRunRequired:
            _out({"error": "dry_run_required"})
            return 2
    return _job_out(job_id, result)


def cmd_captions(cfg: Config, args: argparse.Namespace) -> int:
    from .captions.job import nightly, run_caption_job, set_nightly
    from .describe import state as dstate
    from .describe.blocks import Kind
    from .describe.job import DryRunRequired as TextDryRunRequired
    from .describe.job import SwitchedOff, is_on, set_on

    conn = _open(cfg)
    verb = args.captions_command
    if verb in ("on", "off", "status", "nightly"):
        action = None
        if verb in ("on", "off"):
            set_on(conn, Kind.CAPTION, verb == "on")
            if verb == "off":
                set_nightly(conn, False)
            action = f"caption.{verb}"
        elif verb == "nightly":
            if args.state == "on" and not is_on(conn, Kind.CAPTION):
                _out({"error": "switched_off"})
                return 2
            set_nightly(conn, args.state == "on")
            action = f"caption.nightly_{args.state}"
        if action:
            with tx(conn):
                conn.execute(
                    "INSERT INTO audit(at, actor, action) VALUES (?, 'cli', ?)", (utcnow(), action)
                )
        _out(
            {
                "on": is_on(conn, Kind.CAPTION),
                "nightly": nightly(conn),
                "window": cfg.captions.window,
                **dstate.counts(conn, None, Kind.CAPTION),
            }
        )
        return 0
    inst = cfg.instance(args.instance)
    with make_client(cfg, inst) as client:
        if verb == "undo":
            job_id, result = run_undo(conn, cfg, inst.name, client, args.job, live=args.live)
            return _job_out(job_id, result)
        try:
            job_id, result = run_caption_job(
                conn, cfg, inst.name, client, live=verb == "apply", job_id=args.resume
            )
        except SwitchedOff:
            _out({"error": "switched_off"})
            return 2
        except TextDryRunRequired:
            _out({"error": "dry_run_required"})
            return 2
    return _job_out(job_id, result)


def cmd_judge(cfg: Config, args: argparse.Namespace) -> int:
    from .api.judge_routes import refusal, view
    from .describe.job import DryRunRequired as JudgeDryRunRequired
    from .judge import state
    from .judge.job import run_judge_job

    conn = _open(cfg)
    verb = args.judge_command
    if verb in ("on", "off", "status", "nightly", "allday"):
        action = None
        if verb in ("on", "off"):
            if verb == "on" and mstore.active_version(conn, args.model) is None:
                _out({"error": "judge_model_missing"})
                return 2
            state.set_on(conn, args.model, verb == "on")
            action = f"judge.{verb}"
        elif verb in ("nightly", "allday"):
            if args.state == "on" and not state.switched_on(conn):
                _out({"error": "judge_off"})
                return 2
            key = state.NIGHTLY_KV if verb == "nightly" else state.ALLDAY_KV
            state.set_flag(conn, key, args.state == "on")
            action = f"judge.{verb}_{args.state}"
        if action:
            with tx(conn):
                conn.execute(
                    "INSERT INTO audit(at, actor, action) VALUES (?, 'cli', ?)", (utcnow(), action)
                )
        _out(view(conn, cfg))
        return 0
    inst = cfg.instance(args.instance)
    with make_client(cfg, inst) as client:
        if verb == "undo":
            job_id, result = run_undo(conn, cfg, inst.name, client, args.job, live=args.live)
            return _job_out(job_id, result)
        no = refusal(conn, cfg, args.model)
        if no is not None:
            _out({"error": no[0]})
            return 2
        try:
            job_id, result = run_judge_job(
                conn, cfg, inst.name, client, args.model, live=verb == "apply", job_id=args.resume
            )
        except JudgeDryRunRequired:
            _out({"error": "dry_run_required"})
            return 2
    return _job_out(job_id, result)


def cmd_speech(cfg: Config, args: argparse.Namespace) -> int:
    from .describe import state as dstate
    from .describe.blocks import Kind
    from .describe.job import DryRunRequired as TextDryRunRequired
    from .describe.job import SwitchedOff, is_on, set_on
    from .speech.job import nightly, run_speech_job, set_nightly

    conn = _open(cfg)
    verb = args.speech_command
    if verb in ("on", "off", "status", "nightly"):
        action = None
        if verb in ("on", "off"):
            set_on(conn, Kind.SPEECH, verb == "on")
            if verb == "off":
                set_nightly(conn, False)
            action = f"speech.{verb}"
        elif verb == "nightly":
            if args.state == "on" and not is_on(conn, Kind.SPEECH):
                _out({"error": "switched_off"})
                return 2
            set_nightly(conn, args.state == "on")
            action = f"speech.nightly_{args.state}"
        if action:
            with tx(conn):
                conn.execute(
                    "INSERT INTO audit(at, actor, action) VALUES (?, 'cli', ?)", (utcnow(), action)
                )
        _out(
            {
                "on": is_on(conn, Kind.SPEECH),
                "nightly": nightly(conn),
                "window": cfg.speech.window,
                **dstate.counts(conn, None, Kind.SPEECH),
            }
        )
        return 0
    inst = cfg.instance(args.instance)
    with make_client(cfg, inst) as client:
        if verb == "undo":
            job_id, result = run_undo(conn, cfg, inst.name, client, args.job, live=args.live)
            return _job_out(job_id, result)
        try:
            job_id, result = run_speech_job(
                conn, cfg, inst.name, client, live=verb == "apply", job_id=args.resume
            )
        except SwitchedOff:
            _out({"error": "switched_off"})
            return 2
        except TextDryRunRequired:
            _out({"error": "dry_run_required"})
            return 2
    return _job_out(job_id, result)


def cmd_captioner(cfg: Config, args: argparse.Namespace) -> int:
    """The captioner service: no database, no Immich, no network."""
    from .captions.server import Supervisor

    Supervisor(cfg).run_forever()
    return 0


def cmd_convert(cfg: Config | None, args: argparse.Namespace) -> int:
    """The converter image only: safetensors -> ONNX, no network, no database."""
    from .convert import ConvertError, load_recipe
    from .convert import hydra as hconv

    try:
        recipe = load_recipe(args.recipe)
    except ConvertError:
        _out({"error": "unknown_recipe"})
        return 2
    source = args.sources / recipe.filename
    out = args.out / f"{recipe.name}-{recipe.version}"
    if not source.is_file():
        _out({"error": "source_missing", "next": f"siftar models fetch-source {args.recipe}"})
        return 2
    try:
        res = hconv.convert(
            source,
            out,
            recipe,
            reference=hconv.load_reference(recipe),
            progress=lambda step: safelog.emit(CONVERT_STEP, step=step),
        )
    except ConvertError as exc:
        # A check failed (source fingerprint, file format, parity or reference):
        # nothing usable was written. The converter service reads this line.
        safelog.emit(CLI_ERROR, **safelog.exc_fields(exc))
        _out({"error": "refused", "code": exc.code.value})
        return 2
    _out(
        {
            "converted": f"{recipe.name}@{recipe.version}",
            **res,
            "next": f"siftar models import /work/out/{out.name} (in the fetcher)",
        }
    )
    return 0


def cmd_converter(cfg: Config | None, args: argparse.Namespace) -> int:
    """The converter service (converter image): waits for "Add" on the Models page.

    No network, no database: it reads the model folder read-only and writes
    only to its work volume. Each conversion runs in a child process.
    """
    from .convert.service import Converter, work_dir

    Converter(work_dir(), args.sources).serve()
    return 0


def cmd_api(cfg: Config, args: argparse.Namespace) -> int:
    import uvicorn

    from .api.app import create_app
    from .notify import core as notify

    _open(cfg).close()
    # Notifications go from here only (the worker stays offline). The loop
    # does nothing until a channel is set up and switched on.
    stop = notify.start(cfg)
    try:
        uvicorn.run(
            create_app(cfg),
            host=args.host or cfg.api.host,
            port=args.port or cfg.api.port,
            log_config=None,
            access_log=False,
        )
    finally:
        stop.set()
    return 0


def cmd_worker(cfg: Config, args: argparse.Namespace) -> int:
    from .worker import loop, run_one

    conn = _open(cfg)
    if args.once:
        _out({"ran": run_one(conn, cfg)})
        return 0
    loop(conn, cfg)
    return 0


def cmd_score(cfg: Config, args: argparse.Namespace) -> int:
    from .scoring.job import run_score_job

    conn = _open(cfg)
    inst = cfg.instance(args.instance)
    with make_client(cfg, inst) as client:
        job_id, result = run_score_job(conn, cfg, inst.name, client, args.model, job_id=args.resume)
    return _job_out(job_id, result)


def cmd_route(cfg: Config, args: argparse.Namespace) -> int:
    from .routing.job import counts, run_route_job

    conn = _open(cfg)
    if args.counts:
        _out({"styles": counts(conn, cfg, args.instance)})
        return 0
    inst = cfg.instance(args.instance)
    if not inst.ml_url or not cfg.routing.enabled:
        _out({"error": "ml_url_missing"})
        return 2
    with make_client(cfg, inst) as client:
        job_id, result = run_route_job(conn, cfg, inst.name, client, job_id=args.resume)
    return _job_out(job_id, result)


def cmd_accel(cfg: Config, args: argparse.Namespace) -> int:
    from .accel import Backend
    from .accel.bench import run_bench, run_llama_bench
    from .accel.probe import probe

    pr = probe(llama_dirs=dict(cfg.accel.llama_cpp))
    if args.accel_command == "probe":
        _out(pr.as_dict())
        return 0
    store = mstore.ModelStore(cfg.models.dir)
    name, version = _split_key(args.key)
    m = store.get_manifest(name, version)
    path = store.model_path(m)
    if not path.is_file():
        raise KeyError("model not fetched")
    if m.format.value == "gguf":
        rows = run_llama_bench(
            path, dict(cfg.accel.llama_cpp), pr, hsa_override=cfg.accel.hsa_override
        )
        _out(
            {
                "model": m.key,
                "results": [
                    {k: (v.value if hasattr(v, "value") else v) for k, v in vars(r).items()}
                    for r in rows
                ],
            }
        )
        return 0
    wanted = [Backend(b) for b in args.backends.split(",")] if args.backends else None
    rep = run_bench(
        path,
        m.name,
        pr,
        backends=wanted,
        runs=args.runs,
        threads=cfg.accel.cpu_threads,
        hsa_override=cfg.accel.hsa_override,
    )
    if args.save:
        conn = _open(cfg)
        with tx(conn):
            kv_set(conn, f"accel.pick.{m.name}", rep.pick.value)
    _out({"hardware": pr.as_dict(), **rep.as_dict()})
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="siftar", description="Offline tagging for Immich")
    p.add_argument("--config", type=Path, default=None)
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("check-config", help="validate the config file")
    sub.add_parser("migrate", help="create or upgrade the database")
    sub.add_parser("status", help="jobs and asset counts")
    sub.add_parser("pause", help="engage the kill switch")
    sau = sub.add_parser(
        "auth", help="web page sign-in: status, unlock, or reset to first-run setup"
    )
    ausub = sau.add_subparsers(dest="auth_command", required=True)
    ausub.add_parser("status", help="is an account set up, two-factor on, how many passkeys")
    ar = ausub.add_parser(
        "reset", help="forget the account, two-factor and passkeys; the page asks for setup again"
    )
    ar.add_argument("--yes", action="store_true", help="really reset")
    ausub.add_parser("unlock", help="clear failed sign-in attempts (ends a lockout)")
    sub.add_parser("resume", help="release the kill switch")
    sp = sub.add_parser("pin", help="pin an instance's server version and key owner")
    sp.add_argument("--instance", required=True)
    si = sub.add_parser("inventory", help="record which assets exist (writes nothing)")
    si.add_argument("--instance", required=True)
    si.add_argument("--resume", type=int, default=None, help="job id to resume")
    sm = sub.add_parser("models", help="add, fetch, verify and switch local models")
    msub = sm.add_subparsers(dest="models_command", required=True)
    ma = msub.add_parser("add", help="validate a manifest and add it to the store")
    ma.add_argument("manifest", type=Path)
    ml = msub.add_parser("lock", help="fill in file hashes from the pinned commit (network)")
    ml.add_argument("key", help="name@version")
    mf = msub.add_parser("fetch", help="download and verify models (network)")
    mf.add_argument("key", nargs="?", default=None, help="name@version, or all")
    msub.add_parser("sync", help="record fetched models after re-verifying them")
    mfs = msub.add_parser(
        "fetch-source", help="download a converter recipe's pinned safetensors file (network)"
    )
    mfs.add_argument("recipe", help="a recipe name, e.g. hydra-3.5")
    mi = msub.add_parser("import", help="store a converted model's folder (no network)")
    mi.add_argument("folder", type=Path)
    mc = msub.add_parser("catalogue", help="ready-to-use models that ship with Siftar")
    mc.add_argument("action", nargs="?", choices=["list", "add"], default="list")
    mc.add_argument("name", nargs="?", default=None, help="the entry to add")
    msub.add_parser("list", help="every model and its status")
    for verb in ("activate", "hold"):
        x = msub.add_parser(verb)
        x.add_argument("key", help="name@version")
    mt = msub.add_parser("test", help="self-test a verified model (generated pictures)")
    mt.add_argument("key", help="name@version")
    mt.add_argument(
        "--images", type=Path, default=None, help="folder of public test pictures with expect.toml"
    )
    mr = msub.add_parser("rollback", help="switch back to the previous version")
    mr.add_argument("key", help="model name")
    msub.add_parser("check", help="look for and fetch new versions of followed models (network)")
    msub.add_parser("watch", help="the fetcher's loop: check on schedule and when asked")
    msub.add_parser("tend", help="record, test and compare new versions (no network)")
    msub.add_parser("updates", help="new versions ready to switch on, as counts")
    mw = msub.add_parser("switch", help="switch to a ready version (dry run unless --live)")
    mw.add_argument("key", help="name@version")
    mw.add_argument("--live", action="store_true", help="switch for real (needs a dry run)")
    mu = msub.add_parser("undo-switch", help="switch back (dry run unless --live)")
    mu.add_argument("job", type=int, help="the switch's job id")
    mu.add_argument("--live", action="store_true")
    mk = msub.add_parser("keep", help="keep the current version and set a new one aside")
    mk.add_argument("key", help="name@version")
    mk.add_argument("--undo", action="store_true", help="bring it back to be tested again")
    sa = sub.add_parser("accel", help="hardware probe and speed test")
    asub = sa.add_subparsers(dest="accel_command", required=True)
    asub.add_parser("probe", help="what this machine can run (no model loaded)")
    ab = asub.add_parser("bench", help="time each backend and compare it with the CPU")
    ab.add_argument("key", help="name@version of a fetched model")
    ab.add_argument("--runs", type=int, default=5)
    ab.add_argument("--backends", default=None, help="e.g. cpu,vulkan,rocm")
    ab.add_argument("--save", action="store_true", help="remember the pick for this model")
    sr = sub.add_parser("rules", help="Siftar albums, archive, favourite and rating")
    rsub = sr.add_subparsers(dest="rules_command", required=True)
    rc = rsub.add_parser("check", help="validate the rules file (counts only)")
    rc.add_argument("--file", type=Path, default=None)
    rp = rsub.add_parser("plan", help="dry run: count what would change (writes nothing)")
    ra = rsub.add_parser("apply", help="apply the rules (needs a recent dry run)")
    for x in (rp, ra):
        x.add_argument("--instance", required=True)
        x.add_argument("--file", type=Path, default=None)
        x.add_argument("--resume", type=int, default=None, help="job id to resume")
    ra.add_argument(
        "--confirm-large", action="store_true", help="go ahead although many assets change"
    )
    ra.add_argument(
        "--confirm-trash",
        metavar="INSTANCE",
        default=None,
        help="type the instance's name to let trash rules run",
    )
    ru = rsub.add_parser("undo", help="reverse a rules job (dry run unless --live)")
    ru.add_argument("job", type=int)
    ru.add_argument("--instance", required=True)
    ru.add_argument("--live", action="store_true")
    st = sub.add_parser("transfer", help="copy items from one Immich server to another")
    tsub = st.add_subparsers(dest="transfer_command", required=True)
    tp = tsub.add_parser("plan", help="dry run: count what would be copied (writes nothing)")
    ta = tsub.add_parser("apply", help="copy for real (needs a recent dry run)")
    for x in (tp, ta):
        x.add_argument("--from", dest="source", required=True, help="source instance")
        x.add_argument("--to", dest="target", required=True, help="target instance")
        x.add_argument("--album", default=None, help="the source album's id (from its link)")
        x.add_argument(
            "--tag", action="append", help="a Siftar tag path; items need all of them, or see --any"
        )
        x.add_argument("--any", action="store_true", help="items need only one of the --tag tags")
        x.add_argument("--with-tags", action="store_true", help="put Siftar's tags on the copies")
        x.add_argument(
            "--with-tag", action="append", help="put only this Siftar tag (and those below) on them"
        )
        x.add_argument("--into", default=None, help="put the copies in this album on the target")
        x.add_argument(
            "--move",
            action="store_true",
            help="after each checked copy, send the original to the source's trash",
        )
        x.add_argument("--resume", type=int, default=None, help="job id to resume")
    ta.add_argument("--confirm-target", default=None, help="for --move: type the target's name")
    tu = tsub.add_parser(
        "undo", help="restore moved originals and send a transfer's copies to the trash"
    )
    tu.add_argument("job", type=int)
    tu.add_argument("--to", dest="target", required=True, help="the transfer's target")
    tu.add_argument("--live", action="store_true")
    sapi = sub.add_parser("api", help="serve the control API and web page")
    sapi.add_argument("--host", default=None)
    sapi.add_argument("--port", type=int, default=None)
    sat = sub.add_parser("autotag", help="tag new uploads on a server (off by default)")
    atsub = sat.add_subparsers(dest="autotag_command", required=True)
    for verb, text in (
        ("status", "counts and state"),
        ("on", "switch on, or approve again (needs a recent tag dry run)"),
        ("off", "switch off; items found so far wait"),
    ):
        atsub.add_parser(verb, help=text).add_argument("instance")
    sar = sub.add_parser("autorules", help="sort new uploads with your rules (off by default)")
    arsub = sar.add_subparsers(dest="autotag_command", required=True)
    for verb, text in (
        ("status", "counts and state"),
        ("on", "switch on, or approve again (needs tag new uploads and a full rules run)"),
        ("off", "switch off; items found so far wait"),
    ):
        arsub.add_parser(verb, help=text).add_argument("instance")
    sx = sub.add_parser("ocr", help="read text in pictures into descriptions (off by default)")
    osub = sx.add_subparsers(dest="ocr_command", required=True)
    osub.add_parser("status", help="switched on or not, and how many pictures have Siftar text")
    osub.add_parser("on", help="switch reading text on")
    osub.add_parser("off", help="switch reading text off")
    op = osub.add_parser("plan", help="dry run: read a sample and count what would change")
    oa = osub.add_parser("apply", help="write the text (needs a recent dry run)")
    for x in (op, oa):
        x.add_argument("--instance", required=True)
        x.add_argument("--resume", type=int, default=None, help="job id to resume")
    ou = osub.add_parser("undo", help="take a text job's blocks back off (dry run unless --live)")
    ou.add_argument("job", type=int)
    ou.add_argument("--instance", required=True)
    ou.add_argument("--live", action="store_true")
    scap = sub.add_parser("captions", help="describe pictures overnight (off by default)")
    csub = scap.add_subparsers(dest="captions_command", required=True)
    csub.add_parser("status", help="switched on or not, and how many pictures have a description")
    csub.add_parser("on", help="switch describing pictures on")
    csub.add_parser("off", help="switch describing pictures off (and every night)")
    cn = csub.add_parser("nightly", help="describe new pictures every night (needs a dry run)")
    cn.add_argument("state", choices=["on", "off"])
    cp = csub.add_parser("plan", help="dry run: describe a sample and count what would change")
    ca = csub.add_parser("apply", help="write descriptions in the night window (needs a dry run)")
    for x in (cp, ca):
        x.add_argument("--instance", required=True)
        x.add_argument("--resume", type=int, default=None, help="job id to resume")
    cu = csub.add_parser(
        "undo", help="take a captions job's blocks back off (dry run unless --live)"
    )
    cu.add_argument("job", type=int)
    cu.add_argument("--instance", required=True)
    cu.add_argument("--live", action="store_true")
    sjd = sub.add_parser("judge", help="second opinions on tags from a large picture model")
    jsub = sjd.add_subparsers(dest="judge_command", required=True)
    jsub.add_parser("status", help="which models are on, and how many pictures each has seen")
    for name, text in (
        ("on", "let a model's answers count (tag jobs then need a new dry run)"),
        ("off", "stop a model's answers counting"),
    ):
        jx = jsub.add_parser(name, help=text)
        jx.add_argument("--model", required=True)
    for name, text in (
        ("nightly", "start a run every night (needs a dry run)"),
        ("allday", "run in the daytime too, giving way to other jobs"),
    ):
        jx = jsub.add_parser(name, help=text)
        jx.add_argument("state", choices=["on", "off"])
    for name, text in (
        ("plan", "dry run: ask about a sample and keep only counts"),
        ("apply", "ask about every cleared picture (needs a dry run)"),
    ):
        jx = jsub.add_parser(name, help=text)
        jx.add_argument("--model", required=True)
        jx.add_argument("--instance", required=True)
        jx.add_argument("--resume", type=int, default=None, help="job id to resume")
    jx = jsub.add_parser("undo", help="undo what a run changed (dry run unless --live)")
    jx.add_argument("job", type=int)
    jx.add_argument("--instance", required=True)
    jx.add_argument("--live", action="store_true")
    sub.add_parser("captioner", help="the captioner service (runs the model with no network)")
    scv = sub.add_parser(
        "convert", help="convert a safetensors model to ONNX once (converter image, no network)"
    )
    scv.add_argument("recipe", help="a recipe name, e.g. hydra-3.5")
    scv.add_argument("--sources", type=Path, default=Path("/models/sources"))
    scv.add_argument("--out", type=Path, default=Path("/work/out"))
    scs = sub.add_parser(
        "converter", help="the converter service: converts when asked from the Models page"
    )
    scs.add_argument("--sources", type=Path, default=Path("/models/sources"))
    ssp = sub.add_parser("speech", help="write down speech in videos overnight (off by default)")
    spsub = ssp.add_subparsers(dest="speech_command", required=True)
    spsub.add_parser("status", help="switched on or not, and how many videos have Siftar text")
    spsub.add_parser("on", help="switch writing down speech on")
    spsub.add_parser("off", help="switch writing down speech off (and every night)")
    sn = spsub.add_parser("nightly", help="listen to new videos every night (needs a dry run)")
    sn.add_argument("state", choices=["on", "off"])
    spp = spsub.add_parser("plan", help="dry run: listen to a sample and count what would change")
    spa = spsub.add_parser("apply", help="write in the night window (needs a dry run)")
    for x in (spp, spa):
        x.add_argument("--instance", required=True)
        x.add_argument("--resume", type=int, default=None, help="job id to resume")
    spu = spsub.add_parser("undo", help="take a speech job's blocks off (dry run unless --live)")
    spu.add_argument("job", type=int)
    spu.add_argument("--instance", required=True)
    spu.add_argument("--live", action="store_true")
    sw = sub.add_parser("worker", help="run jobs queued by the web page")
    sw.add_argument("--once", action="store_true", help="run one pending job, then exit")
    sc = sub.add_parser("score", help="score photos with a model (writes nothing to Immich)")
    sc.add_argument("--instance", required=True)
    sc.add_argument("--model", required=True, help="model name; its active version is used")
    sc.add_argument("--resume", type=int, default=None, help="job id to resume")
    so = sub.add_parser(
        "route", help="sort photos into styles with Immich's CLIP (writes nothing to Immich)"
    )
    so.add_argument("--instance", required=True)
    so.add_argument("--resume", type=int, default=None, help="job id to resume")
    so.add_argument("--counts", action="store_true", help="only show how many are in each style")
    st = sub.add_parser("tag", help="plan, write and undo tags")
    tsub = st.add_subparsers(dest="tag_command", required=True)
    tc = tsub.add_parser("check-mapping", help="validate the mapping file (counts only)")
    tc.add_argument("--mapping", type=Path, default=None)
    tp = tsub.add_parser("plan", help="dry run: count what would change (writes nothing)")
    ta = tsub.add_parser("apply", help="write tags (needs a recent dry run of the same mapping)")
    for x in (tp, ta):
        x.add_argument("--instance", required=True)
        x.add_argument("--mapping", type=Path, default=None)
        x.add_argument("--resume", type=int, default=None, help="job id to resume")
    ta.add_argument(
        "--accept-shift", action="store_true", help="go ahead although many tags would change"
    )
    tu = tsub.add_parser("undo", help="reverse a tag job (dry run unless --live)")
    tu.add_argument("job", type=int)
    tu.add_argument("--instance", required=True)
    tu.add_argument("--live", action="store_true")
    return p


_COMMANDS = {
    "check-config": cmd_check_config,
    "migrate": cmd_migrate,
    "status": cmd_status,
    "pause": cmd_pause,
    "resume": cmd_pause,
    "auth": cmd_auth,
    "pin": cmd_pin,
    "inventory": cmd_inventory,
    "models": cmd_models,
    "accel": cmd_accel,
    "tag": cmd_tag,
    "score": cmd_score,
    "route": cmd_route,
    "rules": cmd_rules,
    "transfer": cmd_transfer,
    "api": cmd_api,
    "worker": cmd_worker,
    "autotag": cmd_autotag,
    "autorules": cmd_autotag,
    "ocr": cmd_ocr,
    "captions": cmd_captions,
    "judge": cmd_judge,
    "captioner": cmd_captioner,
    "speech": cmd_speech,
    "convert": cmd_convert,
    "converter": cmd_converter,
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    safelog.configure(stream=sys.stderr)
    try:
        if args.command in ("convert", "converter"):
            # The converter image has no config, database or library: only its folders.
            return _COMMANDS[args.command](None, args)
        cfg = load(args.config)
        if args.command not in ("api", "worker", "migrate", "captioner"):
            # The API and the worker read the saved servers afresh for each job.
            cfg = _with_saved_servers(cfg)
        return _COMMANDS[args.command](cfg, args)
    except ValidationError as exc:
        # Name the fields that are wrong (schema keys only, never their values).
        _out({"invalid": [".".join(str(p) for p in e["loc"]) for e in exc.errors()]})
        safelog.emit(CLI_ERROR, **safelog.exc_fields(exc))
        return 2
    except ValueError as exc:
        safelog.emit(CLI_ERROR, **safelog.exc_fields(exc))
        return 2
    except SiftarError as exc:
        safelog.emit(CLI_ERROR, **safelog.exc_fields(exc))
        return 2
    except KeyError:
        safelog.emit(CLI_ERROR, error_code=None)
        return 2
    except Exception as exc:  # noqa: BLE001 - never print a raw traceback
        safelog.log_crash(exc)
        return 1
