"""Shared by the tests of jobs that stop an item for safety."""

from siftar.db import tx
from siftar.jobs import JobKind, JobMode, create_job


def ai_app_put(conn, client, asset_id, tag):
    """An AI app put ``tag`` on the item, and the item in an album."""
    from siftar.leave.guard import UNDO
    from siftar.ledger import Action, Change, record
    from siftar.tagging import registry

    job = create_job(conn, JobKind.AI_CHANGE, JobMode.LIVE, instance="main")
    aid = client.create_album("Siftar: Days")
    client.guard = UNDO  # these writes stand for a job that asked
    ids, _ = registry.ensure(conn, client, "main", [tag], job_id=job, batch=1)
    client.add_tags(asset_id, list(ids.values()))
    client.add_to_album(aid, asset_id)
    client.guard = None
    with tx(conn):
        conn.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (job,))
        for action, target in ((Action.AI_TAG_ADD, ids[tag]), (Action.AI_ALBUM_ADD, aid)):
            record(conn, job, 1, Change("main", asset_id, action, target, before=False, after=True))
    return aid
