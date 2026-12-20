"""Notifications: tell the operator when something waits for them.

Only the web service sends; the worker stays offline. The worker already
records what happens in the database (paused jobs, server health, model
tests, tag new uploads). Once a minute the web service reads that state,
turns it into open *conditions*, and compares them with the ones it has
already told the operator about (``notify_conditions``). New ones, and a
"resolved" line for ones that closed, go out as one merged message.

What a message may hold: counts per event code, in the fixed words of
:mod:`.words`, and a link to the page from ``[api] public_url``. Never an
asset id, tag, file, server or model name. Condition keys are hashed before
they are stored.

Channels (see :mod:`.channels`): email to the account's address through
``[mail]``, a generic JSON webhook, and an ntfy-compatible push URL. Each is
off until it is set up in ``[notify]`` and switched on in Settings after a
passed test (the test is the dry run). Switching is a write with a ledger
(``notify_changes``) and an undo, see :mod:`.settings`.
"""

from __future__ import annotations

from .words import Code

__all__ = ["Code"]
