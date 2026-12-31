"""Schema migrations. Append only: never edit a migration that has shipped.

No table has a column for a file name, path, caption or description. The
privacy canary test also scans the database file for canary strings.
"""

MIGRATIONS: list[str] = [
    # 1: initial schema
    """
    CREATE TABLE instances (
        id              TEXT PRIMARY KEY,           -- operator slug, e.g. "main"
        server_version  TEXT,                       -- pinned "major.minor.patch"
        key_owner       TEXT,                       -- pinned Immich user id
        pinned_at       TEXT
    );

    CREATE TABLE assets (
        instance    TEXT NOT NULL REFERENCES instances(id),
        asset_id    TEXT NOT NULL,                  -- Immich asset UUID
        type        TEXT NOT NULL,                  -- image, video, audio, other
        updated_at  TEXT,                           -- Immich updatedAt
        status      TEXT NOT NULL DEFAULT 'new',    -- new, done, failed, parked
        tries       INTEGER NOT NULL DEFAULT 0,
        next_retry  TEXT,
        error_class TEXT,
        error_code  TEXT,
        seen_at     TEXT NOT NULL,
        PRIMARY KEY (instance, asset_id)
    );
    CREATE INDEX assets_status ON assets(instance, status, next_retry);

    CREATE TABLE scores (
        instance      TEXT NOT NULL,
        asset_id      TEXT NOT NULL,
        model         TEXT NOT NULL,
        model_version TEXT NOT NULL,
        output        BLOB NOT NULL,                -- zlib-compressed JSON
        created_at    TEXT NOT NULL,
        PRIMARY KEY (instance, asset_id, model, model_version),
        FOREIGN KEY (instance, asset_id) REFERENCES assets(instance, asset_id)
    );

    CREATE TABLE plans (
        instance       TEXT NOT NULL,
        asset_id       TEXT NOT NULL,
        plan_hash      TEXT NOT NULL,
        job_id         INTEGER REFERENCES jobs(id),
        body           BLOB NOT NULL,               -- zlib-compressed JSON of ids
        rules_version  TEXT,
        models_version TEXT,
        created_at     TEXT NOT NULL,
        PRIMARY KEY (instance, asset_id, plan_hash)
    );

    CREATE TABLE jobs (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        kind          TEXT NOT NULL,                -- inventory, tag, reorganize, transfer
        instance      TEXT REFERENCES instances(id),
        mode          TEXT NOT NULL,                -- dry_run or live
        state         TEXT NOT NULL,                -- pending, running, paused, done, failed
        pause_reason  TEXT,
        rules_version TEXT,
        caps          TEXT NOT NULL DEFAULT '{}',   -- JSON of numbers
        counters      TEXT NOT NULL DEFAULT '{}',   -- JSON of numbers
        cursor        TEXT,                         -- resume point (opaque)
        batch         INTEGER NOT NULL DEFAULT 0,
        created_at    TEXT NOT NULL,
        updated_at    TEXT NOT NULL
    );

    CREATE TABLE ledger (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id     INTEGER NOT NULL REFERENCES jobs(id),
        batch      INTEGER NOT NULL,
        instance   TEXT NOT NULL,
        asset_id   TEXT,
        action     TEXT NOT NULL,                   -- e.g. tag.add, album.remove
        target     TEXT,                            -- tag or album id
        before     TEXT,                            -- JSON
        after      TEXT,                            -- JSON
        at         TEXT NOT NULL,
        undone_by  INTEGER REFERENCES jobs(id)
    );
    CREATE INDEX ledger_job ON ledger(job_id, batch);
    CREATE INDEX ledger_asset ON ledger(instance, asset_id);

    CREATE TABLE transfers (
        job_id          INTEGER NOT NULL REFERENCES jobs(id),
        source_instance TEXT NOT NULL,
        source_asset    TEXT NOT NULL,
        target_instance TEXT NOT NULL,
        target_asset    TEXT,
        state           TEXT NOT NULL,
        checksum        TEXT,
        updated_at      TEXT NOT NULL,
        PRIMARY KEY (job_id, source_asset)
    );

    CREATE TABLE owned (
        instance   TEXT NOT NULL,
        kind       TEXT NOT NULL,                   -- tag or album
        object_id  TEXT NOT NULL,
        adopted    INTEGER NOT NULL DEFAULT 0,
        job_id     INTEGER REFERENCES jobs(id),
        created_at TEXT NOT NULL,
        PRIMARY KEY (instance, kind, object_id)
    );

    CREATE TABLE models (
        name        TEXT NOT NULL,
        version     TEXT NOT NULL,
        files       TEXT NOT NULL,                  -- JSON: [{file, sha256, bytes}]
        source      TEXT NOT NULL,                  -- e.g. hf:<repo>@<commit>
        status      TEXT NOT NULL,                  -- staged, active, held, retired
        test_result TEXT,                           -- JSON of counts
        updated_at  TEXT NOT NULL,
        PRIMARY KEY (name, version)
    );

    CREATE TABLE audit (
        id     INTEGER PRIMARY KEY AUTOINCREMENT,
        at     TEXT NOT NULL,
        actor  TEXT NOT NULL,                       -- cli, api, scheduler
        action TEXT NOT NULL,
        job_id INTEGER
    );

    CREATE TABLE kv (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    # 2: tag paths Siftar has created, per instance (vocabulary, not per-asset data)
    """
    CREATE TABLE tag_ids (
        instance   TEXT NOT NULL,
        value      TEXT NOT NULL,                   -- full tag name, e.g. Siftar/Scene/Sky
        tag_id     TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (instance, value)
    );
    CREATE INDEX tag_ids_by_id ON tag_ids(instance, tag_id)
    """,
    # 3: albums Siftar made for rules, and the asset fields rules hold
    """
    CREATE TABLE album_ids (
        instance   TEXT NOT NULL,
        value      TEXT NOT NULL,                   -- the rule's album title
        album_id   TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (instance, value)
    );
    CREATE TABLE holds (
        instance   TEXT NOT NULL,
        asset_id   TEXT NOT NULL,
        field      TEXT NOT NULL,                   -- favorite, visibility or rating
        original   TEXT,                            -- JSON: the value before Siftar
        value      TEXT,                            -- JSON: the value Siftar set
        job_id     INTEGER REFERENCES jobs(id),
        PRIMARY KEY (instance, asset_id, field)
    )
    """,
    # 4: job parameters (opaque ids and names from config only)
    """
    ALTER TABLE jobs ADD COLUMN params TEXT NOT NULL DEFAULT '{}'
    """,
    # 5: when each asset was taken (Immich fileCreatedAt), for stacking bursts
    """
    ALTER TABLE assets ADD COLUMN taken_at TEXT
    """,
    # 6: saves of the rules file from the web page. The old file is kept as a
    # backup in the data folder; rows hold hashes and counts only.
    """
    CREATE TABLE rules_saves (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        at          TEXT NOT NULL,
        kind        TEXT NOT NULL,                  -- save or undo
        before_sha  TEXT,                           -- the file replaced (NULL: there was none)
        after_sha   TEXT NOT NULL,                  -- the file written
        backup      TEXT,                           -- backup file name in the data folder
        rules_before INTEGER NOT NULL DEFAULT 0,
        rules_after  INTEGER NOT NULL DEFAULT 0,
        undone_by   INTEGER REFERENCES rules_saves(id),
        job_id      INTEGER REFERENCES jobs(id)     -- the dry run it led into
    )
    """,
    # 7: sign-in for the web page. One account. The password is an scrypt
    # hash, sessions and recovery codes are SHA-256 hashes, passkeys are
    # public keys. Only the two-factor secret is kept as is: the
    # authenticator app and Siftar must both know it.
    """
    CREATE TABLE auth_account (
        id          INTEGER PRIMARY KEY CHECK (id = 1),
        username    TEXT NOT NULL,
        password    TEXT NOT NULL,                  -- scrypt$N$r$p$salt$hash
        user_handle BLOB NOT NULL,                  -- random WebAuthn user id
        created_at  TEXT NOT NULL,
        changed_at  TEXT NOT NULL
    );
    CREATE TABLE auth_totp (
        id          INTEGER PRIMARY KEY CHECK (id = 1),
        secret      TEXT NOT NULL,                  -- base32
        enabled     INTEGER NOT NULL DEFAULT 0,     -- 0 while being set up
        last_step   INTEGER,                        -- replay guard
        created_at  TEXT NOT NULL
    );
    CREATE TABLE auth_recovery_codes (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        code_hash   TEXT NOT NULL UNIQUE,           -- sha256 hex
        created_at  TEXT NOT NULL,
        used_at     TEXT
    );
    CREATE TABLE auth_passkeys (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        cred_id     BLOB NOT NULL UNIQUE,
        public_key  BLOB NOT NULL,                  -- DER SubjectPublicKeyInfo
        alg         INTEGER NOT NULL,               -- COSE algorithm
        sign_count  INTEGER NOT NULL DEFAULT 0,
        name        TEXT NOT NULL,                  -- the owner's label, never logged
        created_at  TEXT NOT NULL,
        last_used   TEXT
    );
    CREATE TABLE auth_sessions (
        id          TEXT PRIMARY KEY,               -- sha256 hex of the cookie token
        level       TEXT NOT NULL,                  -- full, second (code or passkey due), or enrol
        created_at  TEXT NOT NULL,
        last_seen   TEXT NOT NULL,
        expires_at  TEXT NOT NULL
    );
    CREATE TABLE auth_challenges (
        id          TEXT PRIMARY KEY,               -- random, sent to the page
        kind        TEXT NOT NULL,                  -- login or register
        challenge   BLOB NOT NULL,
        session     TEXT,                           -- registering: the session that asked
        created_at  TEXT NOT NULL
    );
    CREATE TABLE auth_failures (
        at          TEXT NOT NULL
    )
    """,
    # 8: Immich servers added on the web page (see server_settings.py). API keys
    # are sealed to the worker's keyring: the web page can't read them back.
    """
    CREATE TABLE servers (
        id          TEXT PRIMARY KEY REFERENCES instances(id),
        url         TEXT NOT NULL,                  -- the operator's own setting
        ml_url      TEXT,
        roles       TEXT NOT NULL,                  -- JSON list of role names
        key_sealed  TEXT NOT NULL,                  -- only the worker can open it
        removed_at  TEXT,                           -- NULL while in use
        updated_at  TEXT NOT NULL
    );

    CREATE TABLE server_checks (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        at             TEXT NOT NULL,
        instance       TEXT NOT NULL,               -- the server's name
        adding         INTEGER NOT NULL DEFAULT 0,  -- 1: a new server, 0: a known one
        url            TEXT NOT NULL,
        key_sealed     TEXT,                        -- NULL: use the server's saved key
        state          TEXT NOT NULL,               -- pending, running, ok, failed
        code           TEXT,                        -- error code when failed
        server_version TEXT,
        key_owner      TEXT,                        -- Immich user id, for the pin
        finished_at    TEXT,
        used_by        INTEGER                      -- the change that saved it
    );

    CREATE TABLE server_changes (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        at         TEXT NOT NULL,
        instance   TEXT NOT NULL,
        kind       TEXT NOT NULL,                   -- add, edit, remove, undo
        before     TEXT,                            -- JSON snapshot (NULL: none)
        after      TEXT,                            -- JSON snapshot
        undone_by  INTEGER REFERENCES server_changes(id)
    );

    -- Reachability from the worker's last calls. The page's health dot
    -- only counts these inside the health window.
    CREATE TABLE server_health (
        instance   TEXT PRIMARY KEY,
        ok_at      TEXT,
        fail_at    TEXT,
        code       TEXT                             -- error code of the last failure
    )
    """,
    # 9: "Forgot password" by email. The address is the owner's, used only
    # to send the reset link, never logged. Reset tokens are SHA-256 hashes.
    """
    ALTER TABLE auth_account ADD COLUMN email TEXT;
    CREATE TABLE auth_reset_tokens (
        id          TEXT PRIMARY KEY,               -- sha256 hex of the token in the link
        created_at  TEXT NOT NULL,
        expires_at  TEXT NOT NULL,
        used_at     TEXT
    )
    """,
    # 10: tag new uploads (see autotag.py): items found by the watcher, waiting
    # for a batch. Rows hold ids only and go once their batch is done. The
    # checksum is Immich's hash of the original file, to tell an edited file
    # from a touched one.
    """
    CREATE TABLE autotag_queue (
        instance   TEXT NOT NULL REFERENCES instances(id),
        asset_id   TEXT NOT NULL,
        found_at   TEXT NOT NULL,
        job_id     INTEGER REFERENCES jobs(id),    -- the batch it is in (NULL: waiting)
        PRIMARY KEY (instance, asset_id)
    );
    CREATE INDEX autotag_queue_job ON autotag_queue(job_id);

    -- The runaway-tag check's memory across batches: the last few items the
    -- watcher tagged, each as a list of hashed tag keys (never tag names).
    CREATE TABLE autotag_window (
        instance   TEXT NOT NULL,
        seq        INTEGER NOT NULL,
        tag_keys   TEXT NOT NULL,                   -- space-separated hashes
        PRIMARY KEY (instance, seq)
    );
    ALTER TABLE assets ADD COLUMN checksum TEXT
    """,
    # 11: style routing (see routing/). One row per sorted asset: its style
    # names and a confidence bucket, never an embedding or a prompt. "router"
    # is the fingerprint of the CLIP model and sentences that decided it, so
    # a change of either counts the asset as not sorted yet. Models remember
    # the styles their manifest lists, for the web page.
    """
    CREATE TABLE asset_styles (
        instance    TEXT NOT NULL REFERENCES instances(id),
        asset_id    TEXT NOT NULL,
        styles      TEXT NOT NULL,                  -- e.g. "photo", "drawing,3d", "unknown"
        confidence  TEXT NOT NULL,                  -- high, medium, low, error
        router      TEXT NOT NULL,
        at          TEXT NOT NULL,
        PRIMARY KEY (instance, asset_id)
    );
    ALTER TABLE models ADD COLUMN styles TEXT
    """,
    # 12: notifications (see notify/). Channel switches with a ledger of
    # changes, tests, what was sent (counts and codes only), and the open
    # conditions the web service diffs against. A condition key is a hash,
    # so no name or id of what is waiting is kept here. down_since is when a
    # server's current run of failed calls began.
    """
    ALTER TABLE server_health ADD COLUMN down_since TEXT;
    CREATE TABLE notify_channels (
        channel     TEXT PRIMARY KEY,               -- email, webhook or push
        enabled     INTEGER NOT NULL DEFAULT 0,
        fingerprint TEXT,                           -- salted hash of where it sends
        updated_at  TEXT NOT NULL
    );
    CREATE TABLE notify_tests (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        at          TEXT NOT NULL,
        channel     TEXT NOT NULL,
        fingerprint TEXT,
        ok          INTEGER NOT NULL,
        code        TEXT                            -- error code when it failed
    );
    CREATE TABLE notify_changes (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        at          TEXT NOT NULL,
        channel     TEXT NOT NULL,
        kind        TEXT NOT NULL,                  -- on, off or undo
        before      TEXT NOT NULL,                  -- JSON snapshot
        after       TEXT NOT NULL,                  -- JSON snapshot
        test_id     INTEGER REFERENCES notify_tests(id),
        undone_by   INTEGER REFERENCES notify_changes(id)
    );
    CREATE TABLE notify_conditions (
        key          TEXT PRIMARY KEY,              -- sha256 of what is waiting
        code         TEXT NOT NULL,                 -- the event code
        opened_at    TEXT NOT NULL,
        seen_at      TEXT NOT NULL,
        closed_at    TEXT,
        announced_at TEXT,
        reminded_at  TEXT,
        closed_told_at TEXT
    );
    CREATE TABLE notify_sends (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        at          TEXT NOT NULL,
        channel     TEXT NOT NULL,
        kind        TEXT NOT NULL,                  -- needs_you, resolved, reminder or test
        ok          INTEGER NOT NULL,
        code        TEXT,
        waiting     INTEGER NOT NULL DEFAULT 0,     -- conditions open in the message
        resolved    INTEGER NOT NULL DEFAULT 0
    )
    """,
    # 13: Siftar's blocks in Immich descriptions (see describe/): text read in
    # a picture, a description, speech. Rows hold a fingerprint (HMAC) of the
    # block Siftar wrote, never its text. "released" marks a block someone else
    # changed or removed: Siftar leaves that one alone from then on. Safety
    # holds: assets the minor-safety filter stopped because of text read in
    # them; they get no Siftar tags or blocks. Ids only.
    """
    CREATE TABLE describe_state (
        instance      TEXT NOT NULL REFERENCES instances(id),
        asset_id      TEXT NOT NULL,
        kind          TEXT NOT NULL,                -- ocr, caption, speech
        mac           TEXT,                         -- the block Siftar wrote (NULL: none)
        released      INTEGER NOT NULL DEFAULT 0,
        model         TEXT,                         -- name@version that read it
        job_id        INTEGER REFERENCES jobs(id),
        at            TEXT NOT NULL,
        PRIMARY KEY (instance, asset_id, kind)
    );
    CREATE TABLE safety_holds (
        instance   TEXT NOT NULL REFERENCES instances(id),
        asset_id   TEXT NOT NULL,
        source     TEXT NOT NULL,                   -- ocr, caption, speech
        at         TEXT NOT NULL,
        PRIMARY KEY (instance, asset_id)
    )
    """,
    # 14: learned tags (see learned/): tags taught by example. The operator's
    # tag name and example source name are their own settings, like rules,
    # and never leave the database (logs, reports and audit rows hold the id).
    # A version is one learned classifier: weights plus the threshold it uses;
    # nudging the threshold makes a new version that shares its weights
    # ("weights" names the version that trained them). "curve" holds held-out
    # counts per threshold step, counts only. Embeddings are Immich's CLIP
    # vectors (float16), kept here only, for learning and re-scoring; never
    # logged, reported or exported. "clip" is the CLIP model's fingerprint.
    """
    CREATE TABLE learned_tags (
        id              INTEGER PRIMARY KEY,
        instance        TEXT NOT NULL REFERENCES instances(id),
        name            TEXT NOT NULL,              -- operator's setting: <parent>/Custom/<name>
        source_kind     TEXT NOT NULL,              -- tag or album
        source_name     TEXT NOT NULL,              -- operator's setting, as typed
        source_id       TEXT,                       -- Immich id, found by the check
        check_state     TEXT NOT NULL,              -- pending, running, passed, failed
        check_code      TEXT,
        check_count     INTEGER,
        active_version  INTEGER,                    -- what the tag plan uses (NULL: off)
        created_at      TEXT NOT NULL,
        updated_at      TEXT NOT NULL,
        UNIQUE (instance, name)
    );
    CREATE TABLE learned_versions (
        learned_id  INTEGER NOT NULL REFERENCES learned_tags(id),
        version     INTEGER NOT NULL,
        weights     INTEGER NOT NULL,               -- version that trained the weights
        job_id      INTEGER REFERENCES jobs(id),
        clip        TEXT NOT NULL,
        probe       BLOB NOT NULL,                  -- float32: mean, scale, weights, bias
        threshold   REAL NOT NULL,
        curve       TEXT NOT NULL,                  -- JSON counts per threshold step
        examples    INTEGER NOT NULL,
        others      INTEGER NOT NULL,
        created_at  TEXT NOT NULL,
        PRIMARY KEY (learned_id, version)
    );
    CREATE TABLE embeddings (
        instance    TEXT NOT NULL,
        asset_id    TEXT NOT NULL,
        clip        TEXT NOT NULL,
        vec         BLOB NOT NULL,
        at          TEXT NOT NULL,
        PRIMARY KEY (instance, asset_id)
    )
    """,
    # 15: tags from words. "phrase" is the operator's own description of a
    # learned tag, a setting like its name: it never leaves the database
    # (logs, reports, audit rows and job params hold ids and counts only).
    # "seeded" on a version is a short hash of the phrase that seeded it
    # (NULL: no words), so the page can say the words changed since.
    """
    ALTER TABLE learned_tags ADD COLUMN phrase TEXT;
    ALTER TABLE learned_versions ADD COLUMN seeded TEXT
    """,
    # 16: video upgrades. "frames" on a score: how many frames of a video it
    # was read from (NULL: a picture, or a video score from before, which the
    # next score job redoes). "frames" on an embedding: how many frame vectors
    # "vec" holds (NULL: from before; 1: a picture; 0: a video that could only
    # use Immich's preview frame). tag_shares: per video and Siftar tag (path
    # relative to the parent tag), the share of frames that showed it, kept
    # by live tag runs for rules with a share condition. Numbers only.
    """
    ALTER TABLE scores ADD COLUMN frames INTEGER;
    ALTER TABLE embeddings ADD COLUMN frames INTEGER;
    CREATE TABLE tag_shares (
        instance    TEXT NOT NULL,
        asset_id    TEXT NOT NULL,
        tag         TEXT NOT NULL,              -- Siftar tag, relative to the parent tag
        share       REAL NOT NULL,
        job_id      INTEGER REFERENCES jobs(id),
        at          TEXT NOT NULL,
        PRIMARY KEY (instance, asset_id, tag)
    )
    """,
    # 17: progress for the page. "progress" is a running job's JSON of
    # numbers and times only: items looked at so far ("done"), how many in
    # all when known ("total"), when this run started ("since", "since_done")
    # and when it last moved ("at"), plus "waiting": "service" while Immich
    # can't be reached. "from_job" on a live job is the dry run it was
    # written from, so the page can link the two.
    """
    ALTER TABLE jobs ADD COLUMN progress TEXT;
    ALTER TABLE jobs ADD COLUMN from_job INTEGER REFERENCES jobs(id)
    """,
    # 18: changes to the tag mapping saved from the web page, on top of
    # mapping.toml (see tagging/layer.py): tags written as another tag, a
    # threshold for one model label, and how many models must back a tag.
    # Tag paths are relative to the parent tag. "before" on a save is the
    # whole state it replaced, for undo. Names here are the operator's
    # settings: never logged, reported or audited. mapping_trash_ok: trash
    # rules on merged tags the operator confirmed (a hash, no names).
    # mapping_written: merges live tag runs used on a server (see
    # tagging/settle.py).
    """
    CREATE TABLE mapping_merges (
        from_tag    TEXT PRIMARY KEY,
        into_tag    TEXT NOT NULL
    );
    CREATE TABLE mapping_cutoffs (
        model       TEXT NOT NULL,
        label       TEXT NOT NULL,
        threshold   REAL NOT NULL,
        PRIMARY KEY (model, label)
    );
    CREATE TABLE mapping_agreement (
        tag         TEXT PRIMARY KEY,
        min_sources INTEGER NOT NULL
    );
    CREATE TABLE mapping_saves (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        at            TEXT NOT NULL,
        kind          TEXT NOT NULL,                -- save or undo
        before        TEXT NOT NULL,
        after_version TEXT,                         -- NULL: nothing saved any more
        undone_by     INTEGER REFERENCES mapping_saves(id)
    );
    CREATE TABLE mapping_trash_ok (
        fingerprint TEXT PRIMARY KEY,
        at          TEXT NOT NULL
    );
    CREATE TABLE mapping_written (
        instance    TEXT NOT NULL,
        from_tag    TEXT NOT NULL,
        into_tag    TEXT NOT NULL,
        settled     INTEGER NOT NULL,           -- 1: a full tag run put the tags right since
        PRIMARY KEY (instance, from_tag, into_tag)
    )
    """,
    # 19: the accuracy check (see check/): rounds of "does this tag fit this
    # picture?" and the operator's answers. Answers are per-asset results and
    # tags are the operator's vocabulary: both stay in this database, never in
    # logs, reports, job params or audit rows. "safety" lists the models with
    # child-safety labels that had cleared every picture of the round, "models"
    # is the fingerprint of all model versions then. "info" holds counts and
    # thresholds. "parts" on an item: the tags merged into the one asked about,
    # itself included. "token" names the picture's file in the RAM disk.
    """
    CREATE TABLE check_rounds (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        instance    TEXT NOT NULL REFERENCES instances(id),
        kind        TEXT NOT NULL,                  -- quick or tag
        tag         TEXT,                           -- tag rounds: relative to the parent tag
        state       TEXT NOT NULL,                  -- sampling, fetching, ready, closed
        code        TEXT,                           -- why it closed, when not finished
        job_id      INTEGER REFERENCES jobs(id),
        models      TEXT,
        safety      TEXT,                           -- JSON {model: version}
        info        TEXT NOT NULL DEFAULT '{}',     -- JSON
        created_at  TEXT NOT NULL,
        ready_at    TEXT,
        closed_at   TEXT
    );
    CREATE TABLE check_items (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        round_id    INTEGER NOT NULL REFERENCES check_rounds(id),
        instance    TEXT NOT NULL,
        asset_id    TEXT NOT NULL,
        tag         TEXT NOT NULL,
        parts       TEXT NOT NULL,                  -- JSON list of tags
        ord         INTEGER NOT NULL,
        weight      REAL NOT NULL DEFAULT 1,        -- 1 / chance of being drawn
        by_model    TEXT NOT NULL,                  -- JSON: models (quick), scores (tag)
        state       TEXT NOT NULL,                  -- wait, ready, done, dropped
        token       TEXT,
        answer      TEXT,                           -- yes, no, unsure
        answered_at TEXT,
        carried     INTEGER NOT NULL DEFAULT 0      -- 1: the answer is from an earlier round
    );
    CREATE INDEX check_items_round ON check_items(round_id, ord);
    CREATE INDEX check_items_asset ON check_items(instance, asset_id)
    """,
    # 20: AI access (see ai/): apps that may use Siftar over MCP. A connection
    # sees one server. Its key is a SHA-256 hash; "permissions" is JSON of
    # allowed/ask/denied words, and anything missing or unknown is denied.
    # Names of connections, hidden tags and the reason an AI app gives are
    # shown to the signed-in page only, never logged or audited. ai_requests:
    # what an app asked for and the answer. ai_log: which tool, how it ended
    # and how many entries it returned, never which. ai_counts: items per tag
    # as the worker last counted them, with the version of everything the count
    # depends on. "matched" on a hidden tag: Immich tags it covers on the
    # server last counted (NULL: not looked up yet).
    """
    CREATE TABLE ai_connections (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        name        TEXT NOT NULL,
        instance    TEXT NOT NULL REFERENCES instances(id),
        key_hash    TEXT NOT NULL UNIQUE,
        permissions TEXT NOT NULL,
        created_at  TEXT NOT NULL,
        last_used   TEXT,
        revoked_at  TEXT
    );
    CREATE TABLE ai_requests (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        conn_id     INTEGER NOT NULL REFERENCES ai_connections(id),
        kind        TEXT NOT NULL,                  -- use (once) or permission
        permission  TEXT NOT NULL,
        args        TEXT NOT NULL,                  -- JSON of the exact arguments
        reason      TEXT NOT NULL DEFAULT '',       -- written by the AI app
        state       TEXT NOT NULL,                  -- waiting, approved, denied
        at          TEXT NOT NULL,
        expires_at  TEXT NOT NULL,
        decided_at  TEXT
    );
    CREATE INDEX ai_requests_conn ON ai_requests(conn_id, state);
    CREATE TABLE ai_hidden (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        tag         TEXT NOT NULL,
        tag_key     TEXT NOT NULL UNIQUE,           -- the tag, folded for comparing
        scope       TEXT NOT NULL,                  -- items (and the name) or name
        matched     INTEGER,
        at          TEXT NOT NULL
    );
    CREATE TABLE ai_log (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        conn_id     INTEGER NOT NULL REFERENCES ai_connections(id),
        at          TEXT NOT NULL,
        tool        TEXT NOT NULL,
        outcome     TEXT NOT NULL,
        n           INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE ai_counts (
        instance    TEXT PRIMARY KEY,
        version     TEXT NOT NULL,
        at          TEXT NOT NULL,
        body        TEXT NOT NULL                   -- JSON {tag: items}
    )
    """,
    # 21: what the Tag map page shows, prepared by the worker (see
    # tagging/tagmap.py): the tag each model label feeds, and per server how
    # many items each tag would be on. "together" is the count for a merged
    # tag with everything in it, each item once (NULL: not merged). Never
    # holds a label or tag on the minor-safety list. tag_map_pairs: tags that
    # look like the same thing, from the last count (see tagging/alike.py);
    # tag_map_apart: pairs the operator said are not.
    """
    CREATE TABLE tag_map (
        model       TEXT NOT NULL,
        label       TEXT NOT NULL,
        tag         TEXT NOT NULL,
        threshold   REAL NOT NULL,
        PRIMARY KEY (model, label)
    ) WITHOUT ROWID;
    CREATE TABLE tag_map_counts (
        instance    TEXT NOT NULL,
        tag         TEXT NOT NULL,
        items       INTEGER NOT NULL,
        together    INTEGER,
        PRIMARY KEY (instance, tag)
    ) WITHOUT ROWID;
    CREATE TABLE tag_map_pairs (
        instance    TEXT NOT NULL,
        tag_a       TEXT NOT NULL,
        tag_b       TEXT NOT NULL,
        items       INTEGER NOT NULL,       -- items with both
        share       REAL NOT NULL,          -- of the smaller tag's items
        why         TEXT NOT NULL,          -- name or photos
        PRIMARY KEY (instance, tag_a, tag_b)
    ) WITHOUT ROWID;
    CREATE TABLE tag_map_apart (
        tag_a       TEXT NOT NULL,
        tag_b       TEXT NOT NULL,
        at          TEXT NOT NULL,
        PRIMARY KEY (tag_a, tag_b)
    ) WITHOUT ROWID
    """,
    # 22: changes AI apps ask for (see ai/changes.py). "body" is the checked
    # change as JSON, with tag and album names: shown to the signed-in page
    # only, never logged or audited. "items" is how many the practice run would
    # change. ai_change_items: exactly those, so a real run can't reach further.
    """
    CREATE TABLE ai_changes (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        conn_id     INTEGER NOT NULL REFERENCES ai_connections(id),
        permission  TEXT NOT NULL,
        body        TEXT NOT NULL,
        reason      TEXT NOT NULL DEFAULT '',       -- written by the AI app
        state       TEXT NOT NULL,
        items       INTEGER,
        shared      INTEGER,                        -- who else sees the album (Sharing)
        dry_job     INTEGER REFERENCES jobs(id),
        live_job    INTEGER REFERENCES jobs(id),
        save_id     INTEGER,                        -- merges: the saved mapping change
        at          TEXT NOT NULL,
        expires_at  TEXT NOT NULL,
        decided_at  TEXT
    );
    CREATE INDEX ai_changes_conn ON ai_changes(conn_id, state);
    CREATE TABLE ai_change_items (
        change_id   INTEGER NOT NULL REFERENCES ai_changes(id),
        asset_id    TEXT NOT NULL,
        PRIMARY KEY (change_id, asset_id)
    ) WITHOUT ROWID
    """,
    # 23: the operator's own tag and album names, for AI apps they opened them
    # to (see ai/own.py). Kept for an hour at most, never logged or audited.
    """
    CREATE TABLE ai_own (
        instance    TEXT NOT NULL REFERENCES instances(id),
        kind        TEXT NOT NULL,                  -- tag, album, none (there are none)
        object_id   TEXT NOT NULL,
        title       TEXT NOT NULL,
        at          TEXT NOT NULL,
        PRIMARY KEY (instance, kind, object_id)
    ) WITHOUT ROWID
    """,
    # 24: AI apps that sign in instead of using a key (see ai/oauth.py).
    # "client_id": what the operator types into the app (NULL: this connection
    # has a key). "link_until": until when it may be linked (NULL: it may not).
    # ai_tokens: codes and tokens as SHA-256 hashes; "bound" is JSON of what a
    # code is tied to. Used ones stay for a while, to notice them coming back.
    """
    ALTER TABLE ai_connections ADD COLUMN client_id TEXT;
    ALTER TABLE ai_connections ADD COLUMN link_until TEXT;
    CREATE UNIQUE INDEX ai_connections_client ON ai_connections(client_id);
    CREATE TABLE ai_tokens (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        conn_id     INTEGER NOT NULL REFERENCES ai_connections(id),
        kind        TEXT NOT NULL,                  -- code, access or refresh
        hash        TEXT NOT NULL UNIQUE,
        bound       TEXT NOT NULL,
        created_at  TEXT NOT NULL,
        expires_at  TEXT NOT NULL,
        used_at     TEXT,                           -- the first time
        uses        INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX ai_tokens_conn ON ai_tokens(conn_id, kind)
    """,
    # 25: what Siftar leaves alone (see leave/). "target": an album's or person's
    # Immich id, or the name of one of the operator's own tags. leave_alone_items:
    # the items the list covers, as last read. under_18: items that show someone
    # who was under 18 when they were taken: the yes only, never who or how old.
    """
    CREATE TABLE leave_alone (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        instance    TEXT NOT NULL REFERENCES instances(id),
        kind        TEXT NOT NULL,                  -- album, person, tag
        target      TEXT NOT NULL,
        state       TEXT NOT NULL,                  -- new, ok, gone, refused
        items       INTEGER,
        added_at    TEXT NOT NULL,
        UNIQUE (instance, kind, target)
    );
    CREATE TABLE leave_alone_items (
        instance    TEXT NOT NULL,
        asset_id    TEXT NOT NULL,
        PRIMARY KEY (instance, asset_id)
    ) WITHOUT ROWID;
    CREATE TABLE under_18 (
        instance    TEXT NOT NULL,
        asset_id    TEXT NOT NULL,
        PRIMARY KEY (instance, asset_id)
    ) WITHOUT ROWID
    """,
    # 26: rules on new uploads (see autorules.py). The queue holds items that
    # tag new uploads has finished with; first_job is the first batch that
    # tried an item, if it failed there. The window is which rules (by their
    # place in the rules file) matched the last few new items.
    """
    CREATE TABLE autorules_queue (
        instance   TEXT NOT NULL REFERENCES instances(id),
        asset_id   TEXT NOT NULL,
        found_at   TEXT NOT NULL,
        job_id     INTEGER REFERENCES jobs(id),    -- the batch it is in (NULL: waiting)
        first_job  INTEGER,
        PRIMARY KEY (instance, asset_id)
    );
    CREATE INDEX autorules_queue_job ON autorules_queue(job_id);
    CREATE TABLE autorules_window (
        instance   TEXT NOT NULL,
        asset_id   TEXT NOT NULL,
        seq        INTEGER NOT NULL,
        rules      TEXT NOT NULL,                   -- space-separated numbers
        PRIMARY KEY (instance, asset_id)
    ) WITHOUT ROWID
    """,
    # 27: yes or no answers about the operator's own tags (see learned/answers.py).
    # Per-asset results: they stay in this database, never in logs, reports, job
    # params or audit rows. Not the accuracy check's: nothing there reads them.
    # teach_items: what the open round asks (deleted when it closes); "token"
    # names the picture's file in the RAM disk. "used_in" on an answer: the
    # version that last learned from it (NULL: none yet).
    """
    CREATE TABLE teach_rounds (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        learned_id  INTEGER NOT NULL REFERENCES learned_tags(id),
        instance    TEXT NOT NULL,
        version     INTEGER NOT NULL,               -- whose scores picked the pictures
        state       TEXT NOT NULL,                  -- sampling, fetching, ready, closed
        code        TEXT,                           -- why it closed, when not finished
        job_id      INTEGER REFERENCES jobs(id),
        models      TEXT,                           -- as in check_rounds
        safety      TEXT,                           -- as in check_rounds
        answered    INTEGER,                        -- how many, once closed
        created_at  TEXT NOT NULL,
        ready_at    TEXT,
        closed_at   TEXT
    );
    CREATE TABLE teach_items (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        round_id    INTEGER NOT NULL REFERENCES teach_rounds(id),
        asset_id    TEXT NOT NULL,
        ord         INTEGER NOT NULL,
        state       TEXT NOT NULL,                  -- wait, ready, done, dropped
        token       TEXT
    );
    CREATE INDEX teach_items_round ON teach_items(round_id, ord);
    CREATE TABLE teach_answers (
        learned_id  INTEGER NOT NULL REFERENCES learned_tags(id),
        instance    TEXT NOT NULL,
        asset_id    TEXT NOT NULL,
        answer      TEXT NOT NULL,                  -- yes, no, unsure
        answered_at TEXT NOT NULL,
        used_in     INTEGER,
        PRIMARY KEY (learned_id, asset_id)
    ) WITHOUT ROWID
    """,
    # 28: rules on more than tags (see rules/facts.py). An item in the queue is
    # looked at again later (due_at) if a rule needs a person Immich may not have
    # recognised yet: "again" is set by its batch, "looks" counts the later ones.
    # rule_matches: how many items a rule matched in the last full real run, by a
    # keyed hash of what it asks. people_albums: albums that a rule on people or
    # places fills, whose names no AI app is given.
    """
    ALTER TABLE autorules_queue ADD COLUMN due_at TEXT;
    ALTER TABLE autorules_queue ADD COLUMN looks INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE autorules_queue ADD COLUMN again INTEGER NOT NULL DEFAULT 0;
    CREATE TABLE rule_matches (
        instance   TEXT NOT NULL,
        rule       TEXT NOT NULL,
        items      INTEGER NOT NULL,
        PRIMARY KEY (instance, rule)
    ) WITHOUT ROWID;
    CREATE TABLE people_albums (
        instance   TEXT NOT NULL,
        album_id   TEXT NOT NULL,
        PRIMARY KEY (instance, album_id)
    ) WITHOUT ROWID
    """,
    # 29: piles of look-alike photos without tags (see learned/piles.py). All of
    # it is ids and numbers, never in logs, reports, job params or audit rows.
    # pile_searches: the last finished search of a server. pile_candidates: the
    # work list of one that isn't finished; "usual" marks ordinary photos taken
    # to compare with, "untagged" those to group. pile_items: "ord" is how typical
    # it is (0: most), "close" one that isn't in the pile but looks a lot like it.
    # learned_examples: the examples of an own tag made from a pile. A round of
    # yes or no is now about an own tag or a pile. Rounds are short-lived, so
    # their tables are made anew; the answers stay.
    """
    CREATE TABLE pile_searches (
        instance    TEXT PRIMARY KEY REFERENCES instances(id),
        job_id      INTEGER NOT NULL REFERENCES jobs(id),
        code        TEXT,                           -- why there are no piles
        models      TEXT,                           -- as in teach_rounds
        clip        TEXT NOT NULL,
        list        INTEGER NOT NULL,               -- version of the leave-alone list
        most        INTEGER NOT NULL,               -- a photo with this many tags counts
        photos      INTEGER NOT NULL,               -- without tags
        compared    INTEGER NOT NULL,
        waiting     INTEGER NOT NULL,               -- not looked at by every model
        at          TEXT NOT NULL
    ) WITHOUT ROWID;
    CREATE TABLE pile_candidates (
        instance    TEXT NOT NULL,
        asset_id    TEXT NOT NULL,
        untagged    INTEGER NOT NULL,
        usual       INTEGER NOT NULL,
        PRIMARY KEY (instance, asset_id)
    ) WITHOUT ROWID;
    CREATE TABLE piles (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        instance    TEXT NOT NULL REFERENCES instances(id),
        number      INTEGER NOT NULL,               -- "Pile 3"
        different   INTEGER NOT NULL,               -- photos, near copies counted once
        hidden      INTEGER NOT NULL DEFAULT 0      -- "Not useful": not offered again
    );
    CREATE TABLE pile_items (
        pile_id     INTEGER NOT NULL REFERENCES piles(id),
        asset_id    TEXT NOT NULL,
        ord         INTEGER NOT NULL,
        close       INTEGER NOT NULL DEFAULT 0,
        answer      TEXT,                           -- yes, no, unsure
        PRIMARY KEY (pile_id, asset_id)
    ) WITHOUT ROWID;
    CREATE TABLE learned_examples (
        learned_id  INTEGER NOT NULL REFERENCES learned_tags(id),
        asset_id    TEXT NOT NULL,
        close       INTEGER NOT NULL DEFAULT 0,     -- never learned from, either way
        PRIMARY KEY (learned_id, asset_id)
    ) WITHOUT ROWID;
    DROP TABLE teach_items;
    DROP TABLE teach_rounds;
    CREATE TABLE teach_rounds (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        learned_id  INTEGER REFERENCES learned_tags(id),
        pile_id     INTEGER REFERENCES piles(id),
        instance    TEXT NOT NULL,
        version     INTEGER,                        -- whose scores picked the pictures
        state       TEXT NOT NULL,                  -- sampling, fetching, ready, closed
        code        TEXT,                           -- why it closed, when not finished
        job_id      INTEGER REFERENCES jobs(id),
        models      TEXT,                           -- as in check_rounds
        safety      TEXT,                           -- as in check_rounds
        answered    INTEGER,                        -- how many, once closed
        created_at  TEXT NOT NULL,
        ready_at    TEXT,
        closed_at   TEXT,
        CHECK ((learned_id IS NULL) != (pile_id IS NULL))
    );
    CREATE TABLE teach_items (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        round_id    INTEGER NOT NULL REFERENCES teach_rounds(id),
        asset_id    TEXT NOT NULL,
        ord         INTEGER NOT NULL,
        state       TEXT NOT NULL,                  -- wait, ready, done, dropped
        token       TEXT
    );
    CREATE INDEX teach_items_round ON teach_items(round_id, ord)
    """,
    # 30: duplicate videos Immich misses (see dupvideo/). All of it is ids and
    # numbers, never in logs, reports, job params or audit rows. dup_searches: the
    # last search of a server. "listed": Immich's list was read, and the numbers
    # say what reading the videos would take. dup_videos: the videos it goes over;
    # "take" marks those with another one of a fitting length, "print" is the
    # fingerprint (NULL: not read yet) and "file" Immich's checksum of the file it
    # is of. dup_groups: videos that look the same, "open" until the operator says
    # so ("same"). The rules job goes by those that are "same". dup_apart: two
    # videos the operator said are not the same (a before b).
    """
    CREATE TABLE dup_searches (
        instance    TEXT PRIMARY KEY REFERENCES instances(id),
        job_id      INTEGER NOT NULL REFERENCES jobs(id),
        state       TEXT NOT NULL,                  -- listed, done
        code        TEXT,                           -- why it ended early
        basis       TEXT NOT NULL,
        safety      TEXT NOT NULL,                  -- as in check_rounds
        videos      INTEGER NOT NULL,               -- that can be compared
        fetch       INTEGER NOT NULL,               -- of these, still to be read
        bytes       INTEGER NOT NULL,               -- their files, as far as known
        unsized     INTEGER NOT NULL,               -- those Immich gave no size for
        at          TEXT NOT NULL
    ) WITHOUT ROWID;
    CREATE TABLE dup_videos (
        instance    TEXT NOT NULL,
        asset_id    TEXT NOT NULL,
        file        TEXT,
        length      REAL NOT NULL,                  -- seconds
        size        INTEGER,
        width       INTEGER,
        height      INTEGER,
        take        INTEGER NOT NULL DEFAULT 0,
        print       BLOB,
        seen_job    INTEGER NOT NULL,               -- the last search that listed it
        PRIMARY KEY (instance, asset_id)
    ) WITHOUT ROWID;
    CREATE TABLE dup_groups (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        instance    TEXT NOT NULL REFERENCES instances(id),
        state       TEXT NOT NULL,                  -- open, same
        at          TEXT NOT NULL
    );
    CREATE TABLE dup_group_items (
        group_id    INTEGER NOT NULL REFERENCES dup_groups(id),
        asset_id    TEXT NOT NULL,
        ord         INTEGER NOT NULL,               -- 0: the longest
        file        TEXT,
        length      REAL NOT NULL,
        size        INTEGER,
        width       INTEGER,
        height      INTEGER,
        PRIMARY KEY (group_id, asset_id)
    ) WITHOUT ROWID;
    CREATE TABLE dup_apart (
        instance    TEXT NOT NULL,
        a           TEXT NOT NULL,
        b           TEXT NOT NULL,
        at          TEXT NOT NULL,
        PRIMARY KEY (instance, a, b)
    ) WITHOUT ROWID
    """,
    # 31: what the operator said about tags that would go on nearly every item of a
    # server (tagging/runaway.py). "tag" is the operator's own tag path, as in their
    # mapping. "basis" says what fed the tag then: once that changes, the answer
    # no longer counts.
    """
    CREATE TABLE tag_answers (
        instance    TEXT NOT NULL REFERENCES instances(id),
        tag         TEXT NOT NULL,                  -- without the parent tag
        answer      TEXT NOT NULL,                  -- right, out
        basis       TEXT NOT NULL,
        at          TEXT NOT NULL,
        PRIMARY KEY (instance, tag)
    ) WITHOUT ROWID
    """,
    # 32: where the operator's browser finds an Immich server, for links on the
    # web page. NULL: the address Siftar uses itself. Works for servers from the
    # settings file too, so it isn't in "servers".
    """
    ALTER TABLE instances ADD COLUMN open_url TEXT
    """,
    # 33: when the operator put a finished dry run aside without writing it (see
    # jobs.dismiss). It stays "done", but no longer waits for a review or counts
    # as a dry run they have seen and agreed with. NULL: not put aside.
    """
    ALTER TABLE jobs ADD COLUMN dismissed_at TEXT
    """,
    # 34: the albums to pick from in New transfer, read by the worker when the page
    # asks (see transfer/albums.py). "albums": JSON with ids, names and counts, for
    # five minutes. "missing": JSON, permissions the key lacks for each part.
    """
    CREATE TABLE transfer_lists (
        instance    TEXT PRIMARY KEY REFERENCES instances(id),
        state       TEXT NOT NULL,                  -- wanted, ok, failed
        at          TEXT NOT NULL,                  -- when it was asked for or read
        code        TEXT,
        missing     TEXT,
        albums      TEXT
    ) WITHOUT ROWID
    """,
    # 35: the Photos page (see photos/). What the child-safety labels said about
    # each scored item, how sure the models are of its tags, and the small
    # pictures the open page asked for. Ids, tag paths and numbers only: the
    # pictures are in the RAM disk, under "token". The index lets the worker
    # find new scores without reading the scores themselves.
    """
    CREATE INDEX scores_when ON scores(instance, asset_id, created_at);
    CREATE TABLE photo_items (
        instance    TEXT NOT NULL REFERENCES instances(id),
        asset_id    TEXT NOT NULL,
        state       TEXT NOT NULL,                  -- clear, open, stopped
        basis       TEXT NOT NULL,                  -- models and mapping it was worked out with
        scored_at   TEXT NOT NULL,                  -- its newest score then
        scored_by   INTEGER NOT NULL,               -- and how many there were
        PRIMARY KEY (instance, asset_id)
    ) WITHOUT ROWID;
    CREATE TABLE photo_sure (
        instance    TEXT NOT NULL,
        asset_id    TEXT NOT NULL,
        tag         TEXT NOT NULL,                  -- without the parent tag
        score       REAL NOT NULL,
        cutoff      REAL NOT NULL,
        PRIMARY KEY (instance, asset_id, tag)
    ) WITHOUT ROWID;
    CREATE TABLE photo_pictures (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        instance    TEXT NOT NULL REFERENCES instances(id),
        asset_id    TEXT NOT NULL,
        size        TEXT NOT NULL,                  -- tile, large
        state       TEXT NOT NULL,                  -- wait, ready, none
        token       TEXT,
        bytes       INTEGER NOT NULL DEFAULT 0,
        asked_at    TEXT NOT NULL,
        UNIQUE (instance, asset_id, size)
    )
    """,
    # 36: tags corrected on the Photos page (see photos/fix.py): what a preview
    # covers. "changes": JSON with the tags to put on and take off, "had": Siftar's
    # tags on the item then, by id. No key to jobs, so it doesn't keep a dry run.
    """
    CREATE TABLE photo_fix_items (
        job_id      INTEGER NOT NULL,
        asset_id    TEXT NOT NULL,
        changes     TEXT NOT NULL,
        had         TEXT NOT NULL,
        PRIMARY KEY (job_id, asset_id)
    ) WITHOUT ROWID
    """,
    # 37: Siftar's tags to pick from in New transfer. JSON with tag paths, without
    # the parent tag, for five minutes like the albums.
    """
    ALTER TABLE transfer_lists ADD COLUMN tags TEXT
    """,
]
