#!/usr/bin/env python3
"""
Interactive Multi-Account Quota Manager for Antigravity CLI (agy)
- On startup (when accounts exist): automatically checks quota availability once
- Option 1: Add Account(s) via one-time click in Opera (creates ~/.agy-multi-accounts/<email>/)
- Option 2: Show Quota Availability for ALL saved accounts at once (zero clicks)
- Option 3: Remove a saved account workspace
- Also supports pasting `http://localhost:.../?code=...` via `--paste-url` or OAuth fallback
"""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import gzip
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import platform
import re
import shutil
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

PROFILES_ROOT = Path(
    os.environ.get(
        "AGY_PROFILES_DIR",
        str(Path(__file__).resolve().parent.parent.parent / "data" / "agy_accounts"),
    )
)
CLIENT_CACHE_PATH = PROFILES_ROOT / ".oauth_client.json"
DEFAULT_USD_TO_INR = 93.07
FX_RATE_ENDPOINTS = (
    ("https://open.er-api.com/v6/latest/USD", "open.er-api.com"),
    ("https://api.frankfurter.app/latest?from=USD&to=INR", "frankfurter.app"),
)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"

# daily-cloudcode-pa MUST come first; prod returns stale/unused buckets for consumer accounts
CLOUDCODE_HOSTS = (
    "https://daily-cloudcode-pa.googleapis.com",
    "https://cloudcode-pa.googleapis.com",
)

ANTIGRAVITY_VERSION = "2.37.0"

SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/cclog",
    "https://www.googleapis.com/auth/experimentsandconfigs",
]


def build_client_identity() -> tuple[str, str]:
    """Return (User-Agent, CloudCode platform enum) matching modern Antigravity."""
    sys_name = sys.platform.lower()
    machine = platform.machine().lower()

    arch = "arm64" if machine in ("arm64", "aarch64") else "amd64"
    if sys_name.startswith("win"):
        os_type = "win32"
        plat_enum = "WINDOWS_AMD64" if arch == "amd64" else "PLATFORM_UNSPECIFIED"
    elif sys_name == "darwin":
        os_type = "darwin"
        plat_enum = "DARWIN_ARM64" if arch == "arm64" else "DARWIN_AMD64"
    else:
        os_type = "linux"
        plat_enum = "LINUX_ARM64" if arch == "arm64" else "LINUX_AMD64"

    ua = (
        f"antigravity/hub/{ANTIGRAVITY_VERSION} "
        f"(aidev_client; os_type={os_type}; arch={arch})"
    )
    return ua, plat_enum


ANTIGRAVITY_USER_AGENT, ANTIGRAVITY_PLATFORM = build_client_identity()


def find_agy_binary() -> Path | None:
    """Locate the installed `agy` executable across Windows, macOS, and Linux."""
    env_bin = os.environ.get("AGY_BIN")
    if env_bin and Path(env_bin).is_file():
        return Path(env_bin).resolve()

    which_path = shutil.which("agy")
    if which_path:
        resolved = Path(which_path).resolve()
        if resolved.suffix.lower() in {".cmd", ".bat", ".ps1"}:
            sibling_exe = resolved.with_suffix(".exe")
            if sibling_exe.exists():
                return sibling_exe
        return resolved

    candidates = [
        Path.home() / ".local" / "bin" / "agy",
        Path("/usr/local/bin/agy"),
        Path("/opt/homebrew/bin/agy"),
    ]
    if os.name == "nt":
        for env_var in ("LOCALAPPDATA", "APPDATA", "ProgramFiles"):
            base = os.environ.get(env_var)
            if base:
                candidates.extend([
                    Path(base) / "agy" / "bin" / "agy.exe",
                    Path(base) / "Programs" / "antigravity" / "bin" / "agy.exe",
                ])

    for candidate in candidates:
        if candidate.exists() and candidate.is_file():
            return candidate.resolve()
    return None


def discover_agy_oauth_candidates() -> tuple[list[str], list[str]]:
    """
    Extract candidate (client_ids, client_secrets) from env vars, local cache,
    or the installed `agy` binary.
    Slices `GOCSPX-` matches to 35 chars first so packed Go binary strings never bleed in.
    """
    env_id = os.environ.get("AGY_OAUTH_CLIENT_ID")
    env_secret = os.environ.get("AGY_OAUTH_CLIENT_SECRET")
    if env_id and env_secret:
        return [env_id], [env_secret]

    cached_pair: tuple[str, str] | None = None
    if CLIENT_CACHE_PATH.exists():
        try:
            cached = json.loads(CLIENT_CACHE_PATH.read_text(encoding="utf-8"))
            if cached.get("client_id") and cached.get("client_secret"):
                cached_pair = (cached["client_id"], cached["client_secret"])
        except Exception:
            pass

    agy_bin = find_agy_binary()
    if not agy_bin:
        if cached_pair:
            return [cached_pair[0]], [cached_pair[1]]
        raise RuntimeError(
            "Could not find `agy` binary in PATH or default install directories. "
            "Ensure Antigravity CLI is installed or set AGY_BIN / AGY_OAUTH_CLIENT_ID / AGY_OAUTH_CLIENT_SECRET."
        )

    files_to_scan = [agy_bin]
    if agy_bin.parent.exists():
        for sibling in agy_bin.parent.iterdir():
            if (
                sibling != agy_bin
                and sibling.is_file()
                and sibling.suffix.lower() in {".exe", ".js", ""}
                and sibling.stat().st_size < 150_000_000
            ):
                files_to_scan.append(sibling)

    seen_ids: list[str] = []
    exact_secrets: list[str] = []
    fallback_secrets: list[str] = []

    id_re = re.compile(rb"(\d{10,}-[a-z0-9]+\.apps\.googleusercontent\.com)")
    sec_re = re.compile(rb"(GOCSPX-[A-Za-z0-9_-]{28,64})")

    for fpath in files_to_scan:
        try:
            data = fpath.read_bytes()
        except OSError:
            continue

        for m in id_re.finditer(data):
            cid = m.group(1).decode("utf-8", errors="ignore")
            if cid not in seen_ids:
                seen_ids.append(cid)

        for m in sec_re.finditer(data):
            raw_sec = m.group(1).decode("utf-8", errors="ignore")
            sec_35 = raw_sec[:35]
            if sec_35 not in exact_secrets:
                exact_secrets.append(sec_35)
            if 35 < len(raw_sec) <= 45 and raw_sec not in fallback_secrets:
                fallback_secrets.append(raw_sec)

    seen_secrets = exact_secrets + [
        s for s in fallback_secrets if s not in exact_secrets
    ]

    if not seen_ids or not seen_secrets:
        if cached_pair:
            return [cached_pair[0]], [cached_pair[1]]
        raise RuntimeError(
            f"Could not extract OAuth client credentials from {agy_bin}."
        )

    seen_ids.sort(
        key=lambda c: (
            0
            if c.startswith("1071006060591-tmhssin")
            else (1 if c.startswith("1071006060591-") else 2)
        )
    )

    if cached_pair:
        cid, csec = cached_pair
        seen_ids = [cid] + [x for x in seen_ids if x != cid]
        seen_secrets = [csec] + [x for x in seen_secrets if x != csec]

    return seen_ids, seen_secrets


