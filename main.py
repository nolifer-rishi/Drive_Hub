import asyncio
import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import threading
from pathlib import Path
from urllib.parse import quote

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload
from pydantic import BaseModel

import db

load_dotenv()
os.environ.setdefault("OAUTHLIB_INSECURE_TRANSPORT", "1")

BASE_DIR = Path(__file__).parent
STATIC_INDEX = BASE_DIR / "static" / "index.html"
STATIC_LANDING = BASE_DIR / "static" / "landing.html"
REDIRECT_URI = os.environ.get("REDIRECT_URI", "http://localhost:8000/auth/callback")
CLIENT_SECRETS = os.environ.get("GOOGLE_CLIENT_SECRETS", str(BASE_DIR / "credentials.json"))
MAX_ACCOUNTS = 4
FOLDER_MIME = "application/vnd.google-apps.folder"
RESUMABLE_THRESHOLD = 5 * 1024 * 1024
RAID0_CHUNK_SIZE = 1024 * 1024
RAID0_FOLDER_NAME = "_drivehub_chunks"
RAID0_RETRIES = 3
MANIFESTS_DIR = BASE_DIR / "manifests"
EXPORT_MAP = {
    "application/vnd.google-apps.document": ("application/pdf", ".pdf"),
    "application/vnd.google-apps.spreadsheet": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xlsx",
    ),
    "application/vnd.google-apps.presentation": (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".pptx",
    ),
    "application/vnd.google-apps.drawing": ("image/png", ".png"),
}
SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/drive",
]

pending_states: dict[str, str | None] = {}
_creds_cache: dict[int, Credentials] = {}
_creds_lock = threading.Lock()
DOWNLOAD_CHUNK_SIZE = 16 * 1024 * 1024
UPLOAD_CHUNK_SIZE = 16 * 1024 * 1024

app = FastAPI()
db.init_db()


class FolderCreate(BaseModel):
    name: str
    account_id: int
    parent_id: str | None = None


class RenameBody(BaseModel):
    name: str


class TransferBody(BaseModel):
    src_account_id: int
    file_id: str
    dst_account_id: int
    dst_parent_id: str | None = None
    delete_source: bool = False


class AccountLabelBody(BaseModel):
    label: str


class MoveBody(BaseModel):
    dst_account_id: int
    dst_parent_id: str | None = None


def _make_flow(state: str | None = None, code_verifier: str | None = None) -> Flow:
    flow = Flow.from_client_secrets_file(
        CLIENT_SECRETS,
        scopes=SCOPES,
        redirect_uri=REDIRECT_URI,
        state=state,
    )
    if code_verifier:
        flow.code_verifier = code_verifier
    return flow


def _client_config() -> dict:
    data = json.loads(Path(CLIENT_SECRETS).read_text(encoding="utf-8"))
    return data.get("web") or data["installed"]


def _escape_drive_q(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _append_authuser(url: str, email: str) -> str:
    if not url:
        return ""
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}authuser={quote(email)}"


def _build_drive_service(account: dict, cfg: dict):
    aid = account["id"]
    with _creds_lock:
        creds = _creds_cache.get(aid)
        if creds is None:
            creds = Credentials(
                token=None,
                refresh_token=db.decrypt_token(account["encrypted_refresh_token"]),
                token_uri=cfg.get("token_uri", "https://oauth2.googleapis.com/token"),
                client_id=cfg["client_id"],
                client_secret=cfg["client_secret"],
                scopes=SCOPES,
            )
            _creds_cache[aid] = creds
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _get_account_or_404(account_id: int) -> dict:
    rows = db.get_accounts_with_tokens(account_id)
    if not rows:
        raise HTTPException(status_code=404, detail="Account not found")
    return rows[0]


def _pick_auto_account(accounts: list[dict]) -> dict:
    if not accounts:
        raise HTTPException(status_code=400, detail="No linked accounts")
    with_limits = [a for a in accounts if (a.get("storage_limit_bytes") or 0) > 0]
    pool = with_limits or accounts
    return max(
        pool,
        key=lambda a: (a.get("storage_limit_bytes") or 0) - (a.get("storage_used_bytes") or 0),
    )


