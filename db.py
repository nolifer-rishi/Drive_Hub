import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from cryptography.fernet import Fernet

DB_PATH = Path(__file__).parent / "drive_hub.db"


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _fernet() -> Fernet:
    key = os.environ.get("FERNET_KEY", "").strip()
    if not key:
        raise RuntimeError("FERNET_KEY is not set")
    return Fernet(key.encode())


def encrypt_token(token: str) -> str:
    return _fernet().encrypt(token.encode()).decode()


def decrypt_token(encrypted: str) -> str:
    return _fernet().decrypt(encrypted.encode()).decode()


def init_db() -> None:
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS linked_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                label TEXT,
                encrypted_refresh_token TEXT NOT NULL,
                storage_used_bytes INTEGER DEFAULT 0,
                storage_limit_bytes INTEGER DEFAULT 0,
                updated_at TEXT NOT NULL
            )
            """
        )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def count_accounts() -> int:
    with _connect() as conn:
        return conn.execute("SELECT COUNT(*) FROM linked_accounts").fetchone()[0]


def account_exists(email: str) -> bool:
    with _connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM linked_accounts WHERE email = ?", (email,)
        ).fetchone()
        return row is not None


def upsert_account(email: str, label: str, encrypted_refresh_token: str) -> None:
    now = _now()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO linked_accounts (email, label, encrypted_refresh_token, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(email) DO UPDATE SET
                encrypted_refresh_token = excluded.encrypted_refresh_token,
                updated_at = excluded.updated_at
            """,
            (email, label, encrypted_refresh_token, now),
        )


def list_accounts() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT id, email, label, storage_used_bytes, storage_limit_bytes, updated_at
            FROM linked_accounts
            ORDER BY id ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]


def get_accounts_with_tokens(account_id: int | None = None) -> list[dict]:
    with _connect() as conn:
        if account_id is not None:
            rows = conn.execute(
                "SELECT * FROM linked_accounts WHERE id = ?", (account_id,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM linked_accounts ORDER BY id ASC"
            ).fetchall()
        return [dict(r) for r in rows]


def update_quota(account_id: int, used_bytes: int, limit_bytes: int) -> None:
    with _connect() as conn:
        conn.execute(
            """
            UPDATE linked_accounts
            SET storage_used_bytes = ?, storage_limit_bytes = ?, updated_at = ?
            WHERE id = ?
            """,
            (used_bytes, limit_bytes, _now(), account_id),
        )


def delete_account(account_id: int) -> bool:
    with _connect() as conn:
        cur = conn.execute("DELETE FROM linked_accounts WHERE id = ?", (account_id,))
        return cur.rowcount > 0
