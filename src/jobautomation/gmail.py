"""Gmail API integration — minimal OAuth (installed-app) flow + send/draft + thread-level reply/bounce checks.

Setup (one-time, ~5 min, you do it in your browser):
  1. console.cloud.google.com -> create/select project -> enable 'Gmail API'
  2. OAuth consent screen: External, add yourself as test user, scopes: gmail.send, gmail.compose, gmail.readonly
  3. Credentials -> Create OAuth client ID -> Desktop app -> download client_secret.json
     to ~/.config/jobautomation/client_secret.json (or set GMAIL_CLIENT_SECRET)
  4. Run: jobauto gmail-auth   (opens browser, saves ~/.config/jobautomation/token.json)
"""
from __future__ import annotations

import base64
import email
import json
import logging
import mimetypes
import os
import re
import secrets
import threading
import time
import urllib.parse
import webbrowser
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email import encoders
from email.utils import formataddr
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from .textutil import FREEMAIL_DOMAINS, is_blocked_domain

log = logging.getLogger("jobauto.gmail")
SCOPES = ["https://www.googleapis.com/auth/gmail.send",
          "https://www.googleapis.com/auth/gmail.compose",
          "https://www.googleapis.com/auth/gmail.readonly"]
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://gmail.googleapis.com/gmail/v1/users/me"
REDIRECT_PORT = 8085

BOUNCE_SUBJECT_RE = re.compile(
    r"(undeliverable|delivery\s+status\s+notification|delivery\s+failure|delivery\s+failed|failure\s+notice|"
    r"returned\s+mail|undelivered\s+mail|address\s+not\s+found|mail\s+delivery\s+(?:failed|failure|subsystem)|"
    r"user\s+unknown|mailbox\s+unavailable|message\s+not\s+delivered)", re.I)
AUTO_SUBJ_RE = re.compile(
    r"(out\s*[- ]of\s*office|\booo\b|auto[- ]?reply|automatic\s+(?:reply|response)|away\s+from\s+(?:the\s+)?office|"
    r"on\s+(?:annual\s+|sick\s+|parental\s+)?leave|vacation\s+(?:auto|response|reply)|autoresponder|currently\s+away)", re.I)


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
        raise SystemExit(f"Token exchange failed: HTTP {r.status_code}")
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


_OWN_EMAIL_CACHE = ""


def _own_email(token: str) -> str:
    global _OWN_EMAIL_CACHE
    if _OWN_EMAIL_CACHE:
        return _OWN_EMAIL_CACHE
    try:
        r = _gmail_get(token, "profile")
        if r.status_code == 200:
            _OWN_EMAIL_CACHE = str((r.json() or {}).get("emailAddress") or "").strip()
    except Exception:  # noqa: BLE001
        pass
    return _OWN_EMAIL_CACHE


def _build_mime(to_addr: str, subject: str, body: str, attachment_path: str | None = None,
                *, in_reply_to: str = "", references: str = "", sender_email: str = "",
                display_name: str = "") -> MIMEMultipart:
    msg = MIMEMultipart()
    if sender_email and display_name:
        name = display_name.strip()
        if name.isupper():  # never all-caps sender display name
            name = name.title()
        msg["From"] = formataddr((name, sender_email))
    if to_addr:
        msg["To"] = to_addr
    msg["Subject"] = subject
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = references or in_reply_to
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


