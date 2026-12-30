CREATE TABLE IF NOT EXISTS dispatch_manifests (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    market TEXT NOT NULL, batch_id TEXT NOT NULL, mode TEXT NOT NULL,
    version INTEGER NOT NULL, unfinished INTEGER NOT NULL, document TEXT NOT NULL,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, market, batch_id)
);
CREATE INDEX IF NOT EXISTS idx_dispatch_open_user ON dispatch_manifests(user_id) WHERE unfinished=1;
CREATE INDEX IF NOT EXISTS idx_dispatch_pending ON dispatch_manifests(user_id, market, mode, unfinished);
CREATE TABLE IF NOT EXISTS dispatch_checkpoints (
    scope TEXT NOT NULL, slot TEXT NOT NULL, version INTEGER NOT NULL, document TEXT NOT NULL,
    PRIMARY KEY (scope, slot)
);
