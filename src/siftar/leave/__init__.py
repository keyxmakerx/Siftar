"""Leave alone: what Siftar never touches.

Two reasons, checked in one place for every write path:

* **The operator's list.** Albums, people and their own tags. An item that is in
  one, shows one or carries one is not tagged, moved, captioned or shown on a
  page. What Siftar did to it before stays, and Undo still works on it.
* **Under 18.** An item that shows a person who was under 18 when it was taken,
  by the birthdays the operator entered in Immich. Always on, with no setting.
  It is treated like an item the child-safety filter flags, so Siftar's tags
  come off it. It adds to that filter and never clears an item from it.

``store`` keeps the list and answers from the database. ``guard`` is the
worker's side: it reads the list from Immich, and the Immich client asks it
before each write, so a write path can't leave it out.
"""
