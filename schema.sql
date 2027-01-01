PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS requests (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id       TEXT    NOT NULL,
    coords          TEXT    NOT NULL,
    requested_date  TEXT    NOT NULL,
    horizon_at      INTEGER NOT NULL,
    requested_at    INTEGER NOT NULL,
    approved_at     INTEGER,
    approved_by     TEXT,
    denied_at       INTEGER,
    denied_by       TEXT,
    denied_reason   TEXT,
    cancelled_at    INTEGER,
    cancelled_by    TEXT,
    expired_at      INTEGER,
    note            TEXT,
    review_channel_id TEXT,
    review_message_id TEXT,
    dm_failed       INTEGER NOT NULL DEFAULT 0,
    status          TEXT    NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','approved','scheduled','started',
                          'completed','denied','cancelled','expired'))
);

CREATE INDEX IF NOT EXISTS idx_requests_status        ON requests(status);
CREATE INDEX IF NOT EXISTS idx_requests_player_status ON requests(player_id, status);
CREATE INDEX IF NOT EXISTS idx_requests_approved_at   ON requests(approved_at);

CREATE TABLE IF NOT EXISTS mints (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id         INTEGER NOT NULL REFERENCES requests(id),
    player_id          TEXT    NOT NULL,
    coords             TEXT    NOT NULL,
    anchor_at          INTEGER NOT NULL,
    starts_at          INTEGER NOT NULL,
    mint_ends_at       INTEGER NOT NULL,
    cooldown_ends_at   INTEGER NOT NULL,
    started_at         INTEGER,
    completed_at       INTEGER,
    status             TEXT    NOT NULL DEFAULT 'scheduled'
        CHECK (status IN ('scheduled','started','completed','cancelled'))
);

CREATE INDEX IF NOT EXISTS idx_mints_status ON mints(status);
CREATE INDEX IF NOT EXISTS idx_mints_starts ON mints(starts_at);

CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    mint_id     INTEGER NOT NULL REFERENCES mints(id) ON DELETE CASCADE,
    event_type  TEXT    NOT NULL
        -- cooldown_end is only used by older versions of the bot
        CHECK (event_type IN ('mint_start','mint_day2','mint_end','cooldown_end')),
    due_at      INTEGER NOT NULL,
    sent_at     INTEGER,
    UNIQUE (mint_id, event_type)
);

CREATE INDEX IF NOT EXISTS idx_events_due ON events(sent_at, due_at);

CREATE TABLE IF NOT EXISTS audit (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          INTEGER NOT NULL,
    actor_id    TEXT    NOT NULL,
    actor_type  TEXT    NOT NULL CHECK (actor_type IN ('player','council','bot')),
    action      TEXT    NOT NULL,
    target_id   INTEGER,
    details     TEXT
);

CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(ts);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);