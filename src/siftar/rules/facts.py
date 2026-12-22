"""What rules ask beyond tags: people, places, days, cameras, "in no album".

Immich is asked once, before a run plans anything: the whole library for a full
run, each item for a batch of new uploads. Each answer is held against the rules
at once and only the outcome is kept, in memory: which rules it is a yes for, and
which Immich couldn't answer. Names of places and cameras, people and days are
dropped there. Nothing of it is logged or stored.

"Immich doesn't know" is never taken for a no, because rules take back what no
longer matches:

* A person without a single photo (deleted, merged into another, or all faces
  being recognised again), or a server that tells no people or details at all,
  pauses the job (``rule_facts``).
* One item it doesn't tell about, or hasn't read yet, is passed over.
* A rule that lost more than half of what it matched in the last real run pauses
  the next one for the operator's go-ahead (``rule_drop``).

"In no album" looks at every album the key's user can open in Immich, also those
others share with them. It leaves out the ones Siftar made and, in an album the
operator handed to Siftar, what Siftar put there. Otherwise a rule would stop
matching because of its own album.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from collections.abc import Callable, Collection, Iterable

from ..db import tx
from ..failures import AssetFault, ErrorCode, SiftarError
from ..immich.client import Details, ImmichClient, fold
from ..ledger import Action, current_targets
from ..rails import PauseReason, RailTripped
from .model import Rules, Says, When

PAGE = 500
DROP_MIN = 20  # a rule that matched fewer items than this is never asked about
DROP_RATIO = 0.5


class Facts:
    """Which rules hold for which items, apart from tags. Rules go by their
    place in the list."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        instance: str,
        client: ImmichClient,
        rules: Rules,
        *,
        check: Callable[[], None] = lambda: None,
    ) -> None:
        self.conn = conn
        self.instance = instance
        self.client = client
        self.check = check  # raises to stop between two requests
        self.unanswered: list[int] = []  # the rules a pause is about
        asks = {i: r.when for i, r in enumerate(rules.rules) if r.enabled and r.when.more}
        # A rule about another server's people matches nothing here.
        self.elsewhere = {i for i, w in asks.items() if w.people and w.server != instance}
        self.asks = {i: w for i, w in asks.items() if i not in self.elsewhere}
        self._places = {i: {fold(p) for p in w.places} for i, w in self.asks.items()}
        self._cameras = {i: {fold(c) for c in w.cameras} for i, w in self.asks.items()}
        self._people = any(w.people for w in self.asks.values())
        self._albums = any(w.in_no_album for w in self.asks.values())
        # item -> bits by rule: (yes, not told, may still become a yes). Few
        # different ones exist, so each is kept once.
        self._items: dict[str, tuple[int, int, int]] = {}
        self._same: dict[tuple[int, int, int], tuple[int, int, int]] = {}

    # -- asked by the job --------------------------------------------------------

    def says(self, asset_id: str) -> Says:
        yes, unknown, _ = self._of(asset_id)

        def answer(i: int) -> bool | None:
            if i not in self.asks:
                return False if i in self.elsewhere else None
            return True if yes >> i & 1 else None if unknown >> i & 1 else False

        return answer

    def maybe_later(self, asset_id: str, rules: Iterable[int]) -> bool:
        """Whether one of these rules may match once Immich knows the item better."""
        later = self._of(asset_id)[2]
        return any(later >> i & 1 for i in rules)

    def _of(self, asset_id: str) -> tuple[int, int, int]:
        got = self._items.get(asset_id)
        if got is None:
            every = sum(1 << i for i in self.asks)  # Immich didn't list it
            return 0, every, every
        return got

    # -- asking Immich -------------------------------------------------------------

    def read_library(self) -> None:
        """Everything the rules ask, for all items. Raises RailTripped."""
        self._items.clear()
        if not self.asks:
            return
        self._still_there()
        own = self._in_own_albums() if self._albums else set()
        seen = told = with_people = 0
        for page in self.client.iter_details(people=self._people, page_size=PAGE):
            self.check()
            for d in page:
                seen += 1
                told += d.places is not None
                with_people += d.people is not None
                self._keep(d, d.id in own)
        asked = [i for i, w in self.asks.items() if w.people or w.places or w.cameras or w.days]
        if asked and not told and (seen or self._any_items()):
            self._pause(asked)
        if self._people and told and not with_people:
            self._pause(i for i, w in self.asks.items() if w.people)

    def read_items(self, asset_ids: Iterable[str]) -> None:
        """The same for a few items, each looked at now."""
        self._items.clear()
        if not self.asks:
            return
        self._still_there()
        siftars = self._siftars() if self._albums else set()
        for a in asset_ids:
            self.check()
            try:
                d = self.client.details(a)
                mine = self._albums and bool(
                    self.client.album_ids(a) - siftars - self._put_there(a)
                )
            except AssetFault:
                continue  # not told
            self._keep(d, mine)

    def _any_items(self) -> bool:
        sql = "SELECT 1 FROM assets WHERE instance = ? LIMIT 1"
        return self.conn.execute(sql, (self.instance,)).fetchone() is not None

    def copy(self, other: Facts) -> None:
        """The answers of ``other``, which asked for the same."""
        self._items = other._items

    def _pause(self, rules: Iterable[int]) -> None:
        self.unanswered = sorted(rules)
        raise RailTripped(PauseReason.RULE_FACTS)

    def _still_there(self) -> None:
        """Every person in a rule has a photo. Immich answers the same for a
        person that is gone as for one without any."""
        gone: dict[str, bool] = {}
        for w in self.asks.values():
            for person in w.people:
                if person not in gone:
                    self.check()
                    gone[person] = not self._has_photos(person)
        bad = [i for i, w in self.asks.items() if any(gone[p] for p in w.people)]
        if bad:
            self._pause(bad)

    def _has_photos(self, person: str) -> bool:
        try:
            page, _ = next(self.client.iter_assets(page_size=1, person_id=person))
        except SiftarError as exc:
            if exc.code in (ErrorCode.HTTP_4XX, ErrorCode.HTTP_404):
                return False
            raise
        return bool(page)

    def _siftars(self) -> set[str]:
        """The albums Siftar made. Not the ones the operator handed to it."""
        rows = self.conn.execute(
            "SELECT object_id FROM owned WHERE instance = ? AND kind = 'album' AND adopted = 0",
            (self.instance,),
        )
        return {r["object_id"] for r in rows}

    def _put_there(self, asset_id: str) -> set[str]:
        return current_targets(
            self.conn, self.instance, asset_id, Action.ALBUM_ADD, Action.ALBUM_REMOVE
        )

    def _in_own_albums(self) -> set[str]:
        handed = {
            r["object_id"]
            for r in self.conn.execute(
                "SELECT object_id FROM owned WHERE instance = ? AND kind = 'album' AND adopted = 1",
                (self.instance,),
            )
        }
        out: set[str] = set()
        for album in sorted(self.client.album_ids() - self._siftars()):
            try:
                for page, _ in self.client.iter_assets(page_size=PAGE, album_id=album):
                    self.check()
                    ids = {a.id for a in page}
                    if album in handed:
                        ids = {a for a in ids if album not in self._put_there(a)}
                    out |= ids
            except SiftarError as exc:
                if exc.code not in (ErrorCode.HTTP_4XX, ErrorCode.HTTP_404):
                    raise
                if album in self.client.album_ids():
                    raise  # it is there, and Immich won't tell what is in it
        return out

    # -- one answer ------------------------------------------------------------------

    def _keep(self, d: Details, in_own_album: bool) -> None:
        yes = unknown = later = 0
        for i, w in self.asks.items():
            person, rest = self._judge(i, w, d, in_own_album)
            if rest is False:
                continue
            both = (person, rest)
            if None in both or person is False:
                later |= 1 << i
            if person is not False:
                if None in both:
                    unknown |= 1 << i
                else:
                    yes |= 1 << i
        key = (yes, unknown, later)
        self._items[d.id] = self._same.setdefault(key, key)

    def _judge(
        self, i: int, w: When, d: Details, in_own_album: bool
    ) -> tuple[bool | None, bool | None]:
        """(whether one of the people is on it, whether the rest holds)."""
        person: bool | None = True
        if w.people:
            person = None if d.people is None else not d.people.isdisjoint(w.people)
        rest: list[bool | None] = []
        if w.places:
            rest.append(None if d.places is None else not d.places.isdisjoint(self._places[i]))
        if w.cameras:
            rest.append(None if d.cameras is None else not d.cameras.isdisjoint(self._cameras[i]))
        if w.taken_from:
            rest.append(None if d.day is None else d.day >= w.taken_from)
        if w.taken_to:
            rest.append(None if d.day is None else d.day <= w.taken_to)
        if w.in_no_album:
            rest.append(not in_own_album)
        return person, False if False in rest else None if None in rest else True


