CREATE TABLE IF NOT EXISTS usage_events (
    event_id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL,
    timestamp_ms INTEGER NOT NULL,
    session_id TEXT,
    parent_session_id TEXT,
    turn_id TEXT,
    source TEXT NOT NULL,
    agent_type TEXT NOT NULL,
    model TEXT,
    service_tier TEXT,
    reasoning_effort TEXT,
    input_tokens INTEGER,
    cached_input_tokens INTEGER,
    cache_write_input_tokens INTEGER,
    output_tokens INTEGER,
    reasoning_output_tokens INTEGER,
    total_tokens INTEGER,
    is_auto_review INTEGER NOT NULL,
    data_quality TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quota_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL,
    timestamp_ms INTEGER NOT NULL,
    source TEXT NOT NULL,
    limit_id TEXT,
    window_minutes INTEGER,
    used_percent REAL,
    resets_at_ms INTEGER,
    plan_type TEXT,
    credits_balance REAL,
    data_quality TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS collector_status (
    device_id TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    collector_version TEXT NOT NULL,
    last_scan_ms INTEGER,
    last_success_ms INTEGER,
    last_quota_success_ms INTEGER,
    last_error TEXT
);
CREATE INDEX IF NOT EXISTS usage_by_time ON usage_events(timestamp_ms);
CREATE INDEX IF NOT EXISTS quota_by_time ON quota_snapshots(timestamp_ms);
CREATE TABLE IF NOT EXISTS local_files (
    file_key TEXT PRIMARY KEY, inode INTEGER, size INTEGER, modified_ns INTEGER,
    offset INTEGER, anchor TEXT, cursor_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS local_sessions (
    session_id TEXT PRIMARY KEY, root_session_id TEXT, is_handoff INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS local_compactions (event_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS local_polls (
    started_ms INTEGER PRIMARY KEY, trigger TEXT NOT NULL, outcome TEXT NOT NULL,
    extra INTEGER NOT NULL, sleep_ms INTEGER NOT NULL, lid_closed INTEGER,
    changed_files INTEGER NOT NULL, new_usage INTEGER NOT NULL, latest_usage_ms INTEGER,
    duration_ms INTEGER NOT NULL, observed_ms INTEGER, windows INTEGER,
    watched INTEGER NOT NULL, watch_errors INTEGER NOT NULL
);
CREATE VIEW IF NOT EXISTS usage_excluding_reviews AS
    SELECT * FROM usage_events WHERE is_auto_review = 0;
PRAGMA user_version = 1;
