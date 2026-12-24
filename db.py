import json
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
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS files_cache (
                file_id TEXT NOT NULL,
                account_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                mime_type TEXT,
                size INTEGER,
                modified_time TEXT,
                web_view_link TEXT,
                parents_json TEXT,
                trashed INTEGER DEFAULT 0,
                cached_at TEXT NOT NULL,
                PRIMARY KEY (file_id, account_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS virtual_files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                total_size INTEGER NOT NULL,
                mime_type TEXT,
                sha256 TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'uploading',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS virtual_chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                virtual_file_id INTEGER NOT NULL,
                chunk_index INTEGER NOT NULL,
                account_email TEXT NOT NULL,
                drive_file_id TEXT NOT NULL,
                chunk_size INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                UNIQUE(virtual_file_id, chunk_index)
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


def update_account_label(account_id: int, label: str) -> bool:
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE linked_accounts SET label = ?, updated_at = ? WHERE id = ?",
            (label, _now(), account_id),
        )
        return cur.rowcount > 0


def delete_account(account_id: int) -> bool:
    with _connect() as conn:
        conn.execute("DELETE FROM files_cache WHERE account_id = ?", (account_id,))
        cur = conn.execute("DELETE FROM linked_accounts WHERE id = ?", (account_id,))
        return cur.rowcount > 0


def has_cache(account_id: int, trashed: bool = False) -> bool:
    t = 1 if trashed else 0
    with _connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM files_cache WHERE account_id = ? AND trashed = ? LIMIT 1",
            (account_id, t),
        ).fetchone()
        return row is not None


def save_files_cache(
    account_id: int, files: list[dict], trashed: bool = False, replace: bool = False
) -> str:
    now = _now()
    t = 1 if trashed else 0
    with _connect() as conn:
        if replace:
            conn.execute(
                "DELETE FROM files_cache WHERE account_id = ? AND trashed = ?",
                (account_id, t),
            )
        conn.executemany(
            """
            INSERT INTO files_cache (
                file_id, account_id, name, mime_type, size,
                modified_time, web_view_link, parents_json, trashed, cached_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(file_id, account_id) DO UPDATE SET
                name = excluded.name,
                mime_type = excluded.mime_type,
                size = excluded.size,
                modified_time = excluded.modified_time,
                web_view_link = excluded.web_view_link,
                parents_json = excluded.parents_json,
                trashed = excluded.trashed,
                cached_at = excluded.cached_at
            """,
            [
                (
                    f["id"],
                    account_id,
                    f["name"],
                    f.get("mimeType", ""),
                    f.get("size"),
                    f.get("modifiedTime", ""),
                    f.get("webViewLink", ""),
                    json.dumps(f.get("parents") or []),
                    t,
                    now,
                )
                for f in files
            ],
        )
    return now


def query_files_cache(
    account_ids: list[int] | None,
    q: str = "",
    parent_id: str | None = None,
    trashed: bool = False,
) -> tuple[list[dict], str | None]:
    t = 1 if trashed else 0
    sql = """
        SELECT c.file_id, c.account_id, c.name, c.mime_type, c.size,
               c.modified_time, c.web_view_link, c.parents_json, c.cached_at,
               a.email AS account_email, a.label AS account_label
        FROM files_cache c
        JOIN linked_accounts a ON a.id = c.account_id
        WHERE c.trashed = ?
    """
    params: list = [t]
    if account_ids:
        placeholders = ",".join("?" for _ in account_ids)
        sql += f" AND c.account_id IN ({placeholders})"
        params.extend(account_ids)
    term = q.strip().lower()
    if term:
        sql += " AND LOWER(c.name) LIKE ?"
        params.append(f"%{term}%")
    sql += " ORDER BY c.modified_time DESC"

    with _connect() as conn:
        rows = conn.execute(sql, params).fetchall()

    results = []
    cached_at = None
    for r in rows:
        parents = json.loads(r["parents_json"] or "[]")
        if parent_id and parent_id not in parents:
            continue
        if cached_at is None or r["cached_at"] < cached_at:
            cached_at = r["cached_at"]
        results.append(
            {
                "id": r["file_id"],
                "name": r["name"],
                "mimeType": r["mime_type"] or "",
                "size": r["size"],
                "modifiedTime": r["modified_time"] or "",
                "webViewLink": r["web_view_link"] or "",
                "parents": parents,
                "account_id": r["account_id"],
                "account_email": r["account_email"],
                "account_label": r["account_label"] or r["account_email"],
            }
        )
    return results, cached_at