def save_verified_oauth_pair(client_id: str, client_secret: str) -> None:
    PROFILES_ROOT.mkdir(parents=True, exist_ok=True)
    CLIENT_CACHE_PATH.write_text(
        json.dumps(
            {"client_id": client_id, "client_secret": client_secret}, indent=2
        ),
        encoding="utf-8",
    )


def get_primary_oauth_pair() -> tuple[str, str]:
    cids, csecs = discover_agy_oauth_candidates()
    return cids[0], csecs[0]


def decode_id_token_claims(id_token: str | None) -> dict:
    """Decode JWT payload without external dependencies to read email and domain."""
    if not id_token or "." not in id_token:
        return {}
    try:
        payload_b64 = id_token.split(".")[1]
        padding = "=" * (-len(payload_b64) % 4)
        raw = base64.urlsafe_b64decode(payload_b64 + padding)
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return {}


def fetch_email_from_userinfo(access_token: str) -> str | None:
    """Fallback lookup for account email via Google userinfo endpoint."""
    try:
        req = urllib.request.Request(
            USERINFO_URL,
            headers={"Authorization": f"Bearer {access_token}"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data.get("email")
    except Exception:
        return None


def http_post_json(
    url: str,
    payload: dict,
    access_token: str,
    require_gzip: bool = False,
) -> dict:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "User-Agent": ANTIGRAVITY_USER_AGENT,
        "X-Goog-Api-Client": "google-cloud-sdk vscode_cloudshelleditor/0.1",
    }
    if require_gzip:
        headers["Accept-Encoding"] = "gzip"

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding", "").lower() == "gzip":
            raw = gzip.decompress(raw)
        return json.loads(raw.decode("utf-8"))


def cloudcode_post(
    endpoint_path: str,
    payload: dict,
    access_token: str,
    require_gzip: bool = False,
) -> dict:
    """Call Cloud Code Assist endpoint (daily-cloudcode-pa first, then prod)."""
    last_err: Exception | None = None
    for host in CLOUDCODE_HOSTS:
        url = f"{host}{endpoint_path}"
        try:
            return http_post_json(
                url, payload, access_token, require_gzip=require_gzip
            )
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 401:
                raise
            continue
        except Exception as e:
            last_err = e
            continue
    if last_err:
        raise last_err
    raise RuntimeError(f"Failed calling {endpoint_path}")


def load_token_record(token_path: Path) -> dict:
    raw = token_path.read_text(encoding="utf-8").strip()
    if raw.startswith("{"):
        return json.loads(raw)
    return {"refresh_token": raw}


def save_token_record(token_path: Path, record: dict) -> None:
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(json.dumps(record, indent=2), encoding="utf-8")


def get_valid_access_token(
    token_path: Path, client_id: str, client_secret: str
) -> tuple[str, dict]:
    """Return a valid access_token, silently refreshing via refresh_token if expired."""
    creds = load_token_record(token_path)
    access_token = creds.get("access_token")
    expiry_ms = int(creds.get("expiry_date", 0))
    now_ms = int(time.time() * 1000)

    if access_token and expiry_ms > (now_ms + 300_000):
        return access_token, creds

    refresh_token = creds.get("refresh_token")
    if not refresh_token:
        raise RuntimeError(
            "Access token expired and no refresh_token found. Re-add this account."
        )

    use_id = creds.get("client_id") or client_id
    use_secret = creds.get("client_secret") or client_secret

    form_data = urllib.parse.urlencode({
        "client_id": use_id,
        "client_secret": use_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }).encode("utf-8")

    req = urllib.request.Request(
        TOKEN_URL,
        data=form_data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        refreshed = json.loads(resp.read().decode("utf-8"))

    creds["access_token"] = refreshed["access_token"]
    creds["expiry_date"] = now_ms + int(refreshed.get("expires_in", 3600)) * 1000
    if "refresh_token" in refreshed:
        creds["refresh_token"] = refreshed["refresh_token"]
    if "id_token" in refreshed:
        creds["id_token"] = refreshed["id_token"]

    save_token_record(token_path, creds)
    return creds["access_token"], creds


def format_reset_time(iso_str: str | None, percent_left: float) -> str:
    """Format reset countdown; hide Google's rolling placeholder timer when bucket is 100% full."""
    if percent_left >= 99.95:
        return "-"
    if not iso_str:
        return "-"
    try:
        reset_dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if reset_dt.tzinfo is None:
            reset_dt = reset_dt.replace(tzinfo=timezone.utc)
        delta = reset_dt - datetime.now(timezone.utc)
        total_mins = int(delta.total_seconds() // 60)
        if total_mins <= 0:
            return "Ready now"
        days, rem_mins = divmod(total_mins, 1440)
        hours, mins = divmod(rem_mins, 60)
        if days > 0:
            return f"{days}d {hours}h"
        return f"{hours}h {mins}m" if hours else f"{mins}m"
    except Exception:
        return iso_str


def format_reset_datetime(iso_str: str | None, percent_left: float) -> str:
    """Format exact local Day, Date, and Time for reset; hide placeholder timer when 100% full."""
    if percent_left >= 99.95:
        return "-"
    if not iso_str:
        return "-"
    try:
        reset_dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if reset_dt.tzinfo is None:
            reset_dt = reset_dt.replace(tzinfo=timezone.utc)
        local_dt = reset_dt.astimezone()
        return local_dt.strftime("%a, %d %b %Y %I:%M %p")
    except Exception:
        return iso_str


def list_saved_workspaces() -> list[Path]:
    if not PROFILES_ROOT.exists():
        return []
    return sorted(
        [
            p
            for p in PROFILES_ROOT.iterdir()
            if p.is_dir() and not p.name.startswith(".")
        ]
    )


def parse_redirect_url(pasted_url: str) -> tuple[str, str]:
    """
    Extract (authorization_code, redirect_uri) from a browser redirect URL like:
    http://localhost:63743/?iss=...&code=4/0AUn6Hd-...&scope=...
    """
    cleaned = pasted_url.strip().strip('"').strip("'")
    parsed = urllib.parse.urlparse(cleaned)
    params = urllib.parse.parse_qs(parsed.query)

    if "error" in params:
        raise ValueError(f"OAuth URL returned error: {params['error'][0]}")
    if "code" not in params or not params["code"][0]:
        raise ValueError(
            "No `code=` parameter found in the pasted URL. Copy the full `http://localhost:...` address from Opera."
        )
    if not parsed.scheme or not parsed.netloc:
        raise ValueError(
            "Invalid URL format. Expected `http://localhost:<port>/?code=...`"
        )

    path = "" if parsed.path in ("", "/") else parsed.path
    redirect_uri = f"{parsed.scheme}://{parsed.netloc}{path}"
    return params["code"][0], redirect_uri


def exchange_code_and_save_workspace(
    auth_code: str, redirect_uri: str, preferred_client_id: str | None = None
) -> bool:
    """Exchange authorization code for tokens and create the isolated email workspace."""
    client_ids, client_secrets = discover_agy_oauth_candidates()
    if preferred_client_id:
        client_ids = [preferred_client_id] + [
            c for c in client_ids if c != preferred_client_id
        ]

    redirect_variants = [redirect_uri]
    alt_uri = (
        redirect_uri[:-1]
        if redirect_uri.endswith("/")
        else redirect_uri + "/"
    )
    if alt_uri not in redirect_variants:
        redirect_variants.append(alt_uri)

    tokens: dict | None = None
    matched_id = ""
    matched_secret = ""
    last_error = ""

    for cid in client_ids[:2]:
        stop_for_grant = False
        for csec in client_secrets:
            for r_uri in redirect_variants:
                token_form = urllib.parse.urlencode({
                    "client_id": cid,
                    "client_secret": csec,
                    "code": auth_code,
                    "grant_type": "authorization_code",
                    "redirect_uri": r_uri,
                }).encode("utf-8")

                req = urllib.request.Request(
                    TOKEN_URL,
                    data=token_form,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=20) as resp:
                        tokens = json.loads(resp.read().decode("utf-8"))
                        matched_id = cid
                        matched_secret = csec
                        break
                except urllib.error.HTTPError as e:
                    err_body = e.read().decode("utf-8", errors="ignore")
                    last_error = f"HTTP {e.code}: {err_body}"
                    if "redirect_uri_mismatch" in err_body:
                        continue
                    if "invalid_grant" in err_body:
                        stop_for_grant = True
                        break
                    break
            if tokens is not None or stop_for_grant:
                break
        if tokens is not None or stop_for_grant:
            break

    if tokens is None:
        print(f"\n[!] Token exchange failed: {last_error}")
        if "invalid_grant" in last_error:
            print(
                "    Hint: That authorization code expired or was already used once. "
                "Select Option 1 to click the account again for a fresh code."
            )
        return False

    save_verified_oauth_pair(matched_id, matched_secret)

    if "refresh_token" not in tokens:
        print(
            "\n[!] Google did not return a refresh_token. "
            "Revoke Antigravity access at myaccount.google.com/permissions and re-add."
        )
        return False

    now_ms = int(time.time() * 1000)
    claims = decode_id_token_claims(tokens.get("id_token"))
    email = claims.get("email") or fetch_email_from_userinfo(
        tokens["access_token"]
    )

    folder_name = (
        re.sub(r"[^a-zA-Z0-9_.@-]", "_", email)
        if email
        else f"account_{int(time.time())}"
    )
    workspace_home = PROFILES_ROOT / folder_name
    token_path = (
        workspace_home
        / ".gemini"
        / "antigravity-cli"
        / "antigravity-oauth-token"
    )

    record = {
        "access_token": tokens["access_token"],
        "refresh_token": tokens["refresh_token"],
        "expiry_date": now_ms + int(tokens.get("expires_in", 3600)) * 1000,
        "id_token": tokens.get("id_token", ""),
        "email": email or folder_name,
        "client_id": matched_id,
        "client_secret": matched_secret,
    }
    save_token_record(token_path, record)

    print(f"\n[✓] Saved workspace for: {folder_name}")
    print(f"    Folder path: {workspace_home}")
    return True


def add_account_via_pasted_url() -> bool:
    """Allow pasting a fresh `http://localhost:<port>/?code=...` URL from Opera."""
    pasted = input(
        "\nPaste the full `http://localhost:...` URL from Opera (or press Enter to cancel):\n> "
    ).strip()
    if not pasted:
        print("[!] Cancelled.")
        return False

    try:
        auth_code, redirect_uri = parse_redirect_url(pasted)
    except ValueError as e:
        print(f"\n[!] {e}")
        return False

    return exchange_code_and_save_workspace(auth_code, redirect_uri)


def add_single_account() -> bool:
    """
    Open Google OAuth in Opera with a local loopback callback server.
    Falls back to manual copy-paste of the `http://localhost:...` URL if needed.
    """
    client_id, _ = get_primary_oauth_pair()
    auth_result: dict[str, str] = {}
    done_event = threading.Event()

    class OAuthCallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            params = urllib.parse.parse_qs(parsed.query)
            if "code" in params:
                auth_result["code"] = params["code"][0]
                body = (
                    "<html><body style='font-family:sans-serif;text-align:center;margin-top:60px'>"
                    "<h2>Antigravity Account Connected</h2>"
                    "<p>You can close this tab and return to your terminal.</p>"
                    "</body></html>"
                )
                self.send_response(200)
            else:
                auth_result["error"] = params.get("error", ["unknown_error"])[0]
                body = (
                    "<html><body style='font-family:sans-serif;text-align:center;margin-top:60px'>"
                    f"<h2>Login Failed: {auth_result['error']}</h2>"
                    "<p>Return to your terminal and try again.</p>"
                    "</body></html>"
                )
                self.send_response(400)

            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode("utf-8"))
            done_event.set()

        def log_message(self, format: str, *args) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), OAuthCallbackHandler)
    port = server.server_address[1]
    redirect_uri = f"http://localhost:{port}"

    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    query = urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "select_account consent",
    })
    login_url = f"{AUTH_URL}?{query}"

    print("\n[+] Opening Google account selector in Opera...")
    print("    -> Click the Google account you want to register.")
    print(
        "    -> Press Ctrl+C anytime if you prefer to copy-paste the localhost URL manually."
    )
    print(f"    -> Login URL (if browser didn't open):\n       {login_url}\n")
    webbrowser.open(login_url)

    try:
        completed = done_event.wait(timeout=60)
    except KeyboardInterrupt:
        completed = False
        print("\n[i] Switched to manual URL paste mode.")
    finally:
        server.shutdown()
        server.server_close()

    if completed and "code" in auth_result:
        if exchange_code_and_save_workspace(
            auth_result["code"], redirect_uri, preferred_client_id=client_id
        ):
            return True
    elif "error" in auth_result:
        print(f"\n[!] Browser returned OAuth error: {auth_result['error']}")

    print(
        "\n[i] Didn't capture automatically? Copy the `http://localhost:...` URL from Opera's address bar."
    )
    return add_account_via_pasted_url()


