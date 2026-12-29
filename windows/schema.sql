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
CREATE INDEX IF NOT EXISTS usage_time ON usage_events(timestamp_ms);
CREATE INDEX IF NOT EXISTS usage_thread ON usage_events(session_id);
CREATE INDEX IF NOT EXISTS quota_time ON quota_snapshots(source,timestamp_ms);
CREATE TABLE IF NOT EXISTS review_responses(response_hash TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS checkpoints (
    file_key TEXT PRIMARY KEY,
    mtime_ns INTEGER NOT NULL,
    byte_offset INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    state TEXT NOT NULL,
    skipped INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS runtime (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    pid INTEGER,
    scanned_files INTEGER,
    read_bytes INTEGER,
    scan_ms INTEGER,
    scan_error TEXT,
    quota_error TEXT
);
INSERT OR IGNORE INTO runtime(singleton) VALUES(1);
CREATE VIEW IF NOT EXISTS non_review_usage AS SELECT * FROM usage_events WHERE is_auto_review=0;
PRAGMA user_version=1;
