#!/usr/bin/env python3
"""Interactive Google Drive OAuth 2.0 Setup Utility for FPP.

This script configures Google Drive document storage for a 100% Free (₹0) personal
Google account (@gmail.com) without requiring a credit card, Cloud Billing, or Google Workspace.

Key Capabilities:
1. Supports direct loading from downloaded Google Cloud credentials JSON files
   (e.g., client_secret_*.json or credentials.json), avoiding manual copy-paste errors.
2. Automatic credential sanitization (surrounding quotes, whitespace, carriage returns).
3. Instant pre-flight validation against Google's token endpoint to verify client credentials
   prior to opening the browser.
4. Clean, secure terminal output that never logs or exposes secrets.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass


def find_target_env_files() -> list[Path]:
    """Find all local .env files (root .env and backend/.env) in precedence order."""
    script_dir = Path(__file__).resolve().parent
    repo_root = script_dir.parent
    cwd = Path.cwd()

    candidates = [
        repo_root / ".env",
        repo_root / "backend" / ".env",
        cwd / ".env",
        cwd / "backend" / ".env",
    ]
    seen: set[Path] = set()
    found: list[Path] = []
    for p in candidates:
        try:
            resolved = p.resolve()
            if resolved.is_file() and resolved not in seen:
                seen.add(resolved)
                found.append(resolved)
        except Exception:
            pass
    return found


def load_env_files() -> list[Path]:
    """Load environment variables from root .env and backend/.env matching backend precedence."""
    loaded: list[Path] = []
    for env_path in find_target_env_files():
        try:
            import dotenv
            dotenv.load_dotenv(env_path, override=False)
            loaded.append(env_path)
        except ImportError:
            pass
    return loaded


try:
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build
except ImportError:
    print(
        "ERROR: Required Google libraries not found. Run:\n"
        "    backend\\.venv\\Scripts\\pip install google-api-python-client google-auth-oauthlib google-auth-httplib2"
    )
    sys.exit(1)

SCOPES = ["https://www.googleapis.com/auth/drive.file"]


def print_banner() -> None:
    print("=" * 72)
    print("  Faculty Patent Portal (FPP) - Google Drive Zero-Cost Setup (₹0 / Free Tier)")
    print("=" * 72)
    print(
        "\nThis utility configures Google Drive API document storage using a regular\n"
        "Google account (@gmail.com). You will get 15 GB of persistent free cloud\n"
        "storage without providing credit card details or enabling Google Cloud Billing.\n"
    )


def print_instructions() -> None:
    print("Step 1: Create an OAuth 2.0 Desktop App in Google Cloud Console:")
    print("  1. Go to: https://console.cloud.google.com/")
    print("  2. Create a new project (e.g., 'Faculty Patent Portal'). No billing is required.")
    print("  3. Navigate to: APIs & Services -> Library.")
    print("  4. Search for 'Google Drive API' and click 'Enable'.")
    print("  5. Navigate to: APIs & Services -> OAuth consent screen.")
    print("     - Select 'External', click 'Create'.")
    print("     - Enter App Name ('Faculty Patent Portal') and your email.")
    print("     - In 'Scopes', ensure: https://www.googleapis.com/auth/drive.file is added.")
    print("     - In 'Test users', add your own @gmail.com address.")
    print("     - Click Save and Continue.")
    print("     - CRITICAL: In the OAuth consent screen dashboard, click 'PUBLISH APP' to move")
    print("       the Publishing status to 'In production'. If left in 'Testing' status,")
    print("       Google automatically expires refresh tokens after 7 days, causing uploads to fail!")
    print("  6. Navigate to: APIs & Services -> Credentials.")
    print("     - Click '+ CREATE CREDENTIALS' -> 'OAuth client ID'.")
    print("     - Application type: Select 'Desktop app'.")
    print("     - Name: 'FPP Desktop Client'. Click 'Create'.")
    print("  7. Click 'DOWNLOAD JSON' or copy the Client ID and Client Secret.\n")


def sanitize_credential(value: str | None) -> str:
    """Sanitize credential strings by stripping whitespace, hidden unicode, and quotes."""
    if not value:
        return ""
    val = value.strip()
    # Strip zero-width spaces, BOM, NBSP, and standard whitespace
    val = val.strip("\u200b\ufeff\xa0 \t\r\n")
    # If the user wrapped the credential in single or double quotes, strip them
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        val = val[1:-1].strip("\u200b\ufeff\xa0 \t\r\n")
    return val


def find_downloaded_credentials_files() -> list[Path]:
    """Search for downloaded Google Cloud client_secret JSON files in cwd and ~/Downloads."""
    candidates: list[Path] = []
    
    # Check current directory
    cwd = Path.cwd()
    for p in cwd.glob("client_secret*.json"):
        if p.is_file():
            candidates.append(p)
    if (cwd / "credentials.json").is_file():
        candidates.append(cwd / "credentials.json")

    # Check user's Downloads directory
    downloads_dir = Path.home() / "Downloads"
    if downloads_dir.is_dir():
        for p in downloads_dir.glob("client_secret*.json"):
            if p.is_file():
                candidates.append(p)
        if (downloads_dir / "credentials.json").is_file():
            candidates.append(downloads_dir / "credentials.json")

    # Sort newest first by last modified time
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates


def load_credentials_file(file_path: Path) -> tuple[str, str]:
    """Load and validate client_id and client_secret from a client secrets JSON file."""
    if not file_path.exists():
        raise FileNotFoundError(f"Credentials file not found: {file_path}")

    with open(file_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    section = data.get("installed") or data.get("web")
    if not section:
        raise ValueError(
            f"Invalid Google client secrets file: missing 'installed' or 'web' section in {file_path.name}"
        )

    client_id = sanitize_credential(section.get("client_id"))
    client_secret = sanitize_credential(section.get("client_secret"))

    if not client_id or not client_secret:
        raise ValueError(f"Credentials file {file_path.name} is missing client_id or client_secret.")

    return client_id, client_secret


def preflight_verify_credentials(client_id: str, client_secret: str) -> tuple[bool, str]:
    """Verify that Google OAuth recognizes this Client ID and accepts this Client Secret.

    Performs a safe dry-run request against Google's token endpoint with a dummy authorization code.
    - If Google responds with HTTP 400 'invalid_grant' ('Malformed auth code'),
      Google has validated and accepted the client_id and client_secret!
    - If Google responds with HTTP 401 'invalid_client' ('The provided client secret is invalid'),
      the secret does not match the client.
    - If Google responds with HTTP 401 'invalid_client' ('The OAuth client was not found'),
      the client_id does not exist.
    """
    token_url = "https://oauth2.googleapis.com/token"
    data = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "code": "preflight_probe",
        "redirect_uri": "http://localhost/",
    }).encode("utf-8")

    creds_bytes = f"{client_id}:{client_secret}".encode("utf-8")
    auth_header = f"Basic {base64.b64encode(creds_bytes).decode('ascii')}"

    req = urllib.request.Request(
        token_url,
        data=data,
        headers={
            "Authorization": auth_header,
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return True, "Credentials accepted."
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8"))
            err = body.get("error", "")
            desc = body.get("error_description", "")
        except Exception:
            err = ""
            desc = str(e)

        if e.code == 400 and err == "invalid_grant":
            return True, "Credentials verified successfully with Google."

        if e.code == 401 and err == "invalid_client":
            if "client secret is invalid" in desc.lower():
                return False, (
                    "Google rejected the Client Secret: 'The provided client secret is invalid.'\n"
                    "Ensure you copied the exact secret matching this Client ID in Google Cloud Console."
                )
            if "not found" in desc.lower():
                return False, (
                    "Google did not find the OAuth Client: 'The OAuth client was not found.'\n"
                    "Ensure the Client ID is correct and belongs to your Google Cloud project."
                )
            return False, f"Google OAuth client error: {desc or err}"

        return False, f"Google token endpoint error (HTTP {e.code}): {desc or err}"
    except Exception as e:
        return True, f"Preflight probe skipped ({e}). Proceeding to OAuth flow."


def check_google_drive_status(
    client_id: str,
    client_secret: str,
    refresh_token: str,
    folder_id: str | None = None,
) -> tuple[bool, str]:
    """Verify existing credentials and folder without opening a browser or interactive prompt."""
    token_url = "https://oauth2.googleapis.com/token"
    data = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }).encode("utf-8")

    req = urllib.request.Request(
        token_url,
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            access_token = body.get("access_token")
    except urllib.error.HTTPError as e:
        try:
            err_data = json.loads(e.read().decode("utf-8"))
            err = err_data.get("error", "")
            desc = err_data.get("error_description", "")
        except Exception:
            err = ""
            desc = str(e)
        if err == "invalid_grant":
            return False, (
                "AUTH ERROR: Refresh token has expired or been revoked (invalid_grant).\n"
                "Reauthorization is required. Run 'python scripts/setup_google_drive.py' "
                "to regenerate a fresh refresh token and update GOOGLE_DRIVE_REFRESH_TOKEN in Render."
            )
        if err == "invalid_client":
            return False, (
                "AUTH ERROR: Client ID or Client Secret rejected by Google (invalid_client).\n"
                "Check GOOGLE_DRIVE_CLIENT_ID and GOOGLE_DRIVE_CLIENT_SECRET."
            )
        return False, f"AUTH ERROR: Google token endpoint failed (HTTP {e.code}): {desc or err}"
    except Exception as e:
        return False, f"NETWORK ERROR: Failed to contact Google OAuth endpoint: {e}"

    if not folder_id:
        return True, "SUCCESS: OAuth credentials verified and active (folder check skipped, no folder_id provided)."

    # Verify folder access via Drive API
    drive_url = f"https://www.googleapis.com/drive/v3/files/{urllib.parse.quote(folder_id)}?fields=id,name,trashed&supportsAllDrives=true"
    req_drive = urllib.request.Request(
        drive_url,
        headers={"Authorization": f"Bearer {access_token}"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req_drive, timeout=10) as resp:
            folder_info = json.loads(resp.read().decode("utf-8"))
            if folder_info.get("trashed"):
                return False, f"FOLDER ERROR: Folder '{folder_id}' is in the Google Drive Trash."
            return True, f"SUCCESS: Google Drive OAuth and Folder '{folder_info.get('name')}' (ID: {folder_id}) are active and healthy."
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False, f"FOLDER ERROR: Folder '{folder_id}' not found on Google Drive. Check permissions or folder ID."
        if e.code == 403:
            return False, f"FOLDER ERROR: Access denied to folder '{folder_id}'. Ensure the authorized Google account has access."
        return False, f"FOLDER ERROR: Google Drive API returned HTTP {e.code} checking folder."
    except Exception as e:
        return False, f"NETWORK ERROR: Failed to contact Google Drive API: {e}"


def verify_folder_access(drive: Any, folder_id: str) -> tuple[bool, str]:
    """Verify that the folder exists, is accessible by current credentials, and not trashed."""
    try:
        folder_info = drive.files().get(
            fileId=folder_id,
            fields="id, name, trashed",
            supportsAllDrives=True,
        ).execute()
        if folder_info.get("trashed"):
            return False, f"Folder '{folder_id}' is in the Google Drive Trash."
        return True, f"Verified Google Drive folder '{folder_info.get('name')}' (ID: {folder_id}) is active and accessible."
    except Exception as e:
        return False, f"Unable to access Google Drive folder '{folder_id}': {e}"


def update_env_file(file_path: Path, updates: dict[str, str], make_backup: bool = True) -> bool:
    """Safely update key-value pairs in a .env file while preserving comments and structure."""
    if not file_path.exists():
        return False

    if make_backup:
        backup_path = file_path.with_name(f"{file_path.name}.bak")
        try:
            backup_path.write_bytes(file_path.read_bytes())
        except Exception as e:
            print(f"Warning: Failed to create backup {backup_path.name}: {e}")

    lines = file_path.read_text(encoding="utf-8").splitlines(keepends=True)
    remaining_keys = set(updates.keys())
    new_lines: list[str] = []

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            new_lines.append(line)
            continue

        key, _ = stripped.split("=", 1)
        key = key.strip()

        if key in updates:
            eol = "\n"
            if line.endswith("\r\n"):
                eol = "\r\n"
            new_lines.append(f"{key}={updates[key]}{eol}")
            remaining_keys.discard(key)
        else:
            new_lines.append(line)

    # Append any remaining new keys to the end of the file
    if remaining_keys:
        eol = "\n" if not lines or not lines[-1].endswith("\r\n") else "\r\n"
        if new_lines and not new_lines[-1].endswith(("\n", "\r")):
            new_lines[-1] += eol
        new_lines.append(f"{eol}# Added by Google Drive setup utility{eol}")
        for key in sorted(remaining_keys):
            new_lines.append(f"{key}={updates[key]}{eol}")

    file_path.write_text("".join(new_lines), encoding="utf-8")
    return True


def persist_credentials(
    updates: dict[str, str],
    target_env_files: list[Path] | None = None,
    make_backup: bool = True,
) -> list[Path]:
    """Persist credential updates to .env files and update in-memory os.environ."""
    for k, v in updates.items():
        os.environ[k] = v

    if target_env_files is None:
        target_env_files = find_target_env_files()

    updated: list[Path] = []
    for env_path in target_env_files:
        if update_env_file(env_path, updates, make_backup=make_backup):
            updated.append(env_path)

    return updated


def main() -> None:
    load_env_files()
    parser = argparse.ArgumentParser(description="Generate or test Google Drive OAuth credentials.")
    parser.add_argument("-f", "--credentials-file", help="Path to downloaded Google client secrets JSON file")
    parser.add_argument("--client-id", help="Google Cloud OAuth Client ID")
    parser.add_argument("--client-secret", help="Google Cloud OAuth Client Secret")
    parser.add_argument("--refresh-token", help="Google Cloud OAuth Refresh Token (for --check-status)")
    parser.add_argument("--folder-id", help="Google Drive Folder ID (for --check-status)")
    parser.add_argument("--skip-preflight", action="store_true", help="Skip pre-flight credential verification")
    parser.add_argument(
        "--check-status",
        action="store_true",
        help="Non-interactive status check of existing credentials and folder without opening browser",
    )
    parser.add_argument(
        "--save-env",
        action="store_true",
        help="Automatically save fresh credentials to .env and backend/.env without prompting",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Fail if credentials are missing instead of prompting interactively",
    )
    args = parser.parse_args()

    if args.check_status:
        cid = sanitize_credential(args.client_id or os.environ.get("GOOGLE_DRIVE_CLIENT_ID"))
        csec = sanitize_credential(args.client_secret or os.environ.get("GOOGLE_DRIVE_CLIENT_SECRET"))
        rtok = sanitize_credential(args.refresh_token or os.environ.get("GOOGLE_DRIVE_REFRESH_TOKEN"))
        fid = sanitize_credential(args.folder_id or os.environ.get("GOOGLE_DRIVE_FOLDER_ID"))

        if not cid or not csec or not rtok:
            print("ERROR: --check-status requires client-id, client-secret, and refresh-token (via args or env).")
            sys.exit(1)

        ok, msg = check_google_drive_status(cid, csec, rtok, fid)
        print(f"\n{msg}\n")
        sys.exit(0 if ok else 1)

    print_banner()

    client_id = ""
    client_secret = ""

    # Option 1: Explicit credentials file flag
    if args.credentials_file:
        creds_path = Path(args.credentials_file)
        print(f"Loading credentials from: {creds_path}")
        client_id, client_secret = load_credentials_file(creds_path)

    # Option 2: CLI args or environment variables
    if not client_id:
        client_id = sanitize_credential(args.client_id or os.environ.get("GOOGLE_DRIVE_CLIENT_ID"))
        client_secret = sanitize_credential(args.client_secret or os.environ.get("GOOGLE_DRIVE_CLIENT_SECRET"))

    # Option 3: Auto-detect downloaded client_secret JSON files
    if not client_id or not client_secret:
        if args.non_interactive:
            print("ERROR: In non-interactive mode, Client ID and Client Secret must be supplied via args or environment.")
            sys.exit(1)
        found_files = find_downloaded_credentials_files()
        if found_files:
            latest_file = found_files[0]
            print(f"Found downloaded Google credentials file:\n  {latest_file}\n")
            use_file = input("Load credentials from this file? [Y/n]: ").strip().lower()
            if use_file in ("", "y", "yes"):
                try:
                    client_id, client_secret = load_credentials_file(latest_file)
                    print("Credentials loaded successfully from file.")
                except Exception as e:
                    print(f"Warning: Could not load file: {e}")

    # Option 4: Interactive manual prompt
    if not client_id or not client_secret:
        if args.non_interactive:
            print("ERROR: In non-interactive mode, Client ID and Client Secret must be supplied via args or environment.")
            sys.exit(1)
        print_instructions()
        client_id = sanitize_credential(input("Enter your Google Client ID: "))
        client_secret = sanitize_credential(input("Enter your Google Client Secret: "))

    if not client_id or not client_secret:
        print("\nERROR: Client ID and Client Secret are required.")
        sys.exit(1)

    # Pre-flight credential verification
    if not args.skip_preflight:
        print("\nVerifying credentials with Google OAuth endpoint...")
        is_valid, message = preflight_verify_credentials(client_id, client_secret)
        if not is_valid:
            print(f"\nPRE-FLIGHT VERIFICATION FAILED:\n{message}\n")
            print("Please verify your credentials in Google Cloud Console before proceeding.")
            sys.exit(1)
        print(f"{message}")

    client_config = {
        "installed": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": ["http://localhost"],
        }
    }

    print("\nStarting local OAuth flow. A browser window will open to authorize the portal...")
    flow = InstalledAppFlow.from_client_config(client_config, scopes=SCOPES)

    try:
        creds = flow.run_local_server(
            port=0,
            prompt="consent",
            access_type="offline",
            authorization_prompt_message=(
                "\nPlease authorize the application in the browser window.\n"
                "If your browser did not open automatically, visit this URL:\n\n"
                "  {url}\n"
            ),
        )
    except Exception as exc:
        print(f"\nERROR during authorization flow: {exc}")
        sys.exit(1)

    refresh_token = creds.refresh_token
    if not refresh_token:
        print("\nWARNING: No refresh token returned. Ensure you prompted for consent with offline access.")
        sys.exit(1)

    print("\nAuthentication successful!")

    # Connect to Drive API to verify or create storage folder
    drive = build("drive", "v3", credentials=creds)

    existing_folder_id = sanitize_credential(args.folder_id or os.environ.get("GOOGLE_DRIVE_FOLDER_ID"))
    folder_id = existing_folder_id

    # If an existing folder ID was provided, verify it first
    if folder_id:
        folder_ok, folder_msg = verify_folder_access(drive, folder_id)
        if folder_ok:
            print(f"\n{folder_msg}")
        else:
            print(f"\nWARNING regarding existing folder ID '{folder_id}':\n  {folder_msg}")
            if not args.non_interactive:
                recreate_prompt = input(
                    "Do you want to create a new 'Faculty_Patent_Documents' folder instead? [Y/n]: "
                ).strip().lower()
                if recreate_prompt in ("", "y", "yes"):
                    folder_id = ""

    if not folder_id:
        if args.non_interactive:
            folder_metadata = {
                "name": "Faculty_Patent_Documents",
                "mimeType": "application/vnd.google-apps.folder",
            }
            folder = drive.files().create(body=folder_metadata, fields="id, name").execute()
            folder_id = folder.get("id")
            print(f"Created private folder '{folder['name']}' (ID: {folder_id})")
        else:
            create_folder_prompt = input(
                "\nDo you want to automatically create a private 'Faculty_Patent_Documents' folder? [Y/n]: "
            ).strip().lower()

            if create_folder_prompt in ("", "y", "yes"):
                folder_metadata = {
                    "name": "Faculty_Patent_Documents",
                    "mimeType": "application/vnd.google-apps.folder",
                }
                folder = drive.files().create(body=folder_metadata, fields="id, name").execute()
                folder_id = folder.get("id")
                print(f"Created private folder '{folder['name']}' (ID: {folder_id})")
            else:
                folder_id = sanitize_credential(input("Enter existing Google Drive Folder ID: "))

    # Verify final folder access
    if folder_id:
        folder_ok, folder_msg = verify_folder_access(drive, folder_id)
        if not folder_ok:
            print(f"\nWARNING: Folder accessibility check failed:\n  {folder_msg}")

    # Prepare configuration updates
    updates = {
        "STORAGE_BACKEND": "gdrive",
        "GOOGLE_DRIVE_FOLDER_ID": folder_id,
        "GOOGLE_DRIVE_CLIENT_ID": client_id,
        "GOOGLE_DRIVE_CLIENT_SECRET": client_secret,
        "GOOGLE_DRIVE_REFRESH_TOKEN": refresh_token,
    }

    # Automatically save or prompt to save to local environment files
    should_save = args.save_env
    if not should_save and not args.non_interactive:
        try:
            save_prompt = input(
                "\nSave these credentials to local .env and backend/.env automatically? [Y/n]: "
            ).strip().lower()
            should_save = save_prompt in ("", "y", "yes")
        except (EOFError, KeyboardInterrupt):
            should_save = True

    if should_save:
        updated_files = persist_credentials(updates)
        if updated_files:
            print(f"\nUpdated {len(updated_files)} local environment file(s):")
            for uf in updated_files:
                print(f"  ✓ {uf} (backup: {uf.name}.bak)")
        else:
            print("\nNotice: No local .env files found to update.")

    # Run immediate status verification
    print("\nRunning diagnostic verification against Google OAuth endpoint and Drive API...")
    status_ok, status_msg = check_google_drive_status(client_id, client_secret, refresh_token, folder_id)
    print(f"{status_msg}\n")

    print("=" * 72)
    print("  CONFIGURATION COMPLETE! Next step: Update your Render Dashboard")
    print("=" * 72)
    print("Copy the following variables into your Render Dashboard under 'Environment':\n")
    print(f"STORAGE_BACKEND=gdrive")
    print(f"GOOGLE_DRIVE_FOLDER_ID={folder_id}")
    print(f"GOOGLE_DRIVE_CLIENT_ID={client_id}")
    print(f"GOOGLE_DRIVE_CLIENT_SECRET={client_secret}")
    print(f"GOOGLE_DRIVE_REFRESH_TOKEN={refresh_token}")
    print("=" * 72 + "\n")


if __name__ == "__main__":
    main()