def add_accounts_flow() -> None:
    """Allow adding one or multiple Opera Google accounts back-to-back."""
    while True:
        add_single_account()
        again = input("\nAdd another account? [y/N]: ").strip().lower()
        if again not in ("y", "yes"):
            break


def normalize_window_label(bucket_id: str, raw_label: str | None) -> str:
    """Normalize Antigravity window labels into clear '5-hour limit' / 'Weekly limit' text."""
    text = (raw_label or "").strip()
    bid = bucket_id.lower()
    low = text.lower()

    if "5h" in bid or "5-hour" in low or "5 hour" in low or "session" in bid:
        return "5-hour limit"
    if "week" in bid or "week" in low:
        return "Weekly limit"
    return text or bucket_id or "Quota limit"


def is_third_party_group(group_name: str, bucket_id: str) -> bool:
    g = group_name.lower()
    b = bucket_id.lower()
    return (
        b.startswith("3p")
        or "3p-" in b
        or "claude" in g
        or "gpt" in g
        or "third" in g
    )


def group_sort_key(row: dict) -> tuple[int, int, str]:
    g = row["group"].lower()
    w = row["window"].lower()

    if g == "gemini models":
        g_rank = 0
    elif "gemini" in g:
        g_rank = 1
    elif "claude" in g or "gpt" in g:
        g_rank = 2
    else:
        g_rank = 3

    if "5-hour" in w:
        w_rank = 0
    elif "weekly" in w:
        w_rank = 1
    else:
        w_rank = 2

    return (g_rank, w_rank, row["group"])


