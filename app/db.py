"""SQLite によるデータ保存。"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    domain          TEXT NOT NULL UNIQUE,
    name            TEXT,
    website         TEXT,
    industry        TEXT,
    prefecture      TEXT,
    address         TEXT,
    employees       TEXT,
    summary         TEXT,
    tags            TEXT,            -- カンマ区切り
    fit_score       INTEGER,         -- 自社サービスとの適合度 0-100
    fit_reason      TEXT,
    opt_out_notice  INTEGER DEFAULT 0, -- サイトに「広告・営業メールお断り」等の表示あり
    opt_out_evidence TEXT,
    source_theme    TEXT,
    source_note     TEXT,
    crawl_status    TEXT DEFAULT 'pending', -- pending / ok / no_email / error / robots_denied
    crawl_error     TEXT,
    crawled_at      TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS emails (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id  INTEGER NOT NULL REFERENCES companies(id),
    email       TEXT NOT NULL UNIQUE,
    source_url  TEXT NOT NULL,       -- 公表されていたページ（特定電子メール法上の根拠として保存）
    kind        TEXT,                -- generic / personal / role_excluded
    created_at  TEXT NOT NULL
);

-- 配信停止・バウンス・手動除外。value はメールアドレス、または "@example.co.jp" 形式のドメイン
CREATE TABLE IF NOT EXISTS suppression (
    value       TEXT PRIMARY KEY,
    reason      TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS campaigns (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,
    config_json TEXT,
    created_at  TEXT NOT NULL
);

-- status: selected -> drafted -> approved -> sent / failed / skipped
CREATE TABLE IF NOT EXISTS targets (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
    company_id  INTEGER NOT NULL REFERENCES companies(id),
    email       TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'selected',
    subject     TEXT,
    body        TEXT,
    message_id  TEXT,
    error       TEXT,
    replied     INTEGER DEFAULT 0,
    created_at  TEXT NOT NULL,
    drafted_at  TEXT,
    sent_at     TEXT,
    UNIQUE(campaign_id, company_id)
);
CREATE INDEX IF NOT EXISTS idx_targets_status ON targets(status);
CREATE INDEX IF NOT EXISTS idx_targets_sent_at ON targets(sent_at);

CREATE TABLE IF NOT EXISTS search_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    theme       TEXT NOT NULL,
    query_note  TEXT,
    found       INTEGER,
    run_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    return conn


def kv_get(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def kv_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    conn.commit()


def is_suppressed(conn: sqlite3.Connection, email: str) -> bool:
    email = email.lower()
    domain = "@" + email.split("@", 1)[-1]
    row = conn.execute(
        "SELECT 1 FROM suppression WHERE value IN (?, ?)", (email, domain)
    ).fetchone()
    return row is not None


def add_suppression(conn: sqlite3.Connection, value: str, reason: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO suppression(value, reason, created_at) VALUES(?, ?, ?)",
        (value.strip().lower(), reason, now()),
    )
    # 未送信のターゲットは送らないようにする
    v = value.strip().lower()
    if v.startswith("@"):
        conn.execute(
            "UPDATE targets SET status='skipped', error='suppressed' "
            "WHERE status IN ('selected','drafted','approved') AND lower(email) LIKE ?",
            ("%" + v,),
        )
    else:
        conn.execute(
            "UPDATE targets SET status='skipped', error='suppressed' "
            "WHERE status IN ('selected','drafted','approved') AND lower(email)=?",
            (v,),
        )
    conn.commit()