def _fetch_account_drive(
    account: dict,
    query: str,
    parent_id: str | None,
    page_size: int,
    cfg: dict,
    trashed: bool = False,
    page_token: str | None = None,
) -> tuple[list[dict], str | None, dict | None]:
    try:
        service = _build_drive_service(account, cfg)

        if not page_token:
            quota = service.about().get(fields="storageQuota").execute().get("storageQuota", {})
            used = int(quota.get("usage", 0) or 0)
            limit = int(quota.get("limit", 0) or 0)
            db.update_quota(account["id"], used, limit)

        drive_q = "trashed = true" if trashed else "trashed = false"
        if parent_id and not trashed:
            drive_q += f" and '{_escape_drive_q(parent_id)}' in parents"
        term = query.strip()
        if term:
            drive_q += f" and name contains '{_escape_drive_q(term)}'"

        resp = (
            service.files()
            .list(
                q=drive_q,
                pageSize=page_size,
                pageToken=page_token,
                fields="nextPageToken,files(id,name,mimeType,size,modifiedTime,webViewLink,parents)",
                orderBy="modifiedTime desc",
            )
            .execute()
        )
        files = []
        email = account["email"]
        label = account.get("label") or email
        for f in resp.get("files", []):
            files.append(
                {
                    "id": f.get("id", ""),
                    "name": f.get("name", ""),
                    "mimeType": f.get("mimeType", ""),
                    "size": int(f["size"]) if "size" in f else None,
                    "modifiedTime": f.get("modifiedTime", ""),
                    "webViewLink": _append_authuser(f.get("webViewLink", ""), email),
                    "parents": f.get("parents") or [],
                    "account_id": account["id"],
                    "account_email": email,
                    "account_label": label,
                }
            )
        return files, resp.get("nextPageToken"), None
    except Exception as exc:
        return [], None, {
            "account_id": account["id"],
            "email": account["email"],
            "error": str(exc),
        }


def _close_media(media) -> None:
    if media is None:
        return
    try:
        stream = media.stream()
        if stream is not None and not stream.closed:
            stream.close()
    except Exception:
        pass


def _safe_remove(path: str) -> None:
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def _upload_to_drive(
    account: dict, tmp_path: str, filename: str, content_type: str, parent_id: str | None, cfg: dict
) -> dict:
    service = _build_drive_service(account, cfg)
    body: dict = {"name": filename}
    if parent_id:
        body["parents"] = [parent_id]

    media = None
    try:
        resumable = os.path.getsize(tmp_path) > RESUMABLE_THRESHOLD
        if resumable:
            media = MediaFileUpload(
                tmp_path,
                mimetype=content_type,
                resumable=True,
                chunksize=RESUMABLE_THRESHOLD,
            )
            req = service.files().create(
                body=body, media_body=media, fields="id,name,mimeType,size,modifiedTime,webViewLink"
            )
            result = None
            while result is None:
                _, result = req.next_chunk()
            return result

        media = MediaFileUpload(tmp_path, mimetype=content_type, resumable=False)
        return (
            service.files()
            .create(
                body=body, media_body=media, fields="id,name,mimeType,size,modifiedTime,webViewLink"
            )
            .execute()
        )
    finally:
        _close_media(media)


@app.get("/")
def landing():
    return FileResponse(STATIC_LANDING)


@app.get("/app")
def dashboard():
    return FileResponse(STATIC_INDEX)


@app.get("/auth/connect")
def auth_connect():
    if not Path(CLIENT_SECRETS).exists():
        return RedirectResponse("/app?error=" + quote("credentials.json not found"))
    flow = _make_flow()
    auth_url, state = flow.authorization_url(
        access_type="offline",
        prompt="consent select_account",
    )
    pending_states[state] = getattr(flow, "code_verifier", None)
    return RedirectResponse(auth_url)


@app.get("/auth/callback")
def auth_callback(request: Request, state: str = "", error: str = ""):
    if error:
        return RedirectResponse("/app?error=" + quote(error))
    if not state or state not in pending_states:
        raise HTTPException(status_code=400, detail="Invalid OAuth state")
    code_verifier = pending_states.pop(state)

    try:
        flow = _make_flow(state=state, code_verifier=code_verifier)
        flow.fetch_token(authorization_response=str(request.url))
        creds = flow.credentials
        oauth2 = build("oauth2", "v2", credentials=creds, cache_discovery=False)
        email = oauth2.userinfo().get().execute()["email"]

        if not db.account_exists(email) and db.count_accounts() >= MAX_ACCOUNTS:
            return RedirectResponse("/app?error=" + quote("Maximum of 4 accounts allowed"))

        if not creds.refresh_token:
            return RedirectResponse(
                "/app?error=" + quote("No refresh token returned by Google. Try removing app access and reconnecting.")
            )

        encrypted = db.encrypt_token(creds.refresh_token)
        db.upsert_account(email, email.split("@")[0], encrypted)
        return RedirectResponse("/app?connected=" + quote(email))
    except Exception as exc:
        return RedirectResponse("/app?error=" + quote(str(exc)))


@app.get("/api/accounts")
def get_accounts():
    return {"accounts": db.list_accounts()}


@app.patch("/api/accounts/{account_id}")
def rename_account_label(account_id: int, body: AccountLabelBody):
    label = body.label.strip()
    if not label:
        raise HTTPException(status_code=400, detail="Label is required")
    if not db.update_account_label(account_id, label):
        raise HTTPException(status_code=404, detail="Account not found")
    return {"id": account_id, "label": label}


@app.delete("/api/accounts/{account_id}")
def remove_account(account_id: int):
    if not db.delete_account(account_id):
        raise HTTPException(status_code=404, detail="Account not found")
    with _creds_lock:
        _creds_cache.pop(account_id, None)
    return {"deleted": True}