def parse_quota_summary_response(
    summary_resp: dict, is_paid: bool
) -> list[dict]:
    """
    Parse Antigravity's `v1internal:retrieveUserQuotaSummary` response into
    clean user-facing rows (Gemini Models / Claude and GPT models + 5h/Weekly windows).
    """
    raw_groups = (
        summary_resp.get("groups")
        or summary_resp.get("quotaGroups")
        or (summary_resp.get("data") or {}).get("groups")
        or []
    )

    rows: list[dict] = []
    for grp in raw_groups:
        if not isinstance(grp, dict):
            continue
        group_name = (
            grp.get("displayName")
            or grp.get("display_name")
            or grp.get("name")
            or grp.get("groupId")
            or "Unknown Pool"
        )
        buckets = grp.get("buckets") or grp.get("quotaBuckets") or []

        for b in buckets:
            if not isinstance(b, dict):
                continue
            if b.get("disabled") or b.get("isDisabled"):
                continue

            bucket_id = str(
                b.get("bucketId") or b.get("bucket_id") or b.get("id") or ""
            )

            # Free accounts only have Gemini Models available
            if not is_paid and is_third_party_group(group_name, bucket_id):
                continue

            rem_obj = (
                b.get("remaining")
                if isinstance(b.get("remaining"), dict)
                else {}
            )

            # Extract remainingFraction (proto3 omits 0.0 when exhausted, so presence of resetTime means 0%)
            frac_val = None
            for container in (rem_obj, b):
                for key in ("remainingFraction", "remaining_fraction"):
                    if key in container and container[key] is not None:
                        frac_val = float(container[key])
                        break
                if frac_val is not None:
                    break

            reset_iso = None
            for container in (rem_obj, b):
                for key in ("resetTime", "reset_time", "nextResetTime"):
                    if container.get(key):
                        reset_iso = container[key]
                        break
                if reset_iso:
                    break

            if frac_val is None:
                if reset_iso:
                    frac_val = 0.0
                else:
                    continue

            pct = round(max(0.0, min(1.0, frac_val)) * 100.0, 1)
            raw_window = (
                b.get("displayName")
                or b.get("display_name")
                or b.get("window")
            )
            window_label = normalize_window_label(bucket_id, raw_window)

            rows.append({
                "group": group_name,
                "bucketId": bucket_id,
                "window": window_label,
                "remainingFraction": frac_val,
                "percentLeft": pct,
                "resetIn": format_reset_time(reset_iso, pct),
                "resetAt": format_reset_datetime(reset_iso, pct),
                "resetTime": reset_iso,
                "description": b.get("description") or "",
            })

    rows.sort(key=group_sort_key)
    return rows


