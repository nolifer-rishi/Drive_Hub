# Drive Hub

A minimal, local multi-account Google Drive aggregator built with **FastAPI**, **SQLite**, and **vanilla HTML/CSS/JS**.

Connect up to **4 Gmail accounts** via OAuth 2.0 to search, browse, organize, transfer, and pool storage across every Drive from one clean web interface. Drive files are **never duplicated locally**—only Fernet-encrypted refresh tokens and metadata cache rows are stored in SQLite.

![Drive Hub Landing Page](docs/landing.png)

## Features

- **Unified Dashboard & Quota:** View combined storage across all linked accounts, customize account labels (`College`, `Personal`, etc.), and filter by account or file type (`All`, `Folders`, `PDF`, `Docs`, `Images`, `Videos`).
- **In-App Folder Browsing & Drag-and-Drop:** Navigate folders in-app with breadcrumbs (`All / Folder A / Subfolder B`), sort by Name / Size / Modified, and drag files or folders onto folder rows or breadcrumbs to move them (same-account or cross-account).
- **Uploads, Folders & File Actions:** Upload with `Auto` routing (picks the account with the most free space; resumable upload > 5 MB), create folders, rename, download (streams bytes; exports Google Docs/Sheets/Slides), preview inline (`image/*`, `application/pdf`, `text/*`, and Docs/Sheets/Slides), and trash.
- **Cross-Account Copy & Move:** Copy or move regular files directly between connected Gmail accounts (source is only trashed after destination upload completes).
- **Safe RAID 0 Split Upload:** Split large files across multiple Drives inside `_drivehub_chunks` with live pooled free-space checks, per-chunk SHA-256 verification, up to 3 retries, local + multi-Drive JSON manifest backups, streaming reassembly, and manifest import recovery.
- **Duplicates & Trash View:** Scan across all accounts for exact duplicate `(name, size)` files, view Trash, restore items, or delete permanently.
- **Fast Local Cache & Pagination:** SQLite `files_cache` serves instant reloads with a manual **Refresh** button, automatic invalidation on writes, and `nextPageToken` **Load more** pagination.

## Project Structure

```text
drivehub/
├── main.py             # FastAPI backend, OAuth 2.0, Drive API v3 & RAID 0 endpoints
├── db.py               # SQLite schema (linked_accounts, files_cache, virtual_files, virtual_chunks) + Fernet helpers
├── requirements.txt    # Python dependencies
├── .env.example        # Environment variable template
├── .gitignore          # Protects .env, credentials.json, drive_hub.db, venv/, __pycache__/
├── docs/
│   └── landing.png     # Landing page screenshot
└── static/
    ├── landing.html    # Landing page served at GET /
    └── index.html      # Full dashboard served at GET /app
```

## Setup

### 1. Create Google OAuth Credentials
1. Open [Google Cloud Console](https://console.cloud.google.com/) and create/select a project.
2. Enable the **Google Drive API** (*APIs & Services → Library*).
3. Configure the **OAuth consent screen** (*External*) and add your Gmail addresses (up to 4) under **Test users**.
4. Create an **OAuth client ID** (*Web application*) with authorized redirect URI:
   ```text
   http://localhost:8000/auth/callback
   ```
5. Download the JSON file, rename it to `credentials.json`, and place it in the project root.

### 2. Install Dependencies
```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 3. Configure `.env`
```powershell
Copy-Item .env.example .env
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```
Paste the printed key into `.env`:
```env
FERNET_KEY=<your-generated-key>
REDIRECT_URI=http://localhost:8000/auth/callback
GOOGLE_CLIENT_SECRETS=credentials.json
```

### 4. Run
```powershell
uvicorn main:app --reload
```
- Landing page: `http://localhost:8000`
- Dashboard: `http://localhost:8000/app`

Click **+ Add Account** to link each Gmail account. On Google's consent screen, make sure to check the **Google Drive** permission box.

## Key API Routes

| Area | Endpoint |
|---|---|
| Pages | `GET /`, `GET /app` |
| OAuth | `GET /auth/connect`, `GET /auth/callback` |
| Accounts | `GET /api/accounts`, `PATCH /api/accounts/{id}`, `DELETE /api/accounts/{id}` |
| Files & Cache | `GET /api/files?q=&account_id=&parent_id=&trashed=&refresh=&page_tokens=&page_size=` |
| Actions | `POST /api/upload`, `POST /api/folders`, `PATCH /api/files/{acc}/{id}`, `DELETE /api/files/{acc}/{id}` |
| Move & Transfer | `POST /api/files/{acc}/{id}/move`, `POST /api/files/transfer` |
| Preview & Download | `GET /api/files/{acc}/{id}/preview`, `GET /api/files/{acc}/{id}/download` |
| Duplicates & Trash | `GET /api/duplicates`, `POST /api/files/{acc}/{id}/restore`, `DELETE /api/files/{acc}/{id}/permanent` |
| Safe RAID 0 | `GET /api/raid0/files`, `POST /api/raid0/upload`, `GET /api/raid0/files/{id}/download`, `DELETE /api/raid0/files/{id}`, `POST /api/raid0/import-manifest` |

## Notes & Security
- Never commit `.env`, `credentials.json`, `drive_hub.db`, or local `manifests/` backups.
- Refresh tokens are encrypted at rest with `FERNET_KEY` and are never returned by API endpoints.
- `OAUTHLIB_INSECURE_TRANSPORT=1` is set by default for local `http://localhost:8000` development.
- Default `RAID0_CHUNK_SIZE` in `main.py` can be adjusted (`500 * 1024 * 1024` recommended for large files).