def _fetch_account_files_for_dupes(account: dict, cfg: dict) -> tuple[list[dict], dict | None]:
    try:
        service = _build_drive_service(account, cfg)
        files = []
        email = account["email"]
        label = account.get("label") or email
        page_token = None
        for _ in range(5):
            resp = (
                service.files()
                .list(
                    q=f"trashed = false and mimeType != '{FOLDER_MIME}'",
                    pageSize=100,
                    pageToken=page_token,
                    fields="nextPageToken,files(id,name,mimeType,size,modifiedTime,webViewLink)",
                )
                .execute()
            )
            for f in resp.get("files", []):
                if "size" not in f:
                    continue
                files.append(
                    {
                        "id": f.get("id", ""),
                        "name": f.get("name", ""),
                        "mimeType": f.get("mimeType", ""),
                        "size": int(f["size"]),
                        "modifiedTime": f.get("modifiedTime", ""),
                        "webViewLink": _append_authuser(f.get("webViewLink", ""), email),
                        "account_id": account["id"],
                        "account_email": email,
                        "account_label": label,
                    }
                )
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return files, None
    except Exception as exc:
        return [], {"account_id": account["id"], "email": account["email"], "error": str(exc)}


def _transfer_file_sync(
    src_account: dict,
    dst_account: dict,
    file_id: str,
    dst_parent_id: str | None,
    delete_source: bool,
    cfg: dict,
) -> dict:
    src_service = _build_drive_service(src_account, cfg)
    meta = src_service.files().get(fileId=file_id, fields="name,mimeType").execute()
    name = meta.get("name") or "untitled"
    mime = meta.get("mimeType") or "application/octet-stream"

    if mime == FOLDER_MIME:
        raise HTTPException(status_code=400, detail="Cannot transfer a folder")
    if mime.startswith("application/vnd.google-apps."):
        raise HTTPException(
            status_code=400,
            detail="Cannot transfer native Google Workspace files (Docs/Sheets/Slides); download/export instead.",
        )

    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp_path = tmp.name
            request = src_service.files().get_media(fileId=file_id)
            downloader = MediaIoBaseDownload(tmp, request, chunksize=1024 * 1024)
            done = False
            while not done:
                _, done = downloader.next_chunk()

        created = _upload_to_drive(dst_account, tmp_path, name, mime, dst_parent_id, cfg)
        if delete_source:
            src_service.files().update(fileId=file_id, body={"trashed": True}).execute()
        return {
            "id": created.get("id"),
            "name": created.get("name") or name,
            "src_account_id": src_account["id"],
            "dst_account_id": dst_account["id"],
            "dst_account_email": dst_account["email"],
            "moved": delete_source,
        }
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)


@app.get("/api/files")
async def get_files(
    q: str = "",
    account_id: int | None = None,
    parent_id: str | None = None,
    trashed: bool = False,
    refresh: bool = False,
    page_tokens: str = "",
    page_size: int = Query(default=50, ge=1, le=100),
):
    targets = db.get_accounts_with_tokens(account_id)
    folder_filter = parent_id if (parent_id and account_id is not None and not trashed) else None
    tokens_map: dict[str, str] = {}
    if page_tokens.strip():
        try:
            parsed = json.loads(page_tokens)
            if isinstance(parsed, dict):
                tokens_map = {str(k): str(v) for k, v in parsed.items() if v}
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid page_tokens JSON")

    files: list[dict] = []
    errors: list[dict] = []
    next_page_tokens: dict[str, str] = {}
    cached = False
    cached_at = None

    if targets and not refresh and not tokens_map:
        target_ids = [a["id"] for a in targets]
        cached_files, ts = db.query_files_cache(
            target_ids, q=q, parent_id=folder_filter, trashed=trashed
        )
        all_cached = all(db.has_cache(aid, trashed) for aid in target_ids)
        use_cache = (
            (not folder_filter and not q.strip() and all_cached)
            or bool(cached_files)
        )
        if use_cache:
            accounts = db.list_accounts()
            return {
                "files": cached_files,
                "storage_used_bytes": sum(a["storage_used_bytes"] or 0 for a in accounts),
                "storage_limit_bytes": sum(a["storage_limit_bytes"] or 0 for a in accounts),
                "accounts": accounts,
                "errors": [],
                "cached": True,
                "cached_at": ts,
                "next_page_tokens": {},
            }

    if tokens_map:
        targets = [a for a in targets if str(a["id"]) in tokens_map]

    if targets:
        try:
            cfg = _client_config()
            results = await asyncio.gather(
                *(
                    asyncio.to_thread(
                        _fetch_account_drive,
                        acc,
                        q,
                        folder_filter,
                        page_size,
                        cfg,
                        trashed,
                        tokens_map.get(str(acc["id"])),
                    )
                    for acc in targets
                )
            )
            for acc, (acc_files, next_tok, err) in zip(targets, results):
                files.extend(acc_files)
                if err:
                    errors.append(err)
                else:
                    if next_tok:
                        next_page_tokens[str(acc["id"])] = next_tok
                    replace = not tokens_map and not folder_filter and not q.strip()
                    cached_at = db.save_files_cache(
                        acc["id"], acc_files, trashed=trashed, replace=replace
                    )
        except Exception as exc:
            errors.append({"account_id": None, "email": "system", "error": str(exc)})

    files.sort(key=lambda f: f.get("modifiedTime", ""), reverse=True)
    accounts = db.list_accounts()
    return {
        "files": files,
        "storage_used_bytes": sum(a["storage_used_bytes"] or 0 for a in accounts),
        "storage_limit_bytes": sum(a["storage_limit_bytes"] or 0 for a in accounts),
        "accounts": accounts,
        "errors": errors,
        "cached": cached,
        "cached_at": cached_at,
        "next_page_tokens": next_page_tokens,
    }


