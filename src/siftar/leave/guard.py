"""The one check before every write to an item in Immich.

A job that writes calls ``begin`` once its runner exists. That reads the list
from Immich and looks through the library for people who were under 18, and
hands the client a ``Guard``. From then on the client's own write methods ask
the guard about each item they are about to change, looking at it afresh, and
refuse with ``LeftAlone``. A client without a guard refuses every write to an
item, so a write path that forgets this fails at once. Undo is the exception:
it puts back what Siftar did, so it uses ``UNDO``.

Jobs also ask the database (``store``) while planning, to leave items out of
their counts. The check here is the one that can't be missed.

If the list can't be read, the job stops. It never runs as if the list were
empty. The birthday check is different: a key or server that doesn't give
people's birthdays doesn't stop anything, and the page says it can't run.
"""

from __future__ import annotations

import datetime as _dt
import sqlite3
import time
from collections.abc import Callable, Iterable

from .. import safelog
from ..config import Config
from ..failures import AssetFault, AuthFault, ErrorCode, FaultClass, SiftarError
from ..immich.client import ImmichClient
from ..instances import verify
from ..jobs import JobRunner
from ..rails import PauseReason, RailTripped
from ..safelog import Event, Level, Ref
from ..tagging import safety, scores
from . import store
from .store import Kind, LeftAlone, State, Why

LIST_READ = Event("leave.list_read")
LIST_FAILED = Event("leave.list_failed", Level.WARNING)
BIRTHDAYS_READ = Event("leave.birthdays_read")

LIST_AGE_S = 600.0  # in a long job, the list is read again this often
LOOK_AGE_S = 60.0  # one look serves the few writes of one item
LIBRARY_AGE = _dt.timedelta(hours=1)
RETRY = _dt.timedelta(minutes=5)
PAGE = 500


class Undo:
    """For Undo only: it takes Siftar's own changes back, wherever they are."""

    def may_change(self, asset_ids: Iterable[str], *, taking_off: bool = False) -> None:
        return None

    def may_use(self, *, album: str | None = None, tags: Iterable[str] = ()) -> None:
        return None


UNDO = Undo()