def send_or_draft(settings, *, to_addr: str, subject: str, body: str, attachment_path: str | None,
                  thread_id: str = "", in_reply_to: str = "", references: str = "",
                  force_send: bool = False, draft_only: bool = False) -> dict:
    """Send (only when send_mode=='send') or park a draft.

    draft_only=True guarantees a draft is created and NOTHING is ever sent, even if
    SEND_MODE=send — referral emails rely on this hard guarantee.
    """
    if not (to_addr or "").strip():
        # A draft/message without a To: address can never be sent — never create one.
        raise ValueError("refusing to create/send a Gmail message without a recipient (To:) address")
    token = _access_token(settings)
    sender_email = _own_email(token) if getattr(settings, "sender_display_name", "") else ""
    msg = _build_mime(to_addr, subject, body, attachment_path, in_reply_to=in_reply_to,
                      references=references, sender_email=sender_email,
                      display_name=getattr(settings, "sender_display_name", ""))
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    import requests
    if not draft_only and (settings.send_mode == "send" or force_send):
        payload: dict = {"raw": _raw(msg)}
        if thread_id:
            payload["threadId"] = thread_id
        r = requests.post(f"{API}/messages/send", headers=headers, json=payload, timeout=30)
        if r.status_code not in (200, 202):
            raise RuntimeError(f"Gmail send failed HTTP {r.status_code}: {r.text[:200]}")
        data = r.json()
        return {"mode": "sent", "id": data.get("id"), "message_id": data.get("id"), "threadId": data.get("threadId")}
    message_obj: dict = {"raw": _raw(msg)}
    if thread_id:
        message_obj["threadId"] = thread_id
    r = requests.post(f"{API}/drafts", headers=headers, json={"message": message_obj}, timeout=30)
    if r.status_code not in (200, 201):
        raise RuntimeError(f"Gmail draft failed HTTP {r.status_code}: {r.text[:200]}")
    data = r.json()
    return {"mode": "draft", "id": data.get("id"),
            "message_id": (data.get("message") or {}).get("id"),
            "threadId": (data.get("message") or {}).get("threadId")}


def delete_draft(settings, draft_id: str) -> bool:
    """Delete a Gmail draft created by the bot (used when the same post is regenerated)."""
    did = (draft_id or "").strip()
    if not did:
        return False
    token = _access_token(settings)
    import requests
    r = requests.delete(f"{API}/drafts/{did}", headers={"Authorization": f"Bearer {token}"}, timeout=30)
    if r.status_code in (200, 204):
        return True
    if r.status_code == 404:
        return False
    raise RuntimeError(f"Gmail draft delete failed HTTP {r.status_code}: {r.text[:200]}")


class DraftNotFound(RuntimeError):
    """Raised when Gmail returns 404 for a saved draft id (caller creates a replacement draft)."""


def _decode_raw(raw_b64: str) -> bytes:
    pad = "=" * (-len(raw_b64 or "") % 4)
    return base64.urlsafe_b64decode((raw_b64 or "") + pad)


def get_draft(settings, draft_id: str) -> dict | None:
    """Fetch a Gmail draft (full format). Returns None on 404."""
    did = (draft_id or "").strip()
    if not did:
        return None
    token = _access_token(settings)
    import requests
    r = requests.get(f"{API}/drafts/{did}", headers={"Authorization": f"Bearer {token}"},
                     params={"format": "full"}, timeout=30)
    if r.status_code == 404:
        return None
    if r.status_code != 200:
        raise RuntimeError(f"Gmail draft fetch failed HTTP {r.status_code}: {r.text[:200]}")
    return r.json() or {}


def extract_attachments(draft_obj: dict | None) -> list[dict]:
    """Attachment list [{filename, size, mimeType, attachmentId}] from a drafts.get payload (or a simplified mock)."""
    if not draft_obj:
        return []
    if isinstance(draft_obj.get("attachments"), list):
        out = []
        for a in draft_obj["attachments"]:
            if not isinstance(a, dict):
                continue
            out.append({"filename": str(a.get("filename") or a.get("name") or "attachment.pdf"),
                        "size": int(a.get("size") or 0),
                        "mimeType": str(a.get("mimeType") or a.get("mime_type") or "application/pdf"),
                        "attachmentId": str(a.get("attachmentId") or "")})
        return out
    msg = draft_obj.get("message") or {}
    payload = msg.get("payload") or {}
    out: list[dict] = []

    def walk(part: dict) -> None:
        if not isinstance(part, dict):
            return
        fn = str(part.get("filename") or "")
        body = part.get("body") or {}
        if fn:
            size = body.get("size")
            out.append({"filename": fn, "size": int(size or 0),
                        "mimeType": str(part.get("mimeType") or "application/pdf"),
                        "attachmentId": str(body.get("attachmentId") or "")})
        for sub in part.get("parts") or []:
            walk(sub)

    walk(payload)
    return out


def draft_attachments(settings, draft_id: str) -> list[dict]:
    """Attachment list for a saved Gmail draft ([] when the draft is missing)."""
    try:
        return extract_attachments(get_draft(settings, draft_id))
    except DraftNotFound:
        return []


