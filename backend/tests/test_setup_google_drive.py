"""Tests for scripts/setup_google_drive.py.

Validates credential sanitization, JSON client secrets file loading,
pre-flight credential validation logic, and error handling.
"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
from unittest.mock import MagicMock, patch
import urllib.error

import pytest

import sys

# Ensure repository root is on sys.path so scripts can be imported
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.setup_google_drive import (
    check_google_drive_status,
    find_downloaded_credentials_files,
    find_target_env_files,
    load_credentials_file,
    persist_credentials,
    preflight_verify_credentials,
    sanitize_credential,
    update_env_file,
    verify_folder_access,
)


def test_sanitize_credential_whitespace() -> None:
    assert sanitize_credential("   my_secret   \t\r\n") == "my_secret"
    assert sanitize_credential(None) == ""
    assert sanitize_credential("") == ""


def test_sanitize_credential_quotes() -> None:
    assert sanitize_credential('"GOCSPX-secret123"') == "GOCSPX-secret123"
    assert sanitize_credential("'GOCSPX-secret456'") == "GOCSPX-secret456"
    assert sanitize_credential('  "GOCSPX-secret789"  ') == "GOCSPX-secret789"


def test_sanitize_credential_zero_width_and_bom() -> None:
    assert sanitize_credential("\u200b\ufeffmy_id.apps.googleusercontent.com\u200b") == "my_id.apps.googleusercontent.com"


def test_load_credentials_file_installed(tmp_path: Path) -> None:
    creds_file = tmp_path / "client_secret.json"
    data = {
        "installed": {
            "client_id": "test-client-id.apps.googleusercontent.com",
            "client_secret": "GOCSPX-test-secret",
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
        }
    }
    creds_file.write_text(json.dumps(data), encoding="utf-8")

    client_id, client_secret = load_credentials_file(creds_file)
    assert client_id == "test-client-id.apps.googleusercontent.com"
    assert client_secret == "GOCSPX-test-secret"


def test_load_credentials_file_web_and_quotes(tmp_path: Path) -> None:
    creds_file = tmp_path / "client_secret_web.json"
    data = {
        "web": {
            "client_id": ' "test-web-id.apps.googleusercontent.com" ',
            "client_secret": ' "GOCSPX-web-secret" ',
        }
    }
    creds_file.write_text(json.dumps(data), encoding="utf-8")

    client_id, client_secret = load_credentials_file(creds_file)
    assert client_id == "test-web-id.apps.googleusercontent.com"
    assert client_secret == "GOCSPX-web-secret"


def test_load_credentials_file_invalid(tmp_path: Path) -> None:
    creds_file = tmp_path / "bad_creds.json"
    creds_file.write_text(json.dumps({"unknown_section": {}}), encoding="utf-8")

    with pytest.raises(ValueError, match="missing 'installed' or 'web'"):
        load_credentials_file(creds_file)


def test_preflight_verify_credentials_accepted() -> None:
    # Google returning 400 invalid_grant confirms the client_id & client_secret are recognized and valid
    mock_error = urllib.error.HTTPError(
        url="https://oauth2.googleapis.com/token",
        code=400,
        msg="Bad Request",
        hdrs={},  # type: ignore[arg-type]
        fp=io.BytesIO(b'{"error": "invalid_grant", "error_description": "Malformed auth code."}'),
    )

    with patch("urllib.request.urlopen", side_effect=mock_error):
        is_valid, msg = preflight_verify_credentials("valid_id", "valid_secret")
        assert is_valid is True
        assert "verified successfully" in msg.lower()


def test_preflight_verify_credentials_invalid_secret() -> None:
    mock_error = urllib.error.HTTPError(
        url="https://oauth2.googleapis.com/token",
        code=401,
        msg="Unauthorized",
        hdrs={},  # type: ignore[arg-type]
        fp=io.BytesIO(b'{"error": "invalid_client", "error_description": "The provided client secret is invalid."}'),
    )

    with patch("urllib.request.urlopen", side_effect=mock_error):
        is_valid, msg = preflight_verify_credentials("valid_id", "invalid_secret")
        assert is_valid is False
        assert "client secret is invalid" in msg.lower()


def test_preflight_verify_credentials_client_not_found() -> None:
    mock_error = urllib.error.HTTPError(
        url="https://oauth2.googleapis.com/token",
        code=401,
        msg="Unauthorized",
        hdrs={},  # type: ignore[arg-type]
        fp=io.BytesIO(b'{"error": "invalid_client", "error_description": "The OAuth client was not found."}'),
    )

    with patch("urllib.request.urlopen", side_effect=mock_error):
        is_valid, msg = preflight_verify_credentials("nonexistent_id", "some_secret")
        assert is_valid is False
        assert "not found" in msg.lower()


def test_update_env_file_existing_and_new_keys(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    initial_content = (
        "# Sample configuration\n"
        "APP_NAME=OldApp\n"
        "STORAGE_BACKEND=local\n"
        "GOOGLE_DRIVE_FOLDER_ID=old_folder\n"
        "GOOGLE_DRIVE_REFRESH_TOKEN=old_token\n"
    )
    env_file.write_text(initial_content, encoding="utf-8")

    updates = {
        "STORAGE_BACKEND": "gdrive",
        "GOOGLE_DRIVE_REFRESH_TOKEN": "new_fresh_token",
        "GOOGLE_DRIVE_CLIENT_ID": "new_client_id",
    }

    success = update_env_file(env_file, updates, make_backup=True)
    assert success is True

    # Check that backup was created
    backup_file = tmp_path / ".env.bak"
    assert backup_file.is_file()
    assert backup_file.read_text(encoding="utf-8") == initial_content

    # Check updated content
    updated_text = env_file.read_text(encoding="utf-8")
    assert "STORAGE_BACKEND=gdrive" in updated_text
    assert "GOOGLE_DRIVE_REFRESH_TOKEN=new_fresh_token" in updated_text
    assert "GOOGLE_DRIVE_CLIENT_ID=new_client_id" in updated_text
    assert "GOOGLE_DRIVE_FOLDER_ID=old_folder" in updated_text
    assert "APP_NAME=OldApp" in updated_text


def test_persist_credentials_updates_environ_and_files(tmp_path: Path) -> None:
    f1 = tmp_path / ".env"
    f2 = tmp_path / "backend" / ".env"
    f2.parent.mkdir(parents=True, exist_ok=True)

    f1.write_text("GOOGLE_DRIVE_REFRESH_TOKEN=tok1\n", encoding="utf-8")
    f2.write_text("GOOGLE_DRIVE_REFRESH_TOKEN=tok2\n", encoding="utf-8")

    updates = {"GOOGLE_DRIVE_REFRESH_TOKEN": "brand_new_token_123"}
    updated = persist_credentials(updates, target_env_files=[f1, f2], make_backup=False)

    assert len(updated) == 2
    assert "GOOGLE_DRIVE_REFRESH_TOKEN=brand_new_token_123" in f1.read_text(encoding="utf-8")
    assert "GOOGLE_DRIVE_REFRESH_TOKEN=brand_new_token_123" in f2.read_text(encoding="utf-8")
    assert os.environ.get("GOOGLE_DRIVE_REFRESH_TOKEN") == "brand_new_token_123"


def test_verify_folder_access_active() -> None:
    mock_drive = MagicMock()
    mock_get = mock_drive.files.return_value.get.return_value
    mock_get.execute.return_value = {"id": "f_123", "name": "Faculty_Documents", "trashed": False}

    ok, msg = verify_folder_access(mock_drive, "f_123")
    assert ok is True
    assert "Faculty_Documents" in msg
    assert "active and accessible" in msg


def test_verify_folder_access_trashed() -> None:
    mock_drive = MagicMock()
    mock_get = mock_drive.files.return_value.get.return_value
    mock_get.execute.return_value = {"id": "f_123", "name": "Faculty_Documents", "trashed": True}

    ok, msg = verify_folder_access(mock_drive, "f_123")
    assert ok is False
    assert "Trash" in msg


def test_verify_folder_access_error() -> None:
    mock_drive = MagicMock()
    mock_get = mock_drive.files.return_value.get.return_value
    mock_get.execute.side_effect = RuntimeError("Folder not found")

    ok, msg = verify_folder_access(mock_drive, "f_123")
    assert ok is False
    assert "Unable to access" in msg


def test_check_google_drive_status_invalid_grant() -> None:
    mock_error = urllib.error.HTTPError(
        url="https://oauth2.googleapis.com/token",
        code=400,
        msg="Bad Request",
        hdrs={},  # type: ignore[arg-type]
        fp=io.BytesIO(b'{"error": "invalid_grant", "error_description": "Token has been expired or revoked."}'),
    )

    with patch("urllib.request.urlopen", side_effect=mock_error):
        ok, msg = check_google_drive_status("cid", "csec", "rtok", "fid")
        assert ok is False
        assert "invalid_grant" in msg
        assert "Reauthorization is required" in msg