class Guard:
    def __init__(
        self,
        conn: sqlite3.Connection,
        instance: str,
        client: ImmichClient,
        *,
        since: str | None = None,
        check: Callable[[], None] = lambda: None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.conn = conn
        self.instance = instance
        self.client = client
        self._since = since  # pause if something came off the list after this
        self._check = check  # raises to stop between pages (the kill switch)
        self._clock = clock
        self._version: int | None = None  # of the list in memory
        self._read_at = 0.0
        self._albums: set[str] = set()
        self._people: set[str] = set()
        self._tags: set[str] = set()  # ids, with those of the tags below them
        self._last: tuple[str, Why, float] | None = None

    # -- asked by the client before a write ------------------------------------------

    def may_change(self, asset_ids: Iterable[str], *, taking_off: bool = False) -> None:
        """Raise LeftAlone unless these items may be changed. ``taking_off``:
        something of Siftar's comes off, which the child-safety rules want."""
        for a in asset_ids:
            found = self.look(a)
            if found and not (taking_off and self._stopped(a, found)):
                raise LeftAlone(self.instance, a, found)

    def may_use(self, *, album: str | None = None, tags: Iterable[str] = ()) -> None:
        """Raise LeftAlone if the album or a tag itself is on the list."""
        self._ready()
        if album in self._albums or self._tags & set(tags):
            raise LeftAlone(self.instance)

    def _stopped(self, asset_id: str, found: Why) -> bool:
        return (
            found.under_18
            or safety.held(self.conn, self.instance, asset_id)
            or scores.safety_flagged(self.conn, self.instance, asset_id)
        )

    # -- one item --------------------------------------------------------------------

    def look(self, asset_id: str) -> Why:
        """Ask Immich about one item now."""
        self._ready()
        now = self._clock()
        if self._last is not None and self._last[0] == asset_id:
            if now - self._last[2] < LOOK_AGE_S:
                return self._last[1]
        seen = self.client.who_and_what(asset_id)
        listed = bool(self._people & seen.people or self._tags & seen.tags)
        if not listed and self._albums:
            listed = bool(self._albums & self.client.album_ids(asset_id))
        found = Why(listed, bool(seen.under_18))
        self._last = (asset_id, found, now)
        if not self.conn.in_transaction:
            store.note(self.conn, self.instance, asset_id, found)
        return found

    def _ready(self) -> None:
        if self._version is None:
            raise SiftarError(ErrorCode.INVARIANT)  # asked before the list was read

    # -- the list ----------------------------------------------------------------------

    def refresh(self) -> None:
        """Before each batch: read the list again if it changed or got old."""
        self.still_as_shown()
        if (
            self._version != store.version(self.conn, self.instance)
            or self._clock() - self._read_at >= LIST_AGE_S
        ):
            self.read_list()

    def still_as_shown(self) -> None:
        if self._since is not None and store.loosened_since(self.conn, self.instance, self._since):
            raise RailTripped(PauseReason.RULES_CHANGED)

    def read_list(self) -> None:
        """Which items the list covers now. Raises RailTripped if it can't be read."""
        while True:
            self._check()
            version = store.version(self.conn, self.instance)
            albums: set[str] = set()
            people: set[str] = set()
            tags: set[str] = set()
            counts: dict[int, int] = {}
            items: set[str] = set()
            for e in store.entries(self.conn, self.instance):
                target = e["target"]
                try:
                    if e["kind"] == Kind.ALBUM.value:
                        got = self._album(target)
                        albums.add(target)
                    elif e["kind"] == Kind.PERSON.value:
                        got = self._person(target)
                        people.add(target)
                    else:
                        got, below = self._tag(target)
                        tags |= below
                except _Gone:
                    self._fail(int(e["id"]), State.GONE)
                    raise RailTripped(PauseReason.LEAVE_ALONE) from None
                except AuthFault:
                    self._fail(int(e["id"]), State.REFUSED)
                    raise RailTripped(PauseReason.LEAVE_ALONE) from None
                counts[int(e["id"])] = len(got)
                items |= got
            if store.save_list(self.conn, self.instance, version, counts, items):
                break
        self._albums, self._people, self._tags = albums, people, tags
        self._version = version
        self._read_at = self._clock()
        self._last = None
        if counts:
            safelog.emit(
                LIST_READ, instance=Ref(self.instance), entries=len(counts), items=len(items)
            )

    def _fail(self, entry_id: int, state: State) -> None:
        store.fail_entry(self.conn, self.instance, entry_id, state)
        safelog.emit(LIST_FAILED, instance=Ref(self.instance), state=state)

    def _items(self, **which: object) -> set[str]:
        out: set[str] = set()
        try:
            for page, _ in self.client.iter_assets(page_size=PAGE, **which):  # type: ignore[arg-type]
                self._check()
                out.update(a.id for a in page)
        except SiftarError as exc:
            if exc.code in (ErrorCode.HTTP_4XX, ErrorCode.HTTP_404):
                raise _Gone() from None
            raise
        return out

    def _album(self, album_id: str) -> set[str]:
        try:
            owner = self.client.album_owner(album_id)
        except AssetFault:
            owner = None  # an answer that makes no sense: it can't be read
        if owner is None:
            raise _Gone()
        return self._items(album_id=album_id)

    def _person(self, person_id: str) -> set[str]:
        """A person with no items reads the same as one that is gone (merged into
        another, say), so that counts as gone. Asking for the person itself
        would need another permission."""
        got = self._items(person_id=person_id)
        if not got:
            raise _Gone()
        return got

    def _tag(self, name: str) -> tuple[set[str], set[str]]:
        found = self.client.tags_matching(lambda t: t == name or t.startswith(name + "/"))
        if name not in found:
            raise _Gone()
        # Immich counts an item with a tag below this one as having it.
        return self._items(tag_ids=[found[name]]), set(found.values())

    # -- birthdays -----------------------------------------------------------------------

    def read_library(self, *, max_age: _dt.timedelta = LIBRARY_AGE) -> None:
        """Which items show someone who was under 18, over the whole library."""
        state, at = store.birthdays(self.conn, self.instance)
        now = _dt.datetime.now(_dt.UTC)
        if state != "never" and at and now - _dt.datetime.fromisoformat(at) < max_age:
            return
        seen: set[str] = set()
        minors: set[str] = set()
        known = False
        try:
            for page in self.client.iter_people(page_size=PAGE):
                self._check()
                for a in page:
                    seen.add(a.id)
                    known = known or a.under_18 is not None
                    if a.under_18:
                        minors.add(a.id)
        except SiftarError as exc:
            if exc.fault is FaultClass.SERVICE and exc.code is not ErrorCode.BAD_RESPONSE:
                raise
            known = False  # this key or this Immich doesn't tell
            seen = {""}
        if seen and not known:
            store.no_birthdays(self.conn, self.instance)
            return
        store.save_under_18(self.conn, self.instance, seen, minors)
        safelog.emit(
            BIRTHDAYS_READ, instance=Ref(self.instance), items=len(seen), stopped=len(minors)
        )


class _Gone(Exception):  # noqa: N818
    pass


def look(client: ImmichClient, asset_id: str) -> Why:
    """Look at one item now, before a model sees it or it is planned."""
    if not isinstance(client.guard, Guard):
        raise SiftarError(ErrorCode.INVARIANT)
    return client.guard.look(asset_id)


def begin(
    conn: sqlite3.Connection,
    instance: str,
    client: ImmichClient,
    runner: JobRunner,
    *,
    whole: bool = True,
    shown: bool = False,
) -> PauseReason | None:
    """Put the check in place for a job that writes to ``client``'s server.

    Returns why the job has to pause, or None. ``whole``: also look through
    the library for birthdays; a job on a few items looks at each one instead.
    ``shown``: a live run that does what its dry run showed. It pauses when
    something came off the list since, because the dry run left that out.
    """
    since = _shown_at(conn, runner.job_id) if shown else None
    guard = Guard(conn, instance, client, since=since, check=runner.kill.check)

    def read() -> None:
        guard.still_as_shown()
        verify(conn, instance, client)
        guard.read_list()
        if whole:
            guard.read_library()

    try:
        runner.kill.check()
        runner.guard(read)
    except RailTripped as trip:
        return trip.reason
    client.guard = guard
    before = runner.before_batch

    def before_batch() -> None:
        if before is not None:
            before()
        guard.refresh()

    runner.before_batch = before_batch
    return None


def _shown_at(conn: sqlite3.Connection, job_id: int) -> str:
    """When the dry run a live job goes by finished, or when the job was made."""
    row = conn.execute(
        "SELECT j.created_at, d.updated_at FROM jobs j LEFT JOIN jobs d ON d.id = j.from_job"
        " WHERE j.id = ?",
        (job_id,),
    ).fetchone()
    return str(row["updated_at"] or row["created_at"])


def tend(
    conn: sqlite3.Connection, cfg: Config, client_factory: Callable[[Config, str], ImmichClient]
) -> None:
    """The worker, between jobs: read a list that changed, so the page can say
    what it covers. One that failed is tried again every few minutes."""
    now = _dt.datetime.now(_dt.UTC)
    for inst in cfg.instances:
        if not store.unread(conn, inst.name):
            continue
        last = store.tried(conn, inst.name)
        if last is not None and now - _dt.datetime.fromisoformat(last) < RETRY:
            continue
        store.note_try(conn, inst.name)
        try:
            with client_factory(cfg, inst.name) as client:
                verify(conn, inst.name, client)
                Guard(conn, inst.name, client).read_list()
        except (SiftarError, RailTripped, OSError) as exc:
            if not isinstance(exc, RailTripped):
                safelog.emit(LIST_FAILED, instance=Ref(inst.name), **safelog.exc_fields(exc))