def create_draft(settings, *, to_addr: str, subject: str, body: str, attachment_path: str | None = None,
                 thread_id: str = "") -> dict:
    """Create a Gmail draft unconditionally (never sends, regardless of SEND_MODE)."""
    if not (to_addr or "").strip():
        raise ValueError("refusing to create a Gmail draft without a recipient (To:) address")
    token = _access_token(settings)
    sender_email = _own_email(token) if getattr(settings, "sender_display_name", "") else ""
    msg = _build_mime(to_addr, subject, body, attachment_path, sender_email=sender_email,
                      display_name=getattr(settings, "sender_display_name", ""))
    message_obj: dict = {"raw": _raw(msg)}
    if thread_id:
        message_obj["threadId"] = thread_id
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    import requests
    r = requests.post(f"{API}/drafts", headers=headers, json={"message": message_obj}, timeout=30)
    if r.status_code == 404 and thread_id:
        # stale/deleted thread id: create a fresh standalone draft instead of failing
        message_obj = {"raw": _raw(msg)}
        r = requests.post(f"{API}/drafts", headers=headers, json={"message": message_obj}, timeout=30)
    if r.status_code not in (200, 201):
        raise RuntimeError(f"Gmail draft create failed HTTP {r.status_code}: {r.text[:200]}")
    data = r.json() or {}
    return {"mode": "draft", "id": data.get("id"),
            "message_id": (data.get("message") or {}).get("id"),
            "threadId": (data.get("message") or {}).get("threadId")}


def update_draft(settings, draft_id: str, *, subject: str, body: str, to_addr: str = "",
                 attachment_path: str | None = None) -> dict:
    """Update an existing Gmail draft IN PLACE via users.drafts.update, preserving its attachments.

    The existing raw MIME message is fetched and its attachment parts are copied byte-for-byte into the rebuilt
    message, so updating the body/subject never wipes an attached PDF. Raises DraftNotFound on 404.
    """
    did = (draft_id or "").strip()
    if not did:
        raise DraftNotFound("empty draft id")
    token = _access_token(settings)
    headers = {"Authorization": f"Bearer {token}"}
    import requests
    r = requests.get(f"{API}/drafts/{did}", headers=headers, params={"format": "full"}, timeout=30)
    if r.status_code == 404:
        raise DraftNotFound(f"Gmail draft {did} not found")
    if r.status_code != 200:
        raise RuntimeError(f"Gmail draft fetch failed HTTP {r.status_code}: {r.text[:200]}")
    draft_obj = r.json() or {}
    msg_meta = draft_obj.get("message") or {}
    mid = str(msg_meta.get("id") or "")
    thread_id = str(msg_meta.get("threadId") or "")
    attachments: list[tuple[bytes, str, str, str]] = []  # (payload, maintype, subtype, filename)
    orig_from = orig_to = ""
    if mid:
        mr = requests.get(f"{API}/messages/{mid}", headers=headers, params={"format": "raw"}, timeout=30)
        if mr.status_code != 200:
            raise RuntimeError(f"Gmail message raw fetch failed HTTP {mr.status_code}: {mr.text[:200]}")
        raw = str((mr.json() or {}).get("raw") or "")
        if not raw:
            raise RuntimeError("Gmail message raw payload was empty — cannot preserve attachments safely")
        orig = email.message_from_bytes(_decode_raw(raw))
        orig_from = str(orig.get("From") or "")
        orig_to = str(orig.get("To") or "")
        for part in orig.walk():
            if part.is_multipart():
                continue
            fn = part.get_filename()
            disp = (part.get_content_disposition() or "").lower()
            if fn and (disp == "attachment" or disp == "inline" or part.get_content_maintype() != "text"):
                payload = part.get_payload(decode=True)
                if payload is None:
                    continue
                ctype = part.get_content_type() or "application/octet-stream"
                maintype, _, subtype = ctype.partition("/")
                attachments.append((payload, maintype or "application", subtype or "octet-stream", fn))
    elif attachment_path:
        p = _expand(attachment_path)
        if p.exists():
            ctype, _ = mimetypes.guess_type(p.name)
            maintype, subtype = (ctype.split("/", 1) if ctype else ("application", "octet-stream"))
            attachments.append((p.read_bytes(), maintype, subtype, p.name))

    new_msg = MIMEMultipart()
    if orig_from:
        new_msg["From"] = orig_from
    elif getattr(settings, "sender_display_name", ""):
        own = _own_email(token)
        if own:
            new_msg["From"] = formataddr((settings.sender_display_name.strip(), own))
    recipient = (to_addr or orig_to or "").strip()
    if recipient:
        new_msg["To"] = recipient
    new_msg["Subject"] = subject
    new_msg.attach(MIMEText(body, "plain", "utf-8"))
    for payload, maintype, subtype, fn in attachments:
        part = MIMEBase(maintype, subtype)
        part.set_payload(payload)
        encoders.encode_base64(part)
        part.add_header("Content-Disposition", "attachment", filename=fn)
        new_msg.attach(part)
    message_obj: dict = {"raw": _raw(new_msg)}
    if thread_id:
        message_obj["threadId"] = thread_id
    ur = requests.put(f"{API}/drafts/{did}", headers={**headers, "Content-Type": "application/json"},
                      json={"message": message_obj}, timeout=30)
    if ur.status_code == 404:
        raise DraftNotFound(f"Gmail draft {did} not found on update")
    if ur.status_code not in (200, 201):
        raise RuntimeError(f"Gmail draft update failed HTTP {ur.status_code}: {ur.text[:200]}")
    data = ur.json() or {}
    return {"mode": "draft", "id": data.get("id") or did,
            "message_id": (data.get("message") or {}).get("id") or mid,
            "threadId": (data.get("message") or {}).get("threadId") or thread_id,
            "attachments": [{"filename": fn, "size": len(payload)} for payload, _mt, _st, fn in attachments]}