@app.get("/api/duplicates")
async def get_duplicates():
    targets = db.get_accounts_with_tokens()
    all_files: list[dict] = []
    errors: list[dict] = []
    if targets:
        try:
            cfg = _client_config()
            results = await asyncio.gather(
                *(asyncio.to_thread(_fetch_account_files_for_dupes, acc, cfg) for acc in targets)
            )
            for acc_files, err in results:
                all_files.extend(acc_files)
                if err:
                    errors.append(err)
        except Exception as exc:
            errors.append({"account_id": None, "email": "system", "error": str(exc)})

    buckets: dict[tuple[str, int], list[dict]] = {}
    for f in all_files:
        key = (f["name"].lower(), f["size"])
        buckets.setdefault(key, []).append(f)

    groups = []
    for (name_lower, size), items in buckets.items():
        if len(items) > 1:
            items.sort(key=lambda x: x.get("modifiedTime", ""), reverse=True)
            groups.append(
                {
                    "key": f"{name_lower}:{size}",
                    "name": items[0]["name"],
                    "size": size,
                    "count": len(items),
                    "items": items,
                }
            )
    groups.sort(key=lambda g: g["size"] * (g["count"] - 1), reverse=True)
    return {"groups": groups, "errors": errors}


@app.post("/api/files/transfer")
async def transfer_file(body: TransferBody):
    if body.delete_source and body.src_account_id == body.dst_account_id and not body.dst_parent_id:
        raise HTTPException(status_code=400, detail="Cannot move a file to the same account root")
    src_account = _get_account_or_404(body.src_account_id)
    dst_account = _get_account_or_404(body.dst_account_id)
    try:
        cfg = _client_config()
        result = await asyncio.to_thread(
            _transfer_file_sync,
            src_account,
            dst_account,
            body.file_id,
            body.dst_parent_id or None,
            body.delete_source,
            cfg,
        )
        db.clear_account_cache(dst_account["id"])
        if body.delete_source:
            db.clear_account_cache(src_account["id"])
        return result
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/files/{account_id}/{file_id}/move")
async def move_file(account_id: int, file_id: str, body: MoveBody):
    dst_parent = (body.dst_parent_id or "").strip() or "root"
    src_account = _get_account_or_404(account_id)
    dst_account = _get_account_or_404(body.dst_account_id)

    if body.dst_account_id == account_id:
        if dst_parent == file_id:
            raise HTTPException(status_code=400, detail="Cannot move a folder into itself")
        try:
            cfg = _client_config()

            def _same_account_move():
                service = _build_drive_service(src_account, cfg)
                meta = (
                    service.files()
                    .get(fileId=file_id, fields="id,name,parents", supportsAllDrives=True)
                    .execute()
                )
                prev_parents = meta.get("parents") or []
                if dst_parent in prev_parents:
                    return {
                        "id": meta.get("id", file_id),
                        "name": meta.get("name", ""),
                        "account_id": account_id,
                        "dst_account_id": body.dst_account_id,
                        "dst_parent_id": dst_parent,
                        "cross_account": False,
                        "moved": False,
                    }
                updated = (
                    service.files()
                    .update(
                        fileId=file_id,
                        addParents=dst_parent,
                        removeParents=",".join(prev_parents),
                        fields="id,name,parents",
                        supportsAllDrives=True,
                    )
                    .execute()
                )
                return {
                    "id": updated.get("id", file_id),
                    "name": updated.get("name", meta.get("name", "")),
                    "account_id": account_id,
                    "dst_account_id": body.dst_account_id,
                    "dst_parent_id": dst_parent,
                    "cross_account": False,
                    "moved": True,
                }

            result = await asyncio.to_thread(_same_account_move)
            if result.get("moved"):
                db.clear_account_cache(account_id)
            return result
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))

    try:
        cfg = _client_config()
        result = await asyncio.to_thread(
            _transfer_file_sync,
            src_account,
            dst_account,
            file_id,
            None if dst_parent == "root" else dst_parent,
            True,
            cfg,
        )
        db.clear_account_cache(account_id)
        db.clear_account_cache(body.dst_account_id)
        return {**result, "dst_parent_id": dst_parent, "cross_account": True}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/upload")