def fetch_quota_summary(
    project_id: str, access_token: str
) -> tuple[dict, str | None]:
    """
    Query `v1internal:retrieveUserQuotaSummary` against daily-cloudcode-pa first,
    trying the resolved project ID, then `aicode-consumers`, then `{}`.
    """
    payload_candidates: list[dict] = []
    if project_id:
        payload_candidates.append({"project": project_id})
    if project_id != "aicode-consumers":
        payload_candidates.append({"project": "aicode-consumers"})
    payload_candidates.append({})

    last_err: str | None = None

    for host in CLOUDCODE_HOSTS:
        url = f"{host}/v1internal:retrieveUserQuotaSummary"
        for payload in payload_candidates:
            try:
                resp = http_post_json(url, payload, access_token)
                groups = (
                    resp.get("groups")
                    or resp.get("quotaGroups")
                    or (resp.get("data") or {}).get("groups")
                )
                if groups:
                    return resp, None
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", errors="ignore")
                last_err = f"HTTP {e.code} ({host}): {body[:180]}"
                if e.code == 401:
                    return {}, last_err
                continue
            except Exception as e:
                last_err = f"{host}: {e}"
                continue

    return {}, last_err


def check_workspace_quota(
    workspace_home: Path,
    client_id: str,
    client_secret: str,
    debug: bool = False,
) -> dict:
    token_path = (
        workspace_home
        / ".gemini"
        / "antigravity-cli"
        / "antigravity-oauth-token"
    )
    if not token_path.exists():
        return {
            "workspace": workspace_home.name,
            "error": "Missing antigravity-oauth-token",
        }

    try:
        access_token, creds = get_valid_access_token(
            token_path, client_id, client_secret
        )
        claims = decode_id_token_claims(creds.get("id_token"))
        email = (
            creds.get("email")
            or claims.get("email")
            or workspace_home.name
        )

        # 1. Resolve account tier (Free vs Paid) and companion project ID
        code_assist = cloudcode_post(
            "/v1internal:loadCodeAssist",
            {
                "metadata": {
                    "ideType": "ANTIGRAVITY",
                    "ideVersion": ANTIGRAVITY_VERSION,
                    "platform": ANTIGRAVITY_PLATFORM,
                    "pluginType": "GEMINI",
                }
            },
            access_token,
        )
        project_id = code_assist.get("cloudaicompanionProject") or ""
        paid_tier_obj = code_assist.get("paidTier") or {}
        curr_tier_obj = code_assist.get("currentTier") or {}

        paid_tier_name = paid_tier_obj.get("name") or ""
        paid_tier_id = (paid_tier_obj.get("id") or "").lower()
        curr_tier_id = (curr_tier_obj.get("id") or "").lower()
        curr_tier_name = curr_tier_obj.get("name") or ""

        is_paid = bool(
            paid_tier_name
            or paid_tier_id
            or (
                curr_tier_id
                and "free" not in curr_tier_id
                and "starter" not in curr_tier_id
            )
        )

        if paid_tier_name:
            tier_label = paid_tier_name
        elif curr_tier_id == "free-tier" and claims.get("hd"):
            tier_label = "Workspace (Free)"
        elif curr_tier_name:
            tier_label = curr_tier_name
        elif curr_tier_id:
            tier_label = "Free" if "free" in curr_tier_id else curr_tier_id
        else:
            tier_label = "Free"

        prompt_credits = code_assist.get("availablePromptCredits")

        # 2. Query authoritative Antigravity grouped quota summary
        summary_resp, summary_err = fetch_quota_summary(
            project_id, access_token
        )
        if not summary_resp:
            return {
                "workspace": workspace_home.name,
                "email": email,
                "tier": tier_label,
                "isPaid": is_paid,
                "error": summary_err
                or "No quota summary returned by Antigravity backend.",
            }

        quotas = parse_quota_summary_response(summary_resp, is_paid=is_paid)

        result = {
            "workspace": workspace_home.name,
            "email": email,
            "tier": tier_label,
            "isPaid": is_paid,
            "credits": prompt_credits,
            "quotas": quotas,
        }
        if debug:
            result["rawSummary"] = summary_resp
        return result

    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="ignore")
        return {
            "workspace": workspace_home.name,
            "error": f"HTTP {e.code}: {body[:200]}",
        }
    except Exception as e:
        return {"workspace": workspace_home.name, "error": str(e)}