def clear_account_cache(account_id: int) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM files_cache WHERE account_id = ?", (account_id,))


def create_virtual_file(
    name: str, total_size: int, mime_type: str, sha256: str = "", status: str = "uploading"
) -> int:
    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO virtual_files (name, total_size, mime_type, sha256, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (name, total_size, mime_type, sha256, status, _now()),
        )
        return int(cur.lastrowid)


def update_virtual_file(
    vf_id: int, status: str, sha256: str | None = None, total_size: int | None = None
) -> None:
    fields = ["status = ?"]
    params: list = [status]
    if sha256 is not None:
        fields.append("sha256 = ?")
        params.append(sha256)
    if total_size is not None:
        fields.append("total_size = ?")
        params.append(total_size)
    params.append(vf_id)
    with _connect() as conn:
        conn.execute(f"UPDATE virtual_files SET {', '.join(fields)} WHERE id = ?", params)


def add_virtual_chunk(
    vf_id: int,
    chunk_index: int,
    account_email: str,
    drive_file_id: str,
    chunk_size: int,
    sha256: str,
) -> None:
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO virtual_chunks (
                virtual_file_id, chunk_index, account_email, drive_file_id, chunk_size, sha256
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (vf_id, chunk_index, account_email, drive_file_id, chunk_size, sha256),
        )


def list_virtual_files() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM virtual_files ORDER BY id DESC"
        ).fetchall()
        out = []
        for r in rows:
            chunks = conn.execute(
                "SELECT account_email FROM virtual_chunks WHERE virtual_file_id = ? ORDER BY chunk_index ASC",
                (r["id"],),
            ).fetchall()
            emails = sorted({c["account_email"] for c in chunks})
            item = dict(r)
            item["chunk_count"] = len(chunks)
            item["accounts_used"] = emails
            out.append(item)
        return out


def get_virtual_file(vf_id: int) -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM virtual_files WHERE id = ?", (vf_id,)
        ).fetchone()
        if not row:
            return None
        chunks = conn.execute(
            "SELECT * FROM virtual_chunks WHERE virtual_file_id = ? ORDER BY chunk_index ASC",
            (vf_id,),
        ).fetchall()
        item = dict(row)
        item["chunks"] = [dict(c) for c in chunks]
        return item


def delete_virtual_file(vf_id: int) -> bool:
    with _connect() as conn:
        conn.execute("DELETE FROM virtual_chunks WHERE virtual_file_id = ?", (vf_id,))
        cur = conn.execute("DELETE FROM virtual_files WHERE id = ?", (vf_id,))
        return cur.rowcount > 0


def import_virtual_file_manifest(manifest: dict) -> int:
    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO virtual_files (name, total_size, mime_type, sha256, status, created_at)
            VALUES (?, ?, ?, ?, 'complete', ?)
            """,
            (
                manifest["name"],
                int(manifest["total_size"]),
                manifest.get("mime_type") or "application/octet-stream",
                manifest["sha256"],
                manifest.get("created_at") or _now(),
            ),
        )
        vf_id = int(cur.lastrowid)
        conn.executemany(
            """
            INSERT INTO virtual_chunks (
                virtual_file_id, chunk_index, account_email, drive_file_id, chunk_size, sha256
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    vf_id,
                    int(c["chunk_index"]),
                    c["account_email"],
                    c["drive_file_id"],
                    int(c["chunk_size"]),
                    c["sha256"],
                )
                for c in manifest["chunks"]
            ],
        )
        return vf_id
