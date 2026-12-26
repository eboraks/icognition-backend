"""
One-time local helper to generate a Gmail OAuth 2.0 refresh token for the
Daily Newsletter Pipeline (`https://www.googleapis.com/auth/gmail.modify`)
and list your Gmail labels so you can verify `GMAIL_NEWSLETTERS_LABEL_ID`.

Usage:
    cd backend
    GMAIL_CLIENT_ID=... GMAIL_CLIENT_SECRET=... uv run python scripts/generate_gmail_refresh_token.py

Notes:
- Create an OAuth 2.0 Client ID of type "Desktop app" in Google Cloud Console
  (APIs & Services -> Credentials).
- Never commit or paste the printed refresh token into git — store it in
  backend/.env locally and Google Secret Manager in production.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Optional

SCOPE = "https://www.googleapis.com/auth/gmail.modify"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
LABELS_URL = "https://gmail.googleapis.com/gmail/v1/users/me/labels"


PROFILE_URL = "https://gmail.googleapis.com/gmail/v1/users/me/profile"


def run_oauth_flow(
    client_id: str,
    client_secret: str,
    port: int = 8765,
    login_hint: Optional[str] = None,
) -> dict:
    redirect_uri = f"http://localhost:{port}/oauth2callback"
    state = secrets.token_urlsafe(24)
    result: dict = {"code": None, "error": None}

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if qs.get("state", [None])[0] != state:
                result["error"] = "OAuth state mismatch"
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"State mismatch. Please retry.")
                return
            if "error" in qs:
                result["error"] = qs["error"][0]
                self.send_response(400)
                self.end_headers()
                self.wfile.write(f"OAuth error: {result['error']}".encode())
                return
            result["code"] = qs.get("code", [None])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(
                b"<h2>Gmail authorization complete!</h2>"
                b"<p>You can close this tab and return to your terminal.</p>"
            )

        def log_message(self, format, *args):  # noqa: A002
            return  # suppress request log noise

    auth_params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",
        "prompt": "select_account consent",
        "state": state,
    }
    if login_hint:
        auth_params["login_hint"] = login_hint
    params = urllib.parse.urlencode(auth_params)
    auth_link = f"{AUTH_URL}?{params}"

    server = HTTPServer(("localhost", port), CallbackHandler)
    print("\nOpening browser for Gmail OAuth authorization...")
    print(f"If the browser does not open automatically, visit:\n  {auth_link}\n")
    webbrowser.open(auth_link)
    server.handle_request()
    server.server_close()

    if result["error"] or not result["code"]:
        raise RuntimeError(f"Authorization failed: {result['error'] or 'no code returned'}")

    # Exchange authorization code for access + refresh token
    token_data = urllib.parse.urlencode(
        {
            "code": result["code"],
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }
    ).encode("utf-8")
    req = urllib.request.Request(TOKEN_URL, data=token_data, method="POST")
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_profile_email(access_token: str) -> str:
    req = urllib.request.Request(
        PROFILE_URL,
        headers={"Authorization": f"Bearer {access_token}"},
    )
    with urllib.request.urlopen(req) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return str(data.get("emailAddress") or "")


def list_labels(access_token: str) -> list:
    req = urllib.request.Request(
        LABELS_URL,
        headers={"Authorization": f"Bearer {access_token}"},
    )
    with urllib.request.urlopen(req) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return data.get("labels") or []


def main() -> int:
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass

    parser = argparse.ArgumentParser(description="Generate Gmail OAuth refresh token for newsletter pipeline")
    parser.add_argument("--client-id", default=os.getenv("GMAIL_CLIENT_ID"))
    parser.add_argument("--client-secret", default=os.getenv("GMAIL_CLIENT_SECRET"))
    parser.add_argument("--login-hint", default=None, help="Gmail address to pre-select (e.g. eboraks@gmail.com)")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    if not args.client_id or not args.client_secret:
        print(
            "Error: Provide GMAIL_CLIENT_ID and GMAIL_CLIENT_SECRET via env vars or --client-id / --client-secret.",
            file=sys.stderr,
        )
        return 1

    tokens = run_oauth_flow(
        args.client_id,
        args.client_secret,
        port=args.port,
        login_hint=args.login_hint,
    )
    refresh_token: Optional[str] = tokens.get("refresh_token")
    access_token: Optional[str] = tokens.get("access_token")

    if not refresh_token:
        print(
            "Warning: Google did not return a refresh_token. Revoke previous app access at "
            "https://myaccount.google.com/permissions and re-run.",
            file=sys.stderr,
        )
        return 1

    print("=" * 70)
    print("SUCCESS! Store this refresh token securely (backend/.env & GCP Secret Manager):")
    print(f"GMAIL_REFRESH_TOKEN={refresh_token}")
    print("=" * 70)

    if access_token:
        try:
            email_addr = get_profile_email(access_token)
            print(f"\nAuthorized Gmail account: {email_addr}")
        except Exception:
            pass
        try:
            labels = list_labels(access_token)
            user_labels = [l for l in labels if l.get("type") == "user"]
            print("\nYour custom Gmail labels (verify GMAIL_NEWSLETTERS_LABEL_ID):")
            for lbl in sorted(user_labels, key=lambda x: x.get("name", "").lower()):
                print(f"  {lbl.get('id'):20s} -> {lbl.get('name')}")
        except Exception as e:
            print(f"\n(Could not list Gmail labels: {e})")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
