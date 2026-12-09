-- Cinight v2 Schema Migration 001 (SQLite WAL + Foreign Keys)

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    jellyfin_user_id TEXT NOT NULL UNIQUE,
    username TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0 CHECK (is_admin IN (0, 1)),
    is_disabled INTEGER NOT NULL DEFAULT 0 CHECK (is_disabled IN (0, 1)),
    daily_chat_count INTEGER NOT NULL DEFAULT 0,
    daily_chat_date TEXT,
    created_at TEXT NOT NULL,
    last_login_at TEXT
);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    csrf_token TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at);

CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS media_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    media_type TEXT NOT NULL CHECK (media_type IN ('movie', 'series')),
    tmdb_id INTEGER NOT NULL,
    tvdb_id INTEGER,
    imdb_id TEXT,
    title TEXT NOT NULL,
    original_language TEXT,
    release_year INTEGER,
    digital_release_date TEXT,
    runtime_minutes INTEGER,
    poster_path TEXT,
    genres_json TEXT NOT NULL DEFAULT '[]',
    directors_json TEXT NOT NULL DEFAULT '[]',
    keywords_json TEXT NOT NULL DEFAULT '[]',
    certification TEXT,
    collection_id INTEGER,
    collection_name TEXT,
    series_status TEXT,
    in_production INTEGER NOT NULL DEFAULT 0 CHECK (in_production IN (0, 1)),
    total_seasons INTEGER,
    in_jellyfin_library INTEGER NOT NULL DEFAULT 0 CHECK (in_jellyfin_library IN (0, 1)),
    jellyfin_item_id TEXT,
    jellyfin_added_at TEXT,
    ddd_media_id INTEGER,
    ddd_topics_json TEXT,
    ddd_checked_at TEXT,
    metadata_updated_at TEXT NOT NULL,
    UNIQUE(media_type, tmdb_id)
);

CREATE TABLE IF NOT EXISTS seasons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    media_item_id INTEGER NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    season_number INTEGER NOT NULL CHECK (season_number >= 1),
    name TEXT,
    episode_count INTEGER NOT NULL DEFAULT 0,
    aired_episode_count INTEGER NOT NULL DEFAULT 0,
    first_air_date TEXT,
    finale_air_date TEXT,
    last_episode_type TEXT,
    airing_status TEXT NOT NULL CHECK (
        airing_status IN ('announced', 'airing', 'finished_airing', 'unknown')
    ) DEFAULT 'unknown',
    in_jellyfin_library INTEGER NOT NULL DEFAULT 0 CHECK (in_jellyfin_library IN (0, 1)),
    jellyfin_episode_count INTEGER NOT NULL DEFAULT 0,
    last_checked_at TEXT NOT NULL,
    UNIQUE(media_item_id, season_number)
);

CREATE TABLE IF NOT EXISTS user_watch_progress (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    media_item_id INTEGER NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    season_number INTEGER NOT NULL DEFAULT 0 CHECK (season_number >= 0),
    watched_episodes INTEGER NOT NULL DEFAULT 0,
    partial_pct REAL NOT NULL DEFAULT 0.0,
    is_completed INTEGER NOT NULL DEFAULT 0 CHECK (is_completed IN (0, 1)),
    dropped_flag INTEGER NOT NULL DEFAULT 0 CHECK (dropped_flag IN (0, 1)),
    prompt_dismissed INTEGER NOT NULL DEFAULT 0 CHECK (prompt_dismissed IN (0, 1)),
    first_watched_at TEXT NOT NULL,
    last_watched_at TEXT NOT NULL,
    completed_at TEXT,
    source TEXT NOT NULL CHECK (source IN ('jellyfin_live', 'manual_vault')),
    UNIQUE(user_id, media_item_id, season_number)
);

CREATE TABLE IF NOT EXISTS ratings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    media_item_id INTEGER NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    season_number INTEGER NOT NULL DEFAULT 0 CHECK (season_number >= 0),
    score INTEGER NOT NULL CHECK (score BETWEEN 1 AND 10),
    status TEXT NOT NULL CHECK (status IN ('completed', 'dropped', 'watching')) DEFAULT 'completed',
    liked_traits_json TEXT NOT NULL DEFAULT '[]',
    drop_reasons_json TEXT NOT NULL DEFAULT '[]',
    notes TEXT,
    source TEXT NOT NULL CHECK (source IN ('ui', 'chat')),
    rated_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(user_id, media_item_id, season_number)
);

CREATE TABLE IF NOT EXISTS user_taste_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    rule_type TEXT NOT NULL CHECK (rule_type IN ('anti_trope', 'green_flag', 'ddd_trigger')),
    label TEXT NOT NULL,
    ddd_topic_id INTEGER,
    weight INTEGER NOT NULL CHECK (weight BETWEEN -10 AND 10 AND weight != 0),
    evidence_count INTEGER NOT NULL DEFAULT 1,
    source TEXT NOT NULL CHECK (source IN ('manual', 'rating', 'kill_pitch', 'chat')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(user_id, rule_type, label)
);

CREATE TABLE IF NOT EXISTS pitch_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    media_item_id INTEGER NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    season_number INTEGER NOT NULL DEFAULT 0 CHECK (season_number >= 0),
    status TEXT NOT NULL CHECK (status IN (
        'pitched',
        'killed',
        'waiting_for_finale',
        'pending_approval',
        'approved_searching',
        'downloading',
        'imported',
        'rejected',
        'cancelled',
        'failed'
    )),
    origin TEXT NOT NULL CHECK (origin IN ('chat', 'discover', 'ui', 'season_radar')),
    pacing_vibe TEXT,
    why_youll_bite TEXT,
    rubric_match_json TEXT NOT NULL DEFAULT '{}',
    trope_scan_status TEXT NOT NULL CHECK (
        trope_scan_status IN ('clear', 'red_flag', 'unverified')
    ) DEFAULT 'unverified',
    trope_flags_json TEXT NOT NULL DEFAULT '[]',
    kill_reason TEXT,
    user_note TEXT,
    arr_external_id INTEGER,
    reviewed_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    reviewed_at TEXT,
    admin_note TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_unique_active_download
ON pitch_requests(media_item_id, season_number)
WHERE status IN ('waiting_for_finale', 'pending_approval', 'approved_searching', 'downloading');

CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    action_receipts_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_watch_user_last ON user_watch_progress(user_id, last_watched_at DESC);
CREATE INDEX IF NOT EXISTS idx_ratings_user ON ratings(user_id, score DESC);
CREATE INDEX IF NOT EXISTS idx_rules_user ON user_taste_rules(user_id, rule_type, weight);
CREATE INDEX IF NOT EXISTS idx_pitch_status ON pitch_requests(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_chat_user_created ON chat_messages(user_id, created_at DESC);