def _headers_dict(payload: dict) -> dict[str, str]:
    out = {}
    for h in (payload or {}).get("headers") or []:
        out[str(h.get("name", "")).lower()] = str(h.get("value", ""))
    return out


def _extract_addr(from_header: str) -> str:
    m = re.search(r"<([^<>@\s]+@[^<>\s]+)>", from_header or "")
    raw = m.group(1) if m else (from_header or "")
    return raw.strip().strip("\"'").lower()


def _extract_payload_emails(payload: dict) -> str:
    out = []
    body = payload.get("body") or {}
    data = body.get("data")
    if data:
        try:
            out.append(base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="ignore"))
        except Exception:  # noqa: BLE001
            pass
    for part in payload.get("parts") or []:
        out.append(_extract_payload_emails(part))
    return "\n".join(out)


def _is_bounce_message(headers: dict[str, str], snippet: str, payload: dict) -> bool:
    sender = _extract_addr(headers.get("from", ""))
    subj = headers.get("subject", "")
    ctype = headers.get("content-type", "").lower()
    auto = headers.get("auto-submitted", "").lower()
    if sender.startswith(("mailer-daemon@", "postmaster@")) or "mailer-daemon@" in sender or "mail delivery subsystem" in sender:
        return True
    if BOUNCE_SUBJECT_RE.search(subj):
        return True
    if "multipart/report" in ctype or "delivery-status" in ctype:
        return True
    if auto.startswith("auto-") and BOUNCE_SUBJECT_RE.search(snippet or ""):
        return True
    return False


def _is_auto_reply(headers: dict[str, str], subject: str) -> bool:
    auto = (headers.get("auto-submitted") or "").strip().lower()
    if auto.startswith("auto-") and auto != "auto-generated":
        return True
    if AUTO_SUBJ_RE.search(subject or ""):
        return True
    return False


def _after_str(after_epoch: int | float) -> str:
    return time.strftime("%Y/%m/%d", time.gmtime(max(0, after_epoch - 86400)))