async def upload_file(
    file: UploadFile = File(...),
    account_id: str = Form("auto"),
    parent_id: str | None = Form(None),
):
    if account_id == "auto":
        account = _pick_auto_account(db.get_accounts_with_tokens())
    else:
        try:
            account = _get_account_or_404(int(account_id))
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid account_id")

    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp_path = tmp.name
            shutil.copyfileobj(file.file, tmp)

        cfg = _client_config()
        created = await asyncio.to_thread(
            _upload_to_drive,
            account,
            tmp_path,
            file.filename or "untitled",
            file.content_type or "application/octet-stream",
            parent_id or None,
            cfg,
        )
        db.clear_account_cache(account["id"])
        return {
            "id": created.get("id"),
            "name": created.get("name"),
            "mimeType": created.get("mimeType"),
            "account_id": account["id"],
            "account_email": account["email"],
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)


@app.post("/api/folders")
async def create_folder(body: FolderCreate):
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Folder name is required")
    account = _get_account_or_404(body.account_id)
    try:
        cfg = _client_config()
        meta: dict = {"name": name, "mimeType": FOLDER_MIME}
        if body.parent_id:
            meta["parents"] = [body.parent_id]

        def _create():
            service = _build_drive_service(account, cfg)
            return service.files().create(body=meta, fields="id,name,mimeType").execute()

        created = await asyncio.to_thread(_create)
        db.clear_account_cache(account["id"])
        return {**created, "account_id": account["id"], "account_email": account["email"]}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.patch("/api/files/{account_id}/{file_id}")
async def rename_file(account_id: int, file_id: str, body: RenameBody):
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Name is required")
    account = _get_account_or_404(account_id)
    try:
        cfg = _client_config()

        def _rename():
            service = _build_drive_service(account, cfg)
            return (
                service.files()
                .update(fileId=file_id, body={"name": name}, fields="id,name,mimeType")
                .execute()
            )

        res = await asyncio.to_thread(_rename)
        db.clear_account_cache(account_id)
        return res
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.delete("/api/files/{account_id}/{file_id}")
async def trash_file(account_id: int, file_id: str):
    account = _get_account_or_404(account_id)
    try:
        cfg = _client_config()

        def _trash():
            service = _build_drive_service(account, cfg)
            service.files().update(fileId=file_id, body={"trashed": True}).execute()

        await asyncio.to_thread(_trash)
        db.clear_account_cache(account_id)
        return {"trashed": True, "id": file_id}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/files/{account_id}/{file_id}/restore")
async def restore_file(account_id: int, file_id: str):
    account = _get_account_or_404(account_id)
    try:
        cfg = _client_config()

        def _restore():
            service = _build_drive_service(account, cfg)
            return (
                service.files()
                .update(fileId=file_id, body={"trashed": False}, fields="id,name")
                .execute()
            )

        res = await asyncio.to_thread(_restore)
        db.clear_account_cache(account_id)
        return res
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.delete("/api/files/{account_id}/{file_id}/permanent")
async def delete_file_permanent(account_id: int, file_id: str):
    account = _get_account_or_404(account_id)
    try:
        cfg = _client_config()

        def _delete():
            service = _build_drive_service(account, cfg)
            service.files().delete(fileId=file_id).execute()

        await asyncio.to_thread(_delete)
        db.clear_account_cache(account_id)
        return {"deleted": True, "id": file_id}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


def _stream_drive_file(account_id: int, file_id: str, disposition: str):
    account = _get_account_or_404(account_id)
    try:
        cfg = _client_config()
        service = _build_drive_service(account, cfg)
        meta = service.files().get(fileId=file_id, fields="name,mimeType").execute()
        name = meta.get("name") or "file"
        mime = meta.get("mimeType") or "application/octet-stream"

        if mime == FOLDER_MIME:
            raise HTTPException(status_code=400, detail="Cannot download or preview a folder")

        if mime in EXPORT_MAP:
            if disposition == "inline":
                export_mime, ext = "application/pdf", ".pdf"
            else:
                export_mime, ext = EXPORT_MAP[mime]
            request = service.files().export_media(fileId=file_id, mimeType=export_mime)
            media_type = export_mime
            if not name.lower().endswith(ext):
                name += ext
        else:
            request = service.files().get_media(fileId=file_id)
            media_type = mime

        def _iter_chunks():
            buf = io.BytesIO()
            downloader = MediaIoBaseDownload(buf, request, chunksize=DOWNLOAD_CHUNK_SIZE)
            done = False
            while not done:
                _, done = downloader.next_chunk()
                buf.seek(0)
                yield buf.read()
                buf.seek(0)
                buf.truncate(0)

        headers = {"Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(name)}"}
        return StreamingResponse(_iter_chunks(), media_type=media_type, headers=headers)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/files/{account_id}/{file_id}/download")
