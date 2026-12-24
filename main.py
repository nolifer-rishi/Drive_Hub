import asyncio
import json
import os
from pathlib import Path
from urllib.parse import quote

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, RedirectResponse
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build

import db

load_dotenv()
os.environ.setdefault("OAUTHLIB_INSECURE_TRANSPORT", "1")

BASE_DIR = Path(__file__).parent
STATIC_INDEX = BASE_DIR / "static" / "index.html"
REDIRECT_URI = os.environ.get("REDIRECT_URI", "http://localhost:8000/auth/callback")
CLIENT_SECRETS = os.environ.get("GOOGLE_CLIENT_SECRETS", str(BASE_DIR / "credentials.json"))
MAX_ACCOUNTS = 4
SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/drive.readonly",
]

pending_states: dict[str, str | None] = {}

app = FastAPI()
db.init_db()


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


def _append_authuser(url: str, email: str) -> str:
    if not url:
        return ""
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}authuser={quote(email)}"


def _fetch_account_drive(
    account: dict, query: str, page_size: int, cfg: dict
) -> tuple[list[dict], dict | None]:
    try:
        creds = Credentials(
            token=None,
            refresh_token=db.decrypt_token(account["encrypted_refresh_token"]),
            token_uri=cfg.get("token_uri", "https://oauth2.googleapis.com/token"),
            client_id=cfg["client_id"],
            client_secret=cfg["client_secret"],
            scopes=SCOPES,
        )
        service = build("drive", "v3", credentials=creds, cache_discovery=False)

        quota = service.about().get(fields="storageQuota").execute().get("storageQuota", {})
        used = int(quota.get("usage", 0) or 0)
        limit = int(quota.get("limit", 0) or 0)
        db.update_quota(account["id"], used, limit)

        drive_q = "trashed = false"
        term = query.strip()
        if term:
            escaped = term.replace("\\", "\\\\").replace("'", "\\'")
            drive_q += f" and name contains '{escaped}'"

        resp = (
            service.files()
            .list(
                q=drive_q,
                pageSize=page_size,
                fields="files(id,name,mimeType,size,modifiedTime,webViewLink)",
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
                    "account_email": email,
                    "account_label": label,
                }
            )
        return files, None
    except Exception as exc:
        return [], {
            "account_id": account["id"],
            "email": account["email"],
            "error": str(exc),
        }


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


@app.delete("/api/accounts/{account_id}")
def remove_account(account_id: int):
    if not db.delete_account(account_id):
        raise HTTPException(status_code=404, detail="Account not found")
    return {"deleted": True}


@app.get("/api/files")
async def get_files(
    q: str = "",
    account_id: int | None = None,
    page_size: int = Query(default=50, ge=1, le=100),
):
    targets = db.get_accounts_with_tokens(account_id)
    files: list[dict] = []
    errors: list[dict] = []

    if targets:
        try:
            cfg = _client_config()
            results = await asyncio.gather(
                *(asyncio.to_thread(_fetch_account_drive, acc, q, page_size, cfg) for acc in targets)
            )
            for acc_files, err in results:
                files.extend(acc_files)
                if err:
                    errors.append(err)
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
    }
