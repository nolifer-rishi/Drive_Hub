import asyncio
import io
import json
import os
import shutil
import tempfile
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
REDIRECT_URI = os.environ.get("REDIRECT_URI", "http://localhost:8000/auth/callback")
CLIENT_SECRETS = os.environ.get("GOOGLE_CLIENT_SECRETS", str(BASE_DIR / "credentials.json"))
MAX_ACCOUNTS = 4
FOLDER_MIME = "application/vnd.google-apps.folder"
RESUMABLE_THRESHOLD = 5 * 1024 * 1024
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
    creds = Credentials(
        token=None,
        refresh_token=db.decrypt_token(account["encrypted_refresh_token"]),
        token_uri=cfg.get("token_uri", "https://oauth2.googleapis.com/token"),
        client_id=cfg["client_id"],
        client_secret=cfg["client_secret"],
        scopes=SCOPES,
    )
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


def _upload_to_drive(
    account: dict, tmp_path: str, filename: str, content_type: str, parent_id: str | None, cfg: dict
) -> dict:
    service = _build_drive_service(account, cfg)
    body: dict = {"name": filename}
    if parent_id:
        body["parents"] = [parent_id]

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


@app.get("/")
def index():
    return FileResponse(STATIC_INDEX)


@app.get("/auth/connect")
def auth_connect():
    if not Path(CLIENT_SECRETS).exists():
        return RedirectResponse("/?error=" + quote("credentials.json not found"))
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
        return RedirectResponse("/?error=" + quote(error))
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
            return RedirectResponse("/?error=" + quote("Maximum of 4 accounts allowed"))

        if not creds.refresh_token:
            return RedirectResponse(
                "/?error=" + quote("No refresh token returned by Google. Try removing app access and reconnecting.")
            )

        encrypted = db.encrypt_token(creds.refresh_token)
        db.upsert_account(email, email.split("@")[0], encrypted)
        return RedirectResponse("/")
    except Exception as exc:
        return RedirectResponse("/?error=" + quote(str(exc)))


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
            downloader = MediaIoBaseDownload(buf, request, chunksize=1024 * 1024)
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