def download_file(account_id: int, file_id: str):
    return _stream_drive_file(account_id, file_id, "attachment")


@app.get("/api/files/{account_id}/{file_id}/preview")
def preview_file(account_id: int, file_id: str):
    return _stream_drive_file(account_id, file_id, "inline")


def _safe_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_") or "file"


def _ensure_chunks_folder(service) -> str:
    q = (
        f"name = '{RAID0_FOLDER_NAME}' and mimeType = '{FOLDER_MIME}' "
        "and trashed = false"
    )
    res = service.files().list(q=q, pageSize=1, fields="files(id)").execute()
    existing = res.get("files") or []
    if existing:
        return existing[0]["id"]
    created = (
        service.files()
        .create(body={"name": RAID0_FOLDER_NAME, "mimeType": FOLDER_MIME}, fields="id")
        .execute()
    )
    return created["id"]


def _live_free_space_map(accounts: list[dict], cfg: dict) -> dict[int, int]:
    free_map: dict[int, int] = {}
    for acc in accounts:
        try:
            service = _build_drive_service(acc, cfg)
            quota = service.about().get(fields="storageQuota").execute().get("storageQuota", {})
            used = int(quota.get("usage", 0) or 0)
            limit = int(quota.get("limit", 0) or 0)
            db.update_quota(acc["id"], used, limit)
            free_map[acc["id"]] = max(0, limit - used) if limit > 0 else 0
        except Exception:
            free_map[acc["id"]] = 0
    return free_map


def _upload_chunk_with_verify(
    account: dict,
    folder_id: str,
    chunk_path: str,
    chunk_name: str,
    expected_sha256: str,
    cfg: dict,
) -> dict:
    last_err = None
    for _ in range(RAID0_RETRIES):
        uploaded_id = None
        media = None
        try:
            service = _build_drive_service(account, cfg)
            resumable = os.path.getsize(chunk_path) > RESUMABLE_THRESHOLD
            if resumable:
                media = MediaFileUpload(
                    chunk_path,
                    mimetype="application/octet-stream",
                    resumable=True,
                    chunksize=UPLOAD_CHUNK_SIZE,
                )
                req = service.files().create(
                    body={"name": chunk_name, "parents": [folder_id]},
                    media_body=media,
                    fields="id,name,sha256Checksum",
                )
                result = None
                while result is None:
                    _, result = req.next_chunk()
            else:
                media = MediaFileUpload(
                    chunk_path,
                    mimetype="application/octet-stream",
                    resumable=False,
                )
                result = (
                    service.files()
                    .create(
                        body={"name": chunk_name, "parents": [folder_id]},
                        media_body=media,
                        fields="id,name,sha256Checksum",
                    )
                    .execute()
                )
            uploaded_id = result.get("id")
            remote_hash = (result.get("sha256Checksum") or "").lower()
            if remote_hash and remote_hash != expected_sha256.lower():
                raise RuntimeError(
                    f"Checksum mismatch for {chunk_name}: expected {expected_sha256}, got {remote_hash}"
                )
            return result
        except Exception as exc:
            last_err = exc
            if uploaded_id:
                try:
                    service = _build_drive_service(account, cfg)
                    service.files().update(fileId=uploaded_id, body={"trashed": True}).execute()
                except Exception:
                    pass
        finally:
            _close_media(media)
    raise RuntimeError(f"Chunk {chunk_name} failed after {RAID0_RETRIES} retries: {last_err}")


def _upload_manifest_backup(accounts: list[dict], manifest_name: str, manifest_bytes: bytes, cfg: dict) -> None:
    targets = accounts[:2]
    for acc in targets:
        tmp_path = ""
        media = None
        try:
            service = _build_drive_service(acc, cfg)
            folder_id = _ensure_chunks_folder(service)
            with tempfile.NamedTemporaryFile(delete=False, suffix=".json") as tmp:
                tmp_path = tmp.name
                tmp.write(manifest_bytes)
            media = MediaFileUpload(tmp_path, mimetype="application/json", resumable=False)
            service.files().create(
                body={"name": manifest_name, "parents": [folder_id]},
                media_body=media,
                fields="id",
            ).execute()
        except Exception:
            pass
        finally:
            _close_media(media)
            _safe_remove(tmp_path)


def _trash_orphan_chunks(uploaded: list[tuple[dict, str]], cfg: dict) -> None:
    for acc, drive_file_id in uploaded:
        try:
            service = _build_drive_service(acc, cfg)
            service.files().update(fileId=drive_file_id, body={"trashed": True}).execute()
        except Exception:
            pass


