"""The worker's thread behind the Photos page.

A model can look at a library for hours, and jobs run one after another. So
the pictures of the open page, and the index they are sorted by, have a thread
of their own, with its own database connection and Immich client. It only
reads from Immich, and one item at a time.
"""

from __future__ import annotations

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

    def step(self) -> bool:
        """Do one small piece of work. False if there was none."""
        rows = pics.waiting(self.conn)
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
        for name in dict.fromkeys(r["instance"] for r in rows):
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
                if r["instance"] == name:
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
    conn = connect(cfg.db_path)
    keeper = Keeper(conn, cfg, client_factory)
    said: float | None = None
    try:
        pics.forget_all(conn, cfg)
        while not stop.is_set():
            try:
                pause = 0.005 if keeper.step() else QUICK_S if keeper.busy() else SLOW_S
            except (
                SiftarError,
                RailTripped,
                KeyError,
                ValueError,
                OSError,
                sqlite3.Error,
            ) as exc:
                now = time.monotonic()
                if said is None or now - said >= SAY_S:
                    said = now
                    safelog.emit(KEEPER_FAILED, **safelog.exc_fields(exc))
                keeper.close()
                keeper = Keeper(conn, cfg, client_factory)
                pause = FAULT_S
            stop.wait(pause)
    finally:
        keeper.close()
        conn.close()


def start(cfg: Config, client_factory: ClientFactory) -> threading.Event:
    """Start it in the background. Set the returned event to stop it."""
    stop = threading.Event()
    threading.Thread(
        target=_run, args=(cfg, client_factory, stop), name="photos", daemon=True
    ).start()
    return stop
