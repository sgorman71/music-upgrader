CREATE TABLE backlog_batches(
 id TEXT PRIMARY KEY,scan_id TEXT NOT NULL REFERENCES discovery_scans(id),
 country TEXT NOT NULL,created_at INTEGER NOT NULL,undone_at INTEGER
);
CREATE TABLE backlog_resolutions(
 id INTEGER PRIMARY KEY,album_id INTEGER NOT NULL,country TEXT NOT NULL,
 decision TEXT NOT NULL CHECK(decision IN('keep_current','no_match','no_lossless','snooze')),
 fingerprint TEXT NOT NULL,details_json TEXT NOT NULL CHECK(json_valid(details_json)),
 batch_id TEXT NOT NULL REFERENCES backlog_batches(id),created_at INTEGER NOT NULL,
 expires_at INTEGER,undone_at INTEGER
);
CREATE INDEX backlog_resolution_album ON backlog_resolutions(album_id,country,id DESC);
CREATE TABLE backlog_previews(
 token TEXT PRIMARY KEY,scan_id TEXT NOT NULL REFERENCES discovery_scans(id),
 country TEXT NOT NULL,items_json TEXT NOT NULL CHECK(json_valid(items_json)),
 created_at INTEGER NOT NULL,expires_at INTEGER NOT NULL,batch_id TEXT REFERENCES backlog_batches(id)
);
PRAGMA user_version=16;