@app.get("/api/raid0/files")
async def list_raid0_files():
    accounts = db.list_accounts()
    connected_emails = {a["email"] for a in accounts}
    total_free = sum(
        max(0, (a.get("storage_limit_bytes") or 0) - (a.get("storage_used_bytes") or 0))
        for a in accounts
        if (a.get("storage_limit_bytes") or 0) > 0
    )
    items = db.list_virtual_files()
    for item in items:
        missing = [e for e in item["accounts_used"] if e not in connected_emails]
        item["missing_accounts"] = missing
        item["all_connected"] = len(missing) == 0
    return {
        "files": items,
        "total_free_bytes": total_free,
        "accounts_connected": len(accounts),
    }


@app.post("/api/raid0/upload")
async def raid0_upload(file: UploadFile = File(...)):
    accounts = db.get_accounts_with_tokens()
    if not accounts:
        raise HTTPException(status_code=400, detail="No linked accounts")

    cfg = _client_config()
    free_map = await asyncio.to_thread(_live_free_space_map, accounts, cfg)
    total_free = sum(free_map.values())

    file.file.seek(0, os.SEEK_END)
    declared_size = file.file.tell()
    file.file.seek(0)
    if declared_size <= 0:
        raise HTTPException(status_code=400, detail="File is empty")
    if total_free < declared_size:
        raise HTTPException(
            status_code=400,
            detail=f"Insufficient pooled free space ({total_free} bytes free, need {declared_size} bytes)",
        )

    filename = file.filename or "untitled"
    mime_type = file.content_type or "application/octet-stream"
    vf_id = db.create_virtual_file(filename, declared_size, mime_type, "", status="uploading")

    folder_cache: dict[int, str] = {}
    uploaded_refs: list[tuple[dict, str]] = []
    manifest_chunks: list[dict] = []
    full_hasher = hashlib.sha256()
    total_written = 0
    chunk_index = 0
    touched_ids: set[int] = set()

    try:
        while True:
            chunk_hasher = hashlib.sha256()
            chunk_size = 0
            tmp_path = ""
            with tempfile.NamedTemporaryFile(delete=False, suffix=".part") as tmp:
                tmp_path = tmp.name
                while chunk_size < RAID0_CHUNK_SIZE:
                    to_read = min(1024 * 1024, RAID0_CHUNK_SIZE - chunk_size)
                    buf = await file.read(to_read)
                    if not buf:
                        break
                    tmp.write(buf)
                    chunk_hasher.update(buf)
                    full_hasher.update(buf)
                    chunk_size += len(buf)

            if chunk_size == 0:
                if tmp_path and os.path.exists(tmp_path):
                    os.remove(tmp_path)
                break

            try:
                candidates = [a for a in accounts if free_map.get(a["id"], 0) >= chunk_size]
                if not candidates:
                    raise RuntimeError("No account has enough free space for the next chunk")
                target = max(candidates, key=lambda a: free_map.get(a["id"], 0))

                if target["id"] not in folder_cache:
                    def _mk_folder(acc=target):
                        svc = _build_drive_service(acc, cfg)
                        return _ensure_chunks_folder(svc)

                    folder_cache[target["id"]] = await asyncio.to_thread(_mk_folder)

                chunk_sha = chunk_hasher.hexdigest()
                chunk_name = f"{_safe_filename(filename)}.vf{vf_id}.part{chunk_index:04d}"
                uploaded = await asyncio.to_thread(
                    _upload_chunk_with_verify,
                    target,
                    folder_cache[target["id"]],
                    tmp_path,
                    chunk_name,
                    chunk_sha,
                    cfg,
                )
                drive_file_id = uploaded["id"]
                uploaded_refs.append((target, drive_file_id))
                free_map[target["id"]] = max(0, free_map[target["id"]] - chunk_size)
                touched_ids.add(target["id"])

                db.add_virtual_chunk(
                    vf_id, chunk_index, target["email"], drive_file_id, chunk_size, chunk_sha
                )
                manifest_chunks.append(
                    {
                        "chunk_index": chunk_index,
                        "account_email": target["email"],
                        "drive_file_id": drive_file_id,
                        "chunk_size": chunk_size,
                        "sha256": chunk_sha,
                    }
                )
                total_written += chunk_size
                chunk_index += 1
            finally:
                if tmp_path and os.path.exists(tmp_path):
                    os.remove(tmp_path)

        full_sha = full_hasher.hexdigest()
        db.update_virtual_file(vf_id, "complete", sha256=full_sha, total_size=total_written)

        manifest = {
            "id": vf_id,
            "name": filename,
            "total_size": total_written,
            "mime_type": mime_type,
            "sha256": full_sha,
            "created_at": db._now(),
            "chunks": manifest_chunks,
        }
        MANIFESTS_DIR.mkdir(parents=True, exist_ok=True)
        manifest_name = f"{vf_id}_{_safe_filename(filename)}.manifest.json"
        manifest_bytes = json.dumps(manifest, indent=2).encode("utf-8")
        (MANIFESTS_DIR / manifest_name).write_bytes(manifest_bytes)

        backup_accounts = sorted(accounts, key=lambda a: free_map.get(a["id"], 0), reverse=True)
        await asyncio.to_thread(_upload_manifest_backup, backup_accounts, manifest_name, manifest_bytes, cfg)

        for aid in touched_ids:
            db.clear_account_cache(aid)

        return manifest
    except HTTPException:
        await asyncio.to_thread(_trash_orphan_chunks, uploaded_refs, cfg)
        db.update_virtual_file(vf_id, "failed")
        raise
    except Exception as exc:
        await asyncio.to_thread(_trash_orphan_chunks, uploaded_refs, cfg)
        db.update_virtual_file(vf_id, "failed")
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/raid0/files/{vf_id}/download")
def raid0_download(vf_id: int):
    vf = db.get_virtual_file(vf_id)
    if not vf:
        raise HTTPException(status_code=404, detail="Virtual file not found")
    chunks = vf.get("chunks") or []
    if not chunks:
        raise HTTPException(status_code=400, detail="Virtual file has no chunks")

    by_email = {a["email"]: a for a in db.get_accounts_with_tokens()}
    missing = sorted({c["account_email"] for c in chunks if c["account_email"] not in by_email})
    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"Missing linked account(s): {', '.join(missing)}",
        )

    cfg = _client_config()

    def _stream_chunks():
        for c in chunks:
            acc = by_email[c["account_email"]]
            service = _build_drive_service(acc, cfg)
            req = service.files().get_media(fileId=c["drive_file_id"])
            buf = io.BytesIO()
            downloader = MediaIoBaseDownload(buf, req, chunksize=DOWNLOAD_CHUNK_SIZE)
            hasher = hashlib.sha256()
            done = False
            while not done:
                _, done = downloader.next_chunk()
                buf.seek(0)
                data = buf.read()
                buf.seek(0)
                buf.truncate(0)
                hasher.update(data)
                yield data
            if hasher.hexdigest().lower() != c["sha256"].lower():
                raise RuntimeError(
                    f"Integrity check failed for chunk {c['chunk_index']} of {vf['name']}"
                )

    headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(vf['name'])}"}
    return StreamingResponse(
        _stream_chunks(),
        media_type=vf.get("mime_type") or "application/octet-stream",
        headers=headers,
    )