def account_sort_key(res: dict) -> tuple[int, float, str]:
    """Sort accounts by highest average remaining quota first, then alphabetically."""
    label = (res.get("email") or res.get("workspace") or "").lower()
    if "error" in res:
        return (2, 0.0, label)
    quotas = res.get("quotas") or []
    if not quotas:
        return (1, 0.0, label)
    avg_pct = sum(float(q.get("percentLeft", 0.0)) for q in quotas) / len(quotas)
    return (0, -avg_pct, label)


def fetch_usd_to_inr() -> tuple[float, str]:
    """Fetch live USD -> INR rate; fall back to DEFAULT_USD_TO_INR when offline."""
    for url, label in FX_RATE_ENDPOINTS:
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0"},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                rate = (data.get("rates") or {}).get("INR")
                if rate is not None and float(rate) > 0:
                    return round(float(rate), 2), f"live via {label}"
        except Exception:
            continue
    return DEFAULT_USD_TO_INR, "fallback"


def estimate_weekly_pool_spec(
    tier_label: str, group_name: str, bucket_id: str
) -> dict[str, tuple[float, float, float]]:
    """
    Return estimated 100%-weekly capacity (USD low/mid/high and cached tokens in M)
    based on account tier and model pool.
    """
    t = (tier_label or "").lower()
    if is_third_party_group(group_name, bucket_id):
        if "ultra" in t:
            return {"usd": (40.0, 60.0, 100.0), "tok_m": (24.0, 48.0, 100.0)}
        return {"usd": (10.0, 15.0, 25.0), "tok_m": (6.0, 12.0, 25.0)}

    if "ultra" in t:
        return {"usd": (350.0, 460.0, 600.0), "tok_m": (280.0, 495.0, 990.0)}
    if "trial" in t:
        return {"usd": (25.0, 35.0, 50.0), "tok_m": (53.75, 75.25, 107.5)}
    if "pro" in t:
        return {"usd": (92.0, 92.0, 120.0), "tok_m": (74.0, 99.0, 198.0)}
    return {"usd": (5.0, 10.0, 15.0), "tok_m": (10.75, 21.5, 32.25)}


def format_tokens_m(val_m: float | None) -> str:
    if val_m is None:
        return "-"
    if val_m >= 1000.0:
        return f"~{val_m / 1000.0:.2f}B"
    return f"~{val_m:.1f}M"


def format_inr(amount: float) -> str:
    return f"₹{round(amount):,}"


def format_cost_pair(usd: float | None, inr: float | None) -> str:
    if usd is None or inr is None:
        return "-"
    return f"${usd:.2f} / {format_inr(inr)}"


def enrich_account_usage(res: dict, usd_to_inr: float) -> None:
    """Attach estimated weekly token, USD, and INR usage to each quota row and account."""
    if "error" in res:
        return

    tier_label = res.get("tier") or ""
    quotas = res.get("quotas") or []

    usd_low_sum = usd_mid_sum = usd_high_sum = 0.0
    tok_low_sum = tok_mid_sum = tok_high_sum = 0.0
    rem_usd_low_sum = rem_usd_mid_sum = rem_usd_high_sum = 0.0
    rem_tok_low_sum = rem_tok_mid_sum = rem_tok_high_sum = 0.0
    full_usd_low = full_usd_mid = full_usd_high = 0.0
    full_tok_low = full_tok_mid = full_tok_high = 0.0
    weekly_count = 0
    weekly_exhausted = 0

    for q in quotas:
        frac_left = max(0.0, min(1.0, float(q.get("remainingFraction", 0.0))))
        used_frac = 1.0 - frac_left
        q["usedPercent"] = round(used_frac * 100.0, 1)

        is_weekly = "weekly" in (q.get("window") or "").lower() or "weekly" in (
            q.get("bucketId") or ""
        ).lower()
        if not is_weekly:
            q["estTokensM"] = None
            q["estUsd"] = None
            q["estInr"] = None
            q["remTokensM"] = None
            q["remUsd"] = None
            q["remInr"] = None
            continue

        weekly_count += 1
        if float(q.get("percentLeft", 0.0)) <= 0.05:
            weekly_exhausted += 1

        spec = estimate_weekly_pool_spec(
            tier_label, q.get("group") or "", q.get("bucketId") or ""
        )
        u_low, u_mid, u_high = spec["usd"]
        t_low, t_mid, t_high = spec["tok_m"]

        est_usd_low = used_frac * u_low
        est_usd_mid = used_frac * u_mid
        est_usd_high = used_frac * u_high

        est_tok_low = used_frac * t_low
        est_tok_mid = used_frac * t_mid
        est_tok_high = used_frac * t_high

        rem_usd_low = frac_left * u_low
        rem_usd_mid = frac_left * u_mid
        rem_usd_high = frac_left * u_high

        rem_tok_low = frac_left * t_low
        rem_tok_mid = frac_left * t_mid
        rem_tok_high = frac_left * t_high

        q["estTokensMLow"] = round(est_tok_low, 1)
        q["estTokensM"] = round(est_tok_mid, 1)
        q["estTokensMHigh"] = round(est_tok_high, 1)

        q["remTokensMLow"] = round(rem_tok_low, 1)
        q["remTokensM"] = round(rem_tok_mid, 1)
        q["remTokensMHigh"] = round(rem_tok_high, 1)

        q["fullTokensMLow"] = round(t_low, 1)
        q["fullTokensM"] = round(t_mid, 1)
        q["fullTokensMHigh"] = round(t_high, 1)

        q["estUsdLow"] = round(est_usd_low, 2)
        q["estUsd"] = round(est_usd_mid, 2)
        q["estUsdHigh"] = round(est_usd_high, 2)

        q["remUsdLow"] = round(rem_usd_low, 2)
        q["remUsd"] = round(rem_usd_mid, 2)
        q["remUsdHigh"] = round(rem_usd_high, 2)
        q["fullUsd"] = round(u_mid, 2)

        q["estInrLow"] = round(est_usd_low * usd_to_inr, 2)
        q["estInr"] = round(est_usd_mid * usd_to_inr, 2)
        q["estInrHigh"] = round(est_usd_high * usd_to_inr, 2)

        q["remInrLow"] = round(rem_usd_low * usd_to_inr, 2)
        q["remInr"] = round(rem_usd_mid * usd_to_inr, 2)
        q["remInrHigh"] = round(rem_usd_high * usd_to_inr, 2)
        q["fullInr"] = round(u_mid * usd_to_inr, 2)

        usd_low_sum += est_usd_low
        usd_mid_sum += est_usd_mid
        usd_high_sum += est_usd_high

        tok_low_sum += est_tok_low
        tok_mid_sum += est_tok_mid
        tok_high_sum += est_tok_high

        rem_usd_low_sum += rem_usd_low
        rem_usd_mid_sum += rem_usd_mid
        rem_usd_high_sum += rem_usd_high

        rem_tok_low_sum += rem_tok_low
        rem_tok_mid_sum += rem_tok_mid
        rem_tok_high_sum += rem_tok_high

        full_usd_low += u_low
        full_usd_mid += u_mid
        full_usd_high += u_high

        full_tok_low += t_low
        full_tok_mid += t_mid
        full_tok_high += t_high

    res["usage"] = {
        "usdToInr": usd_to_inr,
        "weeklyPools": weekly_count,
        "weeklyPoolsExhausted": weekly_exhausted,
        "estTokensMLow": round(tok_low_sum, 1),
        "estTokensM": round(tok_mid_sum, 1),
        "estTokensMHigh": round(tok_high_sum, 1),
        "remTokensMLow": round(rem_tok_low_sum, 1),
        "remTokensM": round(rem_tok_mid_sum, 1),
        "remTokensMHigh": round(rem_tok_high_sum, 1),
        "fullWeekTokensMLow": round(full_tok_low, 1),
        "fullWeekTokensM": round(full_tok_mid, 1),
        "fullWeekTokensMHigh": round(full_tok_high, 1),
        "estUsdLow": round(usd_low_sum, 2),
        "estUsd": round(usd_mid_sum, 2),
        "estUsdHigh": round(usd_high_sum, 2),
        "remUsdLow": round(rem_usd_low_sum, 2),
        "remUsd": round(rem_usd_mid_sum, 2),
        "remUsdHigh": round(rem_usd_high_sum, 2),
        "estInrLow": round(usd_low_sum * usd_to_inr, 2),
        "estInr": round(usd_mid_sum * usd_to_inr, 2),
        "estInrHigh": round(usd_high_sum * usd_to_inr, 2),
        "remInrLow": round(rem_usd_low_sum * usd_to_inr, 2),
        "remInr": round(rem_usd_mid_sum * usd_to_inr, 2),
        "remInrHigh": round(rem_usd_high_sum * usd_to_inr, 2),
        "fullWeekUsdLow": round(full_usd_low, 2),
        "fullWeekUsd": round(full_usd_mid, 2),
        "fullWeekUsdHigh": round(full_usd_high, 2),
        "fullWeekInr": round(full_usd_mid * usd_to_inr, 2),
    }