def find_sent_message(settings, to_email: str, subject: str = "", after_epoch: int | float = 0) -> dict | None:
    """Locate a manually-sent message from a Gmail draft (SEND_MODE=draft) to sync gmail_draft -> sent."""
    token = _access_token(settings)
    import requests
    q = f"to:{to_email} in:sent"
    if after_epoch:
        q += f" after:{_after_str(after_epoch)}"
    r = requests.get(f"{API}/messages", headers={"Authorization": f"Bearer {token}"},
                     params={"q": q, "maxResults": 10}, timeout=20)
    if r.status_code != 200:
        return None
    want_subj = re.sub(r"(?i)^(re:\s*)+", "", subject or "").strip().lower()
    candidates = []
    for m in (r.json() or {}).get("messages") or []:
        mr = requests.get(f"{API}/messages/{m['id']}", headers={"Authorization": f"Bearer {token}"},
                          params={"format": "metadata", "metadataHeaders": ["Subject", "Message-ID"]}, timeout=20)
        if mr.status_code != 200:
            continue
        msg = mr.json() or {}
        labels = msg.get("labelIds") or []
        if "SENT" not in labels:
            continue
        epoch = int(msg.get("internalDate") or 0) / 1000.0
        if after_epoch and epoch < after_epoch - 120:
            continue
        hdrs = _headers_dict(msg.get("payload") or {})
        got_subj = re.sub(r"(?i)^(re:\s*)+", "", hdrs.get("subject", "")).strip().lower()
        if want_subj and got_subj and got_subj != want_subj and want_subj[:25] not in got_subj:
            continue
        candidates.append((epoch, msg))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    epoch, best = candidates[0]
    hdrs = _headers_dict(best.get("payload") or {})
    return {"id": best.get("id"), "message_id": best.get("id"), "threadId": best.get("threadId"),
            "epoch": epoch, "rfc_message_id": hdrs.get("message-id", "")}


def has_reply_from(settings, sender_email: str, after_epoch: int) -> bool:
    """True if any message from sender_email exists after the given epoch (legacy helper)."""
    try:
        token = _access_token(settings)
    except (SystemExit, Exception):
        return False
    import requests
    after = time.strftime("%Y/%m/%d", time.gmtime(after_epoch))
    q = f"from:({sender_email}) after:{after}"
    try:
        r = requests.get(f"{API}/messages", headers={"Authorization": f"Bearer {token}"},
                         params={"q": q, "maxResults": 1}, timeout=20)
    except Exception:  # noqa: BLE001
        return False
    if r.status_code != 200:
        return False
    return bool((r.json() or {}).get("messages"))


def _gmail_get(token: str, path: str, params: dict | None = None):
    import requests
    return requests.get(f"{API}/{path}", headers={"Authorization": f"Bearer {token}"},
                        params=params or {}, timeout=20)


