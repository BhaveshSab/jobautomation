"""Gmail API integration — minimal OAuth (installed-app) flow + send/draft/reply-check.

Setup (one-time, ~5 min, you do it in your browser):
  1. console.cloud.google.com -> create/select project -> enable 'Gmail API'
  2. OAuth consent screen: External, add yourself as test user, scopes: gmail.send, gmail.compose, gmail.readonly
  3. Credentials -> Create OAuth client ID -> Desktop app -> download client_secret.json
     to ~/.config/jobautomation/client_secret.json (or set GMAIL_CLIENT_SECRET)
  4. Run: jobauto gmail-auth   (opens browser, saves ~/.config/jobautomation/token.json)
"""
from __future__ import annotations

import base64
import json
import logging
import mimetypes
import os
import secrets
import threading
import time
import urllib.parse
import webbrowser
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email import encoders
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

log = logging.getLogger("jobauto.gmail")
SCOPES = ["https://www.googleapis.com/auth/gmail.send",
          "https://www.googleapis.com/auth/gmail.compose",
          "https://www.googleapis.com/auth/gmail.readonly"]
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://gmail.googleapis.com/gmail/v1/users/me"
REDIRECT_PORT = 8085


def _expand(p: str) -> Path:
    return Path(os.path.expanduser(p))


def _load_client_secret(path: Path) -> dict:
    data = json.loads(path.read_text())
    installed = data.get("installed") or data.get("web")
    if not installed:
        raise SystemExit(f"{path} does not look like an OAuth client secret (missing 'installed'/'web')")
    return installed


def gmail_auth_flow(settings) -> Path:
    cs_path = _expand(settings.gmail_client_secret)
    if not cs_path.exists():
        raise SystemExit(f"client_secret.json not found at {cs_path}. See MANUAL_STEPS.md step 6.")
    cs = _load_client_secret(cs_path)
    redirect = f"http://localhost:{REDIRECT_PORT}/callback"
    state = secrets.token_urlsafe(16)
    params = {
        "client_id": cs["client_id"],
        "redirect_uri": redirect,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    }
    result: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # silence
            pass

        def do_GET(self):
            if not self.path.startswith("/callback"):
                self.send_error(404)
                return
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if qs.get("state", [""])[0] != state:
                self.send_error(400, "state mismatch")
                return
            result["code"] = qs.get("code", [""])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<h3>jobauto: Gmail connected. You can close this tab.</h3>")

    server = HTTPServer(("127.0.0.1", REDIRECT_PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = AUTH_URL + "?" + urllib.parse.urlencode(params)
    print(f"Opening browser for Google OAuth… if it doesn't open, visit:\n{url}")
    try:
        webbrowser.open(url)
    except Exception:  # noqa: BLE001
        pass
    deadline = time.time() + 300
    while "code" not in result and time.time() < deadline:
        time.sleep(0.5)
    server.shutdown()
    if "code" not in result:
        raise SystemExit("Timed out waiting for OAuth callback (5 min).")

    # form-encoded body must be form data, not json
    body = urllib.parse.urlencode({
        "code": result["code"],
        "client_id": cs["client_id"],
        "client_secret": cs["client_secret"],
        "redirect_uri": redirect,
        "grant_type": "authorization_code",
    }).encode()
    import requests
    r = requests.post(TOKEN_URL, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=30)
    if r.status_code != 200:
        raise SystemExit(f"Token exchange failed: HTTP {r.status_code} {r.text[:300]}")
    token = r.json()
    token["client_id"] = cs["client_id"]
    token["client_secret"] = cs["client_secret"]
    token["obtained_at"] = int(time.time())
    out = _expand(settings.gmail_token)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(token))
    os.chmod(out, 0o600)
    print(f"Saved Gmail token to {out}")
    return out


def _access_token(settings) -> str:
    tok_path = _expand(settings.gmail_token)
    if not tok_path.exists():
        raise SystemExit("Gmail not authorized yet. Run: jobauto gmail-auth  (see MANUAL_STEPS.md step 6)")
    tok = json.loads(tok_path.read_text())
    obtained = int(tok.get("obtained_at", 0))
    expires_in = int(tok.get("expires_in", 3600))
    if time.time() < obtained + expires_in - 60 and tok.get("access_token"):
        return tok["access_token"]
    # refresh
    body = {
        "client_id": tok.get("client_id"),
        "client_secret": tok.get("client_secret"),
        "refresh_token": tok.get("refresh_token"),
        "grant_type": "refresh_token",
    }
    import requests
    r = requests.post(TOKEN_URL, data=body, timeout=30)
    if r.status_code != 200:
        raise SystemExit(f"Gmail token refresh failed: HTTP {r.status_code}. Re-run: jobauto gmail-auth")
    new = r.json()
    tok.update(new)
    tok["obtained_at"] = int(time.time())
    tok_path.write_text(json.dumps(tok))
    os.chmod(tok_path, 0o600)
    return tok["access_token"]


def _build_mime(to_addr: str, subject: str, body: str, attachment_path: str | None = None) -> MIMEMultipart:
    msg = MIMEMultipart()
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain", "utf-8"))
    if attachment_path:
        p = _expand(attachment_path)
        if p.exists():
            ctype, _ = mimetypes.guess_type(p.name)
            maintype, subtype = (ctype.split("/", 1) if ctype else ("application", "octet-stream"))
            with open(p, "rb") as f:
                part = MIMEBase(maintype, subtype)
                part.set_payload(f.read())
                encoders.encode_base64(part)
                part.add_header("Content-Disposition", "attachment", filename=p.name)
                msg.attach(part)
        else:
            log.warning("attachment %s not found — sending without it", p)
    return msg


def _raw(msg: MIMEMultipart) -> str:
    return base64.urlsafe_b64encode(msg.as_bytes()).decode().rstrip("=")


def send_or_draft(settings, *, to_addr: str, subject: str, body: str, attachment_path: str | None) -> dict:
    token = _access_token(settings)
    msg = _build_mime(to_addr, subject, body, attachment_path)
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    import requests
    if settings.send_mode == "send":
        r = requests.post(f"{API}/messages/send", headers=headers, json={"raw": _raw(msg)}, timeout=30)
        if r.status_code not in (200, 202):
            raise RuntimeError(f"Gmail send failed HTTP {r.status_code}: {r.text[:300]}")
        data = r.json()
        return {"mode": "sent", "id": data.get("id"), "threadId": data.get("threadId")}
    r = requests.post(f"{API}/drafts", headers=headers, json={"message": {"raw": _raw(msg)}}, timeout=30)
    if r.status_code not in (200, 201):
        raise RuntimeError(f"Gmail draft failed HTTP {r.status_code}: {r.text[:300]}")
    data = r.json()
    return {"mode": "draft", "id": data.get("id"), "threadId": (data.get("message") or {}).get("threadId")}


def has_reply_from(settings, sender_email: str, after_epoch: int) -> bool:
    """True if any message from sender_email exists after the given epoch (reply detection for follow-ups)."""
    token = _access_token(settings)
    import requests
    after = time.strftime("%Y/%m/%d", time.gmtime(after_epoch))
    q = f"from:({sender_email}) after:{after}"
    r = requests.get(f"{API}/messages", headers={"Authorization": f"Bearer {token}"},
                     params={"q": q, "maxResults": 1}, timeout=20)
    if r.status_code != 200:
        log.info("reply check failed HTTP %s", r.status_code)
        return False
    return bool((r.json() or {}).get("messages"))