def show_availability(as_json: bool = False, debug: bool = False) -> None:
    workspaces = list_saved_workspaces()
    if not workspaces:
        print(
            "\n[!] No accounts saved yet. Select Option 1 first to register your Opera accounts."
        )
        return

    print(
        f"\nFetching Antigravity quota across {len(workspaces)} account(s) simultaneously..."
    )
    client_id, client_secret = get_primary_oauth_pair()

    with ThreadPoolExecutor(max_workers=min(9, len(workspaces) + 1)) as pool:
        fx_future = pool.submit(fetch_usd_to_inr)
        futures = [
            pool.submit(
                check_workspace_quota, ws, client_id, client_secret, debug
            )
            for ws in workspaces
        ]
        usd_to_inr, fx_source = fx_future.result()
        results = sorted([f.result() for f in futures], key=account_sort_key)

    for res in results:
        enrich_account_usage(res, usd_to_inr)

    if as_json or debug:
        print(json.dumps(results, indent=2))
        if as_json:
            return

    valid_results = [r for r in results if "error" not in r]
    tot_tok_low = sum(r["usage"]["estTokensMLow"] for r in valid_results)
    tot_tok_mid = sum(r["usage"]["estTokensM"] for r in valid_results)
    tot_tok_high = sum(r["usage"]["estTokensMHigh"] for r in valid_results)
    tot_usd_low = sum(r["usage"]["estUsdLow"] for r in valid_results)
    tot_usd_mid = sum(r["usage"]["estUsd"] for r in valid_results)
    tot_usd_high = sum(r["usage"]["estUsdHigh"] for r in valid_results)
    tot_inr_low = tot_usd_low * usd_to_inr
    tot_inr_mid = tot_usd_mid * usd_to_inr
    tot_inr_high = tot_usd_high * usd_to_inr
    full_usd_mid = sum(r["usage"]["fullWeekUsd"] for r in valid_results)
    full_inr_mid = full_usd_mid * usd_to_inr
    rem_usd_mid = max(0.0, full_usd_mid - tot_usd_mid)
    rem_inr_mid = max(0.0, full_inr_mid - tot_inr_mid)
    exhausted_accts = sum(
        1
        for r in valid_results
        if r["usage"]["weeklyPools"] > 0
        and r["usage"]["weeklyPoolsExhausted"] == r["usage"]["weeklyPools"]
    )
    active_accts = len(valid_results) - exhausted_accts

    banner_width = 142
    print("\n" + "=" * banner_width)
    print(f"ANTIGRAVITY CLI (agy) QUOTA AVAILABILITY ({len(results)} ACCOUNTS)")
    print("=" * banner_width)
    print("WEEKLY USAGE SUMMARY (CURRENT 7-DAY CYCLE — ALL ACCOUNTS COMBINED)")
    print(
        f"  Accounts        : {len(valid_results)} checked  |  {exhausted_accts} fully exhausted (0%)  |  {active_accts} with remaining quota"
    )
    print(
        f"  Tokens Used     : {format_tokens_m(tot_tok_mid)} tokens  (range: {format_tokens_m(tot_tok_low)} - {format_tokens_m(tot_tok_high)} cached coding mix)"
    )
    print(
        f"  Amount Used     : ~${tot_usd_mid:,.2f} / {format_inr(tot_inr_mid)}  "
        f"(range: ${tot_usd_low:,.2f} - ${tot_usd_high:,.2f} | {format_inr(tot_inr_low)} - {format_inr(tot_inr_high)})"
    )
    print(
        f"  100% Cap / Week : ~${full_usd_mid:,.2f} / {format_inr(full_inr_mid)}  "
        f"(remaining left: ~${rem_usd_mid:,.2f} / {format_inr(rem_inr_mid)})"
    )
    print(f"  FX Rate         : 1 USD = ₹{usd_to_inr:.2f} ({fx_source})")
    print("-" * banner_width)

    for idx, res in enumerate(results, start=1):
        if "error" in res:
            header = res.get("email") or res["workspace"]
            print(f"\n[{idx}] {header}  ->  ERROR: {res['error']}")
            continue

        plan_tag = "Paid" if res.get("isPaid") else "Free"
        credit_str = (
            f"  |  Credits: {res['credits']}"
            if res.get("credits") is not None
            else ""
        )
        u = res["usage"]
        acct_usage_str = (
            f"  |  This Week Used: {format_tokens_m(u['estTokensM'])} tok "
            f"(${u['estUsd']:.2f} / {format_inr(u['estInr'])})"
        )
        print(
            f"\n[{idx}] {res['email']}  |  Tier: {res['tier']} ({plan_tag}){credit_str}{acct_usage_str}"
        )

        quotas = res.get("quotas") or []
        if not quotas:
            print("    No active quota pools returned for this account.")
            continue

        print(
            f"    {'Model Group':<22} {'Window':<13} {'Rem.':>7} {'Total Used':>10} "
            f"{'Est. Tokens':>11} {'Usage (USD / INR)':>21} {'Reset In':>10}   {'Reset At':<25} {'Quota Bar'}"
        )
        print("    " + "-" * (banner_width - 4))
        for q in quotas:
            pct = q["percentLeft"]
            used_pct = q.get("usedPercent", round(100.0 - pct, 1))
            filled = int(round(pct / 5))
            bar = "█" * filled + "░" * (20 - filled)
            reset_at = q.get("resetAt") or format_reset_datetime(
                q.get("resetTime"), pct
            )
            tok_str = format_tokens_m(q.get("estTokensM"))
            cost_str = format_cost_pair(q.get("estUsd"), q.get("estInr"))
            print(
                f"    {q['group']:<22} {q['window']:<13} {pct:>6.1f}% {used_pct:>9.1f}% "
                f"{tok_str:>11} {cost_str:>21} {q['resetIn']:>10}   {reset_at:<25} {bar}"
            )

    print("\n" + "=" * banner_width)