def inspect_thread(settings, *, contact_email: str, domain: str = "", thread_id: str = "",
                   sent_at_epoch: int | float = 0, gmail_message_id: str = "") -> dict:
    """Inspect a sent conversation in Gmail for replies, bounces, and out-of-office auto-responders.

    Returns: {checked, reply, bounce, auto_reply, detail, thread_id, sent_epoch, rfc_message_id}
    checked=False means Gmail could not be verified (caller MUST fail closed on follow-ups).
    """
    result = {"checked": False, "reply": False, "bounce": False, "auto_reply": False,
              "detail": "", "thread_id": thread_id or "", "sent_epoch": sent_at_epoch, "rfc_message_id": ""}
    if not contact_email:
        result["detail"] = "no contact_email"
        return result
    try:
        token = _access_token(settings)
    except BaseException as e:  # noqa: BLE001 — SystemExit from missing token
        result["detail"] = f"gmail auth unavailable: {str(e)[:120]}"
        return result

    recipient = contact_email.strip().lower()
    own_addr = ""
    try:
        pr = _gmail_get(token, "profile")
        if pr.status_code == 200:
            own_addr = str((pr.json() or {}).get("emailAddress") or "").strip().lower()
    except Exception:  # noqa: BLE001
        pass

    tid = thread_id or ""
    if not tid:
        # Find our original sent message (by RFC id if stored, else to:<recipient> in:sent after date)
        q = f"to:{recipient} in:sent"
        if sent_at_epoch:
            q += f" after:{_after_str(sent_at_epoch)}"
        try:
            lr = _gmail_get(token, "messages", {"q": q, "maxResults": 10})
        except Exception as e:  # noqa: BLE001
            result["detail"] = f"gmail search failed: {type(e).__name__}"
            return result
        if lr.status_code != 200:
            result["detail"] = f"gmail search HTTP {lr.status_code}"
            return result
        msgs = (lr.json() or {}).get("messages") or []
        best = None
        for m in msgs:
            if gmail_message_id and m.get("id") == gmail_message_id:
                best = m
                break
        if best is None and msgs:
            best = msgs[0]
        if best is not None:
            tid = best.get("threadId") or ""
            result["thread_id"] = tid

    messages = []
    if tid:
        try:
            tr = _gmail_get(token, f"threads/{tid}", {"format": "full"})
            if tr.status_code != 200:
                result["detail"] = f"gmail thread fetch HTTP {tr.status_code}"
                return result
            messages = (tr.json() or {}).get("messages") or []
        except Exception as e:  # noqa: BLE001
            result["detail"] = f"gmail thread fetch failed: {type(e).__name__}"
            return result
    else:
        # No thread found: check incoming from recipient + mailer-daemon referencing recipient domain
        q = f"from:({recipient} OR mailer-daemon OR postmaster)"
        if sent_at_epoch:
            q += f" after:{_after_str(sent_at_epoch)}"
        try:
            lr = _gmail_get(token, "messages", {"q": q, "maxResults": 20})
            if lr.status_code != 200:
                result["detail"] = f"gmail incoming search HTTP {lr.status_code}"
                return result
            for m in (lr.json() or {}).get("messages") or []:
                mr = _gmail_get(token, f"messages/{m['id']}", {"format": "full"})
                if mr.status_code == 200:
                    messages.append(mr.json() or {})
        except Exception as e:  # noqa: BLE001
            result["detail"] = f"gmail fallback search failed: {type(e).__name__}"
            return result

    # Sort chronologically to find our original sent message and subsequent incoming events
    def _ts(m):
        try:
            return int(m.get("internalDate") or 0) / 1000.0
        except (ValueError, TypeError):
            return 0.0

    messages.sort(key=_ts)
    sent_ts = float(sent_at_epoch or 0)
    own_gmail_ids = set()
    own_rfc_ids = set()
    last_sent_rfc = ""
    # Identify our own outgoing messages (in thread) so we never count them as a reply
    for m in messages:
        labels = m.get("labelIds") or []
        if "SENT" in labels and "INBOX" not in labels:
            own_gmail_ids.add(m.get("id"))
            rfc_id = _headers_dict(m.get("payload") or {}).get("message-id", "")
            if rfc_id:
                last_sent_rfc = rfc_id  # messages sorted chronologically -> last own sent message
            if gmail_message_id and m.get("id") == gmail_message_id:
                sent_ts = max(sent_ts, _ts(m))
                result["sent_epoch"] = sent_ts
                own_rfc_ids.add(rfc_id)
            elif sent_at_epoch and _ts(m) <= sent_at_epoch + 300:
                own_rfc_ids.add(rfc_id)
    if gmail_message_id and gmail_message_id in own_gmail_ids:
        # anchor sent_ts to our exact message
        for m in messages:
            if m.get("id") == gmail_message_id:
                sent_ts = _ts(m)
                result["sent_epoch"] = sent_ts
                break

    # Match replies from recipient OR same company domain (never match freemail domains broadly)
    dom_norm = (domain or "").split("@")[-1].lower().lstrip("@")
    if dom_norm.startswith("www."):
        dom_norm = dom_norm[4:]
    use_domain_match = bool(dom_norm and "." in dom_norm and dom_norm not in FREEMAIL_DOMAINS and not is_blocked_domain(dom_norm))

    found_bounce = False
    found_reply = False
    found_auto = False
    first_bounce_detail = ""
    first_reply_detail = ""
    first_auto_detail = ""

    for m in messages:
        ts = _ts(m)
        labels = m.get("labelIds") or []
        # Only consider incoming messages (not our own sent ones) after our initial email
        if m.get("id") in own_gmail_ids and "INBOX" not in labels:
            continue
        if sent_ts and ts and ts < sent_ts - 300:
            continue
        payload = m.get("payload") or {}
        hdrs = _headers_dict(payload)
        sender = _extract_addr(hdrs.get("from", ""))
        subject = hdrs.get("subject", "")
        snippet = str(m.get("snippet") or "")
        in_reply_to = hdrs.get("in-reply-to", "")

        if _is_bounce_message(hdrs, snippet, payload):
            # Bounce message or DSN mentioning this thread (also match In-Reply-To or subject)
            found_bounce = True
            if not first_bounce_detail:
                first_bounce_detail = f"bounce/DSN from {sender or 'mailer-daemon'}: {subject[:80]}"
            continue

        # Incoming reply: must be INBOX-labeled or from recipient/company domain (never ourselves)
        is_ours = sender and own_addr and sender == own_addr
        from_recipient = (sender == recipient) if sender else False
        from_domain = (sender.split("@")[-1] == dom_norm) if (sender and use_domain_match) else False
        in_reply_to_us = bool(in_reply_to and any(rfc and rfc in in_reply_to for rfc in own_rfc_ids))

        if (from_recipient or from_domain or ("INBOX" in labels and in_reply_to_us and not is_ours)) and not is_ours:
            if _is_auto_reply(hdrs, subject):
                found_auto = True
                if not first_auto_detail:
                    first_auto_detail = f"auto-responder/OOO from {sender}: {subject[:80]}"
            else:
                found_reply = True
                if not first_reply_detail:
                    first_reply_detail = f"incoming reply from {sender}: {subject[:80]}"

    # Supplementary bounce sweep: some Gmail bounces are NOT threaded with the original email
    if not found_bounce and tid:
        try:
            bq = "from:(mailer-daemon OR postmaster)"
            if sent_ts:
                bq += f" after:{_after_str(int(sent_ts))}"
            br = _gmail_get(token, "messages", {"q": bq, "maxResults": 10})
            if br.status_code == 200:
                for bm in (br.json() or {}).get("messages") or []:
                    mr = _gmail_get(token, f"messages/{bm['id']}", {"format": "full"})
                    if mr.status_code != 200:
                        continue
                    bm_obj = mr.json() or {}
                    b_ts = _ts(bm_obj)
                    if sent_ts and b_ts and b_ts < sent_ts - 120:
                        continue
                    hdrs = _headers_dict(bm_obj.get("payload") or {})
                    snippet = str(bm_obj.get("snippet") or "")
                    body_txt = _extract_payload_emails(bm_obj.get("payload") or "")
                    hay = f"{snippet} {body_txt}"
                    if recipient.lower() in hay.lower() and (_is_bounce_message(hdrs, snippet, bm_obj.get("payload") or {}) or True):
                        found_bounce = True
                        first_bounce_detail = f"unthreaded DSN bounce for {recipient}: {hdrs.get('subject','')[:80]}"
                        break
        except Exception:  # noqa: BLE001
            pass

    result["checked"] = True
    result["rfc_message_id"] = result.get("rfc_message_id") or last_sent_rfc
    result["reply"] = found_reply
    result["bounce"] = found_bounce
    result["auto_reply"] = found_auto and not found_reply  # human reply outranks OOO notice
    if found_bounce:
        result["detail"] = first_bounce_detail or "bounce detected"
    elif found_reply:
        result["detail"] = first_reply_detail or "reply detected"
    elif found_auto:
        result["detail"] = first_auto_detail or "auto-responder detected"
    else:
        result["detail"] = "no reply/bounce in thread"
    return result


def inspect_thread_for_lead(settings, lead_or_row) -> dict:
    def _g(k, default=""):
        try:
            return lead_or_row[k]
        except Exception:  # noqa: BLE001
            return getattr(lead_or_row, k, default)

    sent_ts = 0.0
    sent_at = _g("sent_at", "") or ""
    if sent_at:
        from datetime import datetime, timezone
        try:
            dt = datetime.fromisoformat(str(sent_at).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            sent_ts = dt.timestamp()
        except Exception:  # noqa: BLE001
            pass
    domain = _g("company_domain", "") or _g("domain", "") or ""
    return inspect_thread(settings, contact_email=_g("contact_email", "") or "",
                          domain=domain, thread_id=_g("gmail_thread_id", "") or "",
                          sent_at_epoch=sent_ts, gmail_message_id=_g("gmail_message_id", "") or "")