@app.delete("/api/raid0/files/{vf_id}")
async def raid0_delete(vf_id: int):
    vf = db.get_virtual_file(vf_id)
    if not vf:
        raise HTTPException(status_code=404, detail="Virtual file not found")

    by_email = {a["email"]: a for a in db.get_accounts_with_tokens()}
    manifest_name = f"{vf_id}_{_safe_filename(vf['name'])}.manifest.json"
    cfg = _client_config()
    warnings: list[str] = []

    def _trash_all():
        for c in vf.get("chunks") or []:
            acc = by_email.get(c["account_email"])
            if not acc:
                warnings.append(f"Account not linked: {c['account_email']} (chunk {c['chunk_index']})")
                continue
            try:
                svc = _build_drive_service(acc, cfg)
                svc.files().update(fileId=c["drive_file_id"], body={"trashed": True}).execute()
                db.clear_account_cache(acc["id"])
            except Exception as exc:
                warnings.append(f"Chunk {c['chunk_index']} ({c['account_email']}): {exc}")
        for acc in by_email.values():
            try:
                svc = _build_drive_service(acc, cfg)
                res = (
                    svc.files()
                    .list(
                        q=f"name = '{_escape_drive_q(manifest_name)}' and trashed = false",
                        fields="files(id)",
                    )
                    .execute()
                )
                for mf in res.get("files") or []:
                    svc.files().update(fileId=mf["id"], body={"trashed": True}).execute()
                    db.clear_account_cache(acc["id"])
            except Exception as exc:
                warnings.append(f"Manifest ({acc['email']}): {exc}")

    await asyncio.to_thread(_trash_all)
    db.delete_virtual_file(vf_id)
    if MANIFESTS_DIR.exists():
        for p in MANIFESTS_DIR.glob(f"{vf_id}_*.manifest.json"):
            try:
                p.unlink()
            except Exception:
                pass
    return {"deleted": True, "id": vf_id, "warnings": warnings}


@app.post("/api/raid0/import-manifest")
async def raid0_import_manifest(file: UploadFile = File(...)):
    try:
        raw = await file.read()
        manifest = json.loads(raw.decode("utf-8"))
        for key in ("name", "total_size", "sha256", "chunks"):
            if key not in manifest:
                raise ValueError(f"Missing required field: {key}")
        if not isinstance(manifest["chunks"], list) or not manifest["chunks"]:
            raise ValueError("Manifest contains no chunks")
        for c in manifest["chunks"]:
            for ck in ("chunk_index", "account_email", "drive_file_id", "chunk_size", "sha256"):
                if ck not in c:
                    raise ValueError(f"Chunk missing field: {ck}")
        vf_id = db.import_virtual_file_manifest(manifest)
        return {"imported": True, "id": vf_id, "name": manifest["name"]}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid manifest JSON: {exc}")