def remove_account_flow() -> None:
    workspaces = list_saved_workspaces()
    if not workspaces:
        print("\n[!] No saved accounts to remove.")
        return

    print("\nSaved Accounts:")
    for idx, ws in enumerate(workspaces, start=1):
        print(f"  {idx}. {ws.name}")
    choice = input(
        "\nEnter account number to remove (or Enter to cancel): "
    ).strip()
    if not choice.isdigit():
        return
    num = int(choice)
    if 1 <= num <= len(workspaces):
        target = workspaces[num - 1]
        shutil.rmtree(target, ignore_errors=True)
        print(f"[✓] Removed workspace: {target.name}")


def interactive_menu() -> None:
    if list_saved_workspaces():
        show_availability()

    while True:
        workspaces = list_saved_workspaces()
        print("\n" + "=" * 56)
        print("  Antigravity CLI (agy) Multi-Account Quota Manager")
        print("=" * 56)
        print(f"  Saved Workspaces ({len(workspaces)}):")
        if workspaces:
            for ws in workspaces:
                print(f"    • {ws.name}")
        else:
            print("    • (none yet)")
        print("-" * 56)
        print("  1. Add Account(s) (one-time click in Opera)")
        print("  2. Show Availability (all accounts at once)")
        print("  3. Remove an Account")
        print("=" * 56)

        try:
            choice = input("Select an option [1-3]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nBye!")
            break

        if choice == "1":
            add_accounts_flow()
        elif choice == "2":
            show_availability()
        elif choice == "3":
            remove_account_flow()
        elif choice.lower() in ("paste", "url"):
            add_account_via_pasted_url()
        else:
            print("Please enter 1, 2, or 3.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Interactive Multi-Account Quota Manager for Antigravity CLI (agy)."
    )
    parser.add_argument(
        "--add",
        action="store_true",
        help="Jump directly into adding account(s) via Opera.",
    )
    parser.add_argument(
        "--paste-url",
        metavar="URL",
        help="Register an account directly from a copied `http://localhost:...` redirect URL.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Immediately check and display quota availability for all saved accounts.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output availability report as JSON (use with --check).",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Include raw `retrieveUserQuotaSummary` JSON response (use with --check).",
    )
    args = parser.parse_args()

    if args.paste_url:
        auth_code, redirect_uri = parse_redirect_url(args.paste_url)
        exchange_code_and_save_workspace(auth_code, redirect_uri)
    elif args.add:
        add_accounts_flow()
    elif args.check:
        show_availability(as_json=args.json, debug=args.debug)
    else:
        interactive_menu()


if __name__ == "__main__":
    main()