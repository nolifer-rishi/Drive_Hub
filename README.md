# Drive Hub

Minimal, local multi-account Google Drive aggregator built with FastAPI, SQLite, and vanilla HTML/CSS/JS.

Connect up to 4 Gmail accounts via OAuth 2.0 and view/search their Drive files and combined storage quota from one plain web page. Files are never stored locally—only Fernet-encrypted refresh tokens are saved in SQLite.

## Stack
- **Backend:** Python 3.11+, FastAPI, Uvicorn, SQLite, `cryptography` (Fernet), `google-api-python-client`, `google-auth-oauthlib`
- **Frontend:** Single static page (`static/index.html`)

## Setup

1. **Create Google OAuth credentials**
   - In [Google Cloud Console](https://console.cloud.google.com/), create a project and enable the **Google Drive API**.
   - Configure the **OAuth consent screen** (External) and add your Gmail addresses under **Test users**.
   - Create an **OAuth client ID** (Web application) with authorized redirect URI:
     ```
     http://localhost:8000/auth/callback
     ```
   - Download the JSON file, rename it to `credentials.json`, and place it in the project root.

2. **Install dependencies**
   ```powershell
   python -m venv venv
   .\venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```

3. **Configure `.env`**
   ```powershell
   Copy-Item .env.example .env
   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```
   Paste the printed key into `.env` as `FERNET_KEY=<key>`.

4. **Run**
   ```powershell
   uvicorn main:app --reload
   ```
   Open `http://localhost:8000` and click **+ Add Account**. On the Google permissions screen, make sure to check the box for **See and download all your Google Drive files**.

## Security Notes
- `.env`, `credentials.json`, and `drive_hub.db` are gitignored and must never be committed.
- Refresh tokens are encrypted at rest with `FERNET_KEY`.
- `GET /api/accounts` never returns tokens.