# -- what rules matched in the last full real run ------------------------------------


def _key(conn: sqlite3.Connection, when: When) -> str:
    """What a rule asks, as a keyed hash: a guessed name can't be checked against it."""
    from ..autotag import _window_key

    body = json.dumps(when.model_dump(), sort_keys=True)
    return hmac.new(_window_key(conn), body.encode(), hashlib.sha256).hexdigest()[:32]


def dropped(
    conn: sqlite3.Connection, instance: str, rules: Rules, now: dict[int, int]
) -> list[int]:
    """The rules that match less than half of what they did in the last real run."""
    before = {
        r["rule"]: r["items"]
        for r in conn.execute("SELECT * FROM rule_matches WHERE instance = ?", (instance,))
    }
    out = []
    for i, r in enumerate(rules.rules):
        if r.enabled and r.when.moving:
            had = before.get(_key(conn, r.when), 0)
            if had >= DROP_MIN and now.get(i, 0) < had * DROP_RATIO:
                out.append(i)
    return out


def note_matches(
    conn: sqlite3.Connection, instance: str, rules: Rules, now: dict[int, int]
) -> None:
    """A full real run is through: this is what the next one is compared with."""
    rows = {
        _key(conn, r.when): now.get(i, 0)
        for i, r in enumerate(rules.rules)
        if r.enabled and r.when.moving
    }
    with tx(conn):
        conn.execute("DELETE FROM rule_matches WHERE instance = ?", (instance,))
        conn.executemany(
            "INSERT INTO rule_matches(instance, rule, items) VALUES (?, ?, ?)",
            [(instance, k, n) for k, n in rows.items()],
        )


# -- albums whose names may give a person or place away --------------------------------


def telling_titles(rules: Rules) -> set[str]:
    """Albums that a rule on people or places fills, switched off or not."""
    return {
        t.casefold()
        for r in rules.rules
        if r.then.album is not None and (r.when.people or r.when.places)
        for t in (r.then.album, rules.resolve(r.then.album))
    }


def note_albums(conn: sqlite3.Connection, instance: str, album_ids: Collection[str]) -> None:
    """Remember them by id, for when the rule has changed or is gone. Call
    inside a transaction."""
    conn.executemany(
        "INSERT OR IGNORE INTO people_albums(instance, album_id) VALUES (?, ?)",
        [(instance, a) for a in album_ids],
    )
