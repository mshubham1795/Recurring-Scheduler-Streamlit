-- Recurring Scheduler SQLite Schema
-- Multi-user support with encrypted credential storage

CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    username    TEXT NOT NULL UNIQUE COLLATE NOCASE,
    email       TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    last_login  TEXT
);

CREATE TABLE IF NOT EXISTS credentials (
    user_id             INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    encrypted_password  TEXT NOT NULL,
    updated_at          TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS schedules (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    study       TEXT NOT NULL,
    path        TEXT NOT NULL,
    file        TEXT NOT NULL,
    time        TEXT NOT NULL,
    freq        TEXT NOT NULL DEFAULT 'Weekly',
    days        TEXT DEFAULT '',
    end_date    TEXT DEFAULT '',
    priority    TEXT DEFAULT 'Medium',
    tz          TEXT DEFAULT '',          -- zone the time was entered in ('' = CRON_TZ)
    month_day   TEXT DEFAULT '',          -- Monthly: day(s) of month, e.g. '5' or '1,15'
    week_parity TEXT DEFAULT '',          -- Biweekly: first run date YYYY-MM-DD (then every 14 days)
    run_after   TEXT DEFAULT '',          -- Sequence: 2nd program, run after this one succeeds
    active      INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(owner_id, path, file, time)
);

CREATE TABLE IF NOT EXISTS execution_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    schedule_id INTEGER REFERENCES schedules(id) ON DELETE SET NULL,
    owner_id    INTEGER NOT NULL REFERENCES users(id),
    study       TEXT,
    file_name   TEXT,
    status      TEXT NOT NULL,
    duration_sec REAL,
    message     TEXT,
    executed_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Per-user options. run_via: 'cluwe' (app submits via CLUWE) or
-- 'brainiac' (jobs run from the user's own crontab on Brainiac)
CREATE TABLE IF NOT EXISTS user_settings (
    user_id         INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    run_via         TEXT NOT NULL DEFAULT 'cluwe',
    synced_entries  TEXT NOT NULL DEFAULT '[]',
    last_sync_at    TEXT DEFAULT '',
    last_sync_ok    INTEGER NOT NULL DEFAULT 0,
    last_sync_msg   TEXT DEFAULT '',
    history_until   TEXT DEFAULT '',
    time_zone       TEXT DEFAULT ''        -- zone chosen at the top of the app
);

CREATE INDEX IF NOT EXISTS idx_schedules_active ON schedules(active, owner_id);
CREATE INDEX IF NOT EXISTS idx_schedules_owner ON schedules(owner_id);
CREATE INDEX IF NOT EXISTS idx_exec_log_owner ON execution_log(owner_id, executed_at);
CREATE INDEX IF NOT EXISTS idx_exec_log_schedule ON execution_log(schedule_id);
