-- Idempotent SQLite DDL for the isolated Slack twin plugin.
-- Every table owned by this plugin MUST use the `slack_` prefix.

CREATE TABLE IF NOT EXISTS slack_workspaces (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    domain TEXT NOT NULL UNIQUE,
    enterprise_id TEXT,
    url TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS slack_users (
    id TEXT PRIMARY KEY,
    team_id TEXT NOT NULL,
    name TEXT NOT NULL,
    real_name TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    email TEXT,
    is_bot INTEGER NOT NULL DEFAULT 0 CHECK (is_bot IN (0, 1)),
    is_admin INTEGER NOT NULL DEFAULT 0 CHECK (is_admin IN (0, 1)),
    is_owner INTEGER NOT NULL DEFAULT 0 CHECK (is_owner IN (0, 1)),
    deleted INTEGER NOT NULL DEFAULT 0 CHECK (deleted IN (0, 1)),
    title TEXT NOT NULL DEFAULT '',
    status_text TEXT NOT NULL DEFAULT '',
    status_emoji TEXT NOT NULL DEFAULT '',
    tz TEXT NOT NULL DEFAULT 'UTC',
    updated_at INTEGER NOT NULL,
    FOREIGN KEY (team_id) REFERENCES slack_workspaces(id) ON DELETE CASCADE,
    UNIQUE (team_id, name)
);

CREATE TABLE IF NOT EXISTS slack_channels (
    id TEXT PRIMARY KEY,
    team_id TEXT NOT NULL,
    name TEXT NOT NULL,
    is_channel INTEGER NOT NULL DEFAULT 1 CHECK (is_channel IN (0, 1)),
    is_private INTEGER NOT NULL DEFAULT 0 CHECK (is_private IN (0, 1)),
    is_archived INTEGER NOT NULL DEFAULT 0 CHECK (is_archived IN (0, 1)),
    is_general INTEGER NOT NULL DEFAULT 0 CHECK (is_general IN (0, 1)),
    is_im INTEGER NOT NULL DEFAULT 0 CHECK (is_im IN (0, 1)),
    is_mpim INTEGER NOT NULL DEFAULT 0 CHECK (is_mpim IN (0, 1)),
    creator TEXT,
    topic TEXT NOT NULL DEFAULT '',
    purpose TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    FOREIGN KEY (team_id) REFERENCES slack_workspaces(id) ON DELETE CASCADE,
    FOREIGN KEY (creator) REFERENCES slack_users(id) ON DELETE SET NULL,
    UNIQUE (team_id, name)
);

CREATE TABLE IF NOT EXISTS slack_channel_members (
    channel_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    joined_at INTEGER NOT NULL,
    PRIMARY KEY (channel_id, user_id),
    FOREIGN KEY (channel_id) REFERENCES slack_channels(id) ON DELETE CASCADE,
    FOREIGN KEY (user_id) REFERENCES slack_users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS slack_messages (
    channel_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    user_id TEXT,
    text TEXT NOT NULL DEFAULT '',
    thread_ts TEXT,
    subtype TEXT,
    blocks_json TEXT NOT NULL DEFAULT '[]',
    attachments_json TEXT NOT NULL DEFAULT '[]',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    edited_ts TEXT,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (channel_id, ts),
    FOREIGN KEY (channel_id) REFERENCES slack_channels(id) ON DELETE CASCADE,
    FOREIGN KEY (user_id) REFERENCES slack_users(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS slack_reactions (
    channel_id TEXT NOT NULL,
    message_ts TEXT NOT NULL,
    user_id TEXT NOT NULL,
    name TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (channel_id, message_ts, user_id, name),
    FOREIGN KEY (channel_id, message_ts) REFERENCES slack_messages(channel_id, ts) ON DELETE CASCADE,
    FOREIGN KEY (user_id) REFERENCES slack_users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS slack_pins (
    channel_id TEXT NOT NULL,
    message_ts TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (channel_id, message_ts),
    FOREIGN KEY (channel_id, message_ts) REFERENCES slack_messages(channel_id, ts) ON DELETE CASCADE,
    FOREIGN KEY (created_by) REFERENCES slack_users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS slack_files (
    id TEXT PRIMARY KEY,
    team_id TEXT NOT NULL,
    user_id TEXT,
    channel_id TEXT,
    name TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    mimetype TEXT NOT NULL DEFAULT 'application/octet-stream',
    filetype TEXT NOT NULL DEFAULT '',
    size_bytes INTEGER NOT NULL DEFAULT 0 CHECK (size_bytes >= 0),
    url_private TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    FOREIGN KEY (team_id) REFERENCES slack_workspaces(id) ON DELETE CASCADE,
    FOREIGN KEY (user_id) REFERENCES slack_users(id) ON DELETE SET NULL,
    FOREIGN KEY (channel_id) REFERENCES slack_channels(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_slack_users_team ON slack_users(team_id);
CREATE INDEX IF NOT EXISTS idx_slack_channels_team ON slack_channels(team_id);
CREATE INDEX IF NOT EXISTS idx_slack_messages_thread ON slack_messages(channel_id, thread_ts);
CREATE INDEX IF NOT EXISTS idx_slack_files_channel ON slack_files(channel_id);
