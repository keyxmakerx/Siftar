"""The worker's thread behind the Photos page.

A model can look at a library for hours, and jobs run one after another. So
the pictures of the open page, and the index they are sorted by, have a thread
of their own, with its own database connection and Immich client. It only
reads from Immich, and one item at a time.
"""

from __future__ import annotations

import contextlib
import sqlite3
import threading
import time
from collections.abc import Callable

from .. import safelog
from ..config import Config
from ..db import connect
from ..failures import SiftarError
from ..immich.client import ImmichClient
from ..instances import verify
from ..leave.guard import Guard
from ..rails import RailTripped
from ..safelog import Event, Level
from . import index, pics

KEEPER_FAILED = Event("photos.failed", Level.WARNING)

LOOK_S = 30.0  # how often to look for new scores
IDLE_S = 60.0  # an Immich client nobody needed for this long is closed
QUICK_S = 0.25  # between two looks for asked pictures, while a page is open
SLOW_S = 1.0
FAULT_S = 5.0
DOWN_S = 15.0  # how long a server that didn't answer is left alone
SAY_S = 600.0  # a fault that stays is logged this often

ClientFactory = Callable[[Config, str], ImmichClient]


class Keeper:
    def __init__(
        self,
        conn: sqlite3.Connection,
        cfg: Config,
        client_factory: ClientFactory,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.conn, self.cfg, self.factory, self.clock = conn, cfg, client_factory, clock
        self._clients: dict[str, tuple[ImmichClient, Guard]] = {}
        self._used = clock()
        self._looked: float | None = None
        self._todo: list[index.Indexer] = []
        self._down: dict[str, float] = {}  # a server that didn't answer: left alone until

    def step(self) -> bool:
        """Do one small piece of work. False if there was none."""
        now = self.clock()
        self._down = {n: t for n, t in self._down.items() if t > now}
        rows = pics.waiting(self.conn, skip=self._down)
        if rows:
            self._used = self.clock()
            self._fetch(rows)
            return True
        if self._clients and self.clock() - self._used >= IDLE_S:
            self.close()
        return self._index()

    def busy(self) -> bool:
        """Whether a page was open just now, so more pictures may be asked for."""
        return self.clock() - self._used < IDLE_S

    def close(self) -> None:
        for client, _ in self._clients.values():
            client.close()
        self._clients.clear()

    def _effective(self) -> Config:
        from ..server_settings import effective

        return effective(self.cfg, self.conn)

    def _fetch(self, rows: list[sqlite3.Row]) -> None:
        """One server that is down keeps neither the others' pictures nor the
        sorting waiting."""
        for name in dict.fromkeys(r["instance"] for r in rows):
            try:
                self._fetch_from(name, [r for r in rows if r["instance"] == name])
            except (SiftarError, RailTripped, KeyError, ValueError, OSError) as exc:
                safelog.emit(KEEPER_FAILED, **safelog.exc_fields(exc))
                self._down[name] = self.clock() + DOWN_S
                if name in self._clients:
                    self._clients.pop(name)[0].close()

    def _fetch_from(self, name: str, rows: list[sqlite3.Row]) -> None:
        if name not in self._clients:
            client = self.factory(self._effective(), name)
            guard = Guard(self.conn, name, client)
            self._clients[name] = (client, guard)
            verify(self.conn, name, client)
            guard.read_list()
            client.guard = guard
        client, guard = self._clients[name]
        guard.refresh()
        for r in rows:
            pics.fetch(self.conn, self.cfg, client, r)

    def _index(self) -> bool:
        now = self.clock()
        if not self._todo:
            if self._looked is not None and now - self._looked < LOOK_S:
                return False
            self._looked = now
            pics.make_room(self.conn, self.cfg)
            known = {r["id"] for r in self.conn.execute("SELECT id FROM instances")}
            cfg = self._effective()
            self._todo = [
                index.Indexer(self.conn, cfg, i.name) for i in cfg.instances if i.name in known
            ]
            if not self._todo:
                return False
        if self._todo[0].step() == 0:
            self._todo.pop(0)
        return True


def _run(cfg: Config, client_factory: ClientFactory, stop: threading.Event) -> None:
    """Whatever goes wrong, it is noted and tried again: nothing else would start
    this thread before the worker's next start."""
    conn: sqlite3.Connection | None = None
    keeper: Keeper | None = None
    cleaned = False  # pictures from before this start are gone
    said: float | None = None
    try:
        while not stop.is_set():
            try:
                if conn is None:
                    conn = connect(cfg.db_path)
                if not cleaned:
                    pics.forget_all(conn, cfg)
                    cleaned = True
                if keeper is None:
                    keeper = Keeper(conn, cfg, client_factory)
                pause = 0.005 if keeper.step() else QUICK_S if keeper.busy() else SLOW_S
            except Exception as exc:  # noqa: BLE001 - see above
                now = time.monotonic()
                if said is None or now - said >= SAY_S:
                    said = now
                    safelog.emit(KEEPER_FAILED, **safelog.exc_fields(exc))
                _shut(keeper, conn)
                keeper = conn = None
                pause = FAULT_S
            stop.wait(pause)
    finally:
        _shut(keeper, conn)


def _shut(keeper: Keeper | None, conn: sqlite3.Connection | None) -> None:
    for x in (keeper, conn):
        if x is not None:
            with contextlib.suppress(Exception):
                x.close()


def start(cfg: Config, client_factory: ClientFactory) -> threading.Event:
    """Start it in the background. Set the returned event to stop it."""
    stop = threading.Event()
    threading.Thread(
        target=_run, args=(cfg, client_factory, stop), name="photos", daemon=True
    ).start()
    return stop
