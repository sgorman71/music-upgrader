CREATE TABLE tidal_watch (
    request_id TEXT PRIMARY KEY REFERENCES tidal_add_requests(id) ON DELETE CASCADE,
    queued_at INTEGER,
    checked_at INTEGER,
    outcome TEXT CHECK(outcome IN ('waiting','review','available','error')),
    reason TEXT,
    acknowledged_at INTEGER,
    confirmation_id TEXT REFERENCES edition_confirmations(id)
);
PRAGMA user_version=17;
