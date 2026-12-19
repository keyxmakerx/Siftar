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

from . import __version__, safelog
from .config import Config, load
from .db import connect, kv_set, migrate, tx
from .failures import SifterError
from .instances import make_client, pin
from .inventory import run_inventory
from .rails import PAUSE_KV
from .safelog import Event, Level

CLI_ERROR = Event("cli.error", Level.ERROR)


def _out(obj: Any) -> None:
    sys.stdout.write(json.dumps(obj, sort_keys=True, indent=2) + "\n")


def _open(cfg: Config):  # noqa: ANN202
    cfg.sifter.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    conn = connect(cfg.db_path)
    migrate(conn, backup_dir=cfg.sifter.data_dir / "backups")
    return conn


def cmd_check_config(cfg: Config, args: argparse.Namespace) -> int:
    _out(
        {
            "instances": len(cfg.instances),
            "roles": sorted({r.value for i in cfg.instances for r in i.roles}),
            "batch_size": cfg.sifter.batch_size,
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


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="sifter", description="Offline tagging for Immich")
    p.add_argument("--config", type=Path, default=None)
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("check-config", help="validate the config file")
    sub.add_parser("migrate", help="create or upgrade the database")
    sub.add_parser("status", help="jobs and asset counts")
    sub.add_parser("pause", help="engage the kill switch")
    sub.add_parser("resume", help="release the kill switch")
    sp = sub.add_parser("pin", help="pin an instance's server version and key owner")
    sp.add_argument("--instance", required=True)
    si = sub.add_parser("inventory", help="record which assets exist (writes nothing)")
    si.add_argument("--instance", required=True)
    si.add_argument("--resume", type=int, default=None, help="job id to resume")
    return p


_COMMANDS = {
    "check-config": cmd_check_config,
    "migrate": cmd_migrate,
    "status": cmd_status,
    "pause": cmd_pause,
    "resume": cmd_pause,
    "pin": cmd_pin,
    "inventory": cmd_inventory,
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    safelog.configure(stream=sys.stderr)
    try:
        cfg = load(args.config)
        return _COMMANDS[args.command](cfg, args)
    except SifterError as exc:
        safelog.emit(CLI_ERROR, **safelog.exc_fields(exc))
        return 2
    except KeyError:
        safelog.emit(CLI_ERROR, error_code=None)
        return 2
    except Exception as exc:  # noqa: BLE001 - never print a raw traceback
        safelog.log_crash(exc)
        return 1
