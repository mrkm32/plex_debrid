"""Shared Trakt OAuth token state and headless refresh-token manager."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Any

import requests

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SETTINGS_PATH = os.path.join(PROJECT_DIR, "settings.json")
TOKEN_STATE_PATH = os.path.join(PROJECT_DIR, ".trakt_tokens.json")
TOKEN_LOCK_PATH = os.path.join(PROJECT_DIR, ".trakt_tokens.lock")
ALERTS_STATE_PATH = os.path.join(PROJECT_DIR, ".alerts_state.json")

TRAKT_CLIENT_ID = "pHbVNzLR5da9P4-GODsYtV6rZohyyhyLgCH73LQK6R0"
TRAKT_CLIENT_SECRET = "5Jmd-x75KhP2BXaouHosxkoITiz7gR5fPDVc2ERTrDA"
TRAKT_REDIRECT_URI = "urn:ietf:wg:oauth:2.0:oob"
TRAKT_TOKEN_URL = "https://api.trakt.tv/oauth/token"
DEFAULT_REFRESH_MARGIN_SECONDS = 7200
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

_THREAD_LOCK = threading.Lock()


@dataclass
class RefreshResult:
    ok: bool
    access_token: str = ""
    username: str = "mrkm32"
    refreshed: bool = False
    error: str = ""
    status_code: int | None = None
    invalid_grant: bool = False
    rate_limited: bool = False
    transient: bool = False
    state: dict[str, Any] | None = None


def _atomic_write_json(path: str, data: dict[str, Any], mode: int = 0o600) -> None:
    """Write JSON atomically via temp file + fsync + chmod + os.replace."""
    parent = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        raise


def load_token_state(token_state_path: str = TOKEN_STATE_PATH) -> dict[str, Any] | None:
    """Load persisted Trakt OAuth token state, or None if missing/invalid."""
    if not os.path.exists(token_state_path):
        return None
    try:
        with open(token_state_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _safe_int(val: Any, default: int) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def save_token_state(
    token_data: dict[str, Any],
    username: str = "mrkm32",
    token_state_path: str = TOKEN_STATE_PATH,
) -> dict[str, Any]:
    """Normalize and atomically persist Trakt OAuth tokens with mode 0600."""
    now = int(time.time())
    created_at = _safe_int(token_data.get("created_at"), now)
    expires_in = _safe_int(token_data.get("expires_in"), 86400)
    state: dict[str, Any] = {
        "username": str(username or "mrkm32"),
        "access_token": str(token_data.get("access_token") or ""),
        "refresh_token": str(token_data.get("refresh_token") or ""),
        "token_type": str(token_data.get("token_type") or "Bearer"),
        "scope": str(token_data.get("scope") or "public"),
        "created_at": created_at,
        "expires_in": expires_in,
        "expires_at": created_at + expires_in,
        "updated_at": now,
    }
    _atomic_write_json(token_state_path, state, mode=0o600)
    return state


def update_settings_trakt_token(
    username: str,
    access_token: str,
    settings_path: str = SETTINGS_PATH,
) -> bool:
    """Update Trakt user token fields in settings.json atomically."""
    if not os.path.exists(settings_path):
        return False
    with open(settings_path, "r", encoding="utf-8") as f:
        settings = json.load(f)
    if not isinstance(settings, dict):
        return False

    settings["Trakt users"] = [[username, access_token]]
    settings["Trakt library user"] = [username, access_token]
    settings["Trakt refresh user"] = [username, access_token]
    if "mrkm32's watchlist" in settings.get("Trakt lists", []):
        settings["Trakt lists"] = [f"{username}'s watchlist"]

    _atomic_write_json(settings_path, settings, mode=0o600)
    return True


def _sync_settings_if_needed(
    username: str,
    access_token: str,
    settings_path: str = SETTINGS_PATH,
) -> None:
    """Ensure settings.json holds access_token if it currently differs."""
    if not os.path.exists(settings_path):
        return
    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            settings = json.load(f)
        if not isinstance(settings, dict):
            return
        users = settings.get("Trakt users") or []
        current_tok = users[0][1] if users and isinstance(users[0], list) and len(users[0]) >= 2 else None
        if current_tok != access_token:
            update_settings_trakt_token(username, access_token, settings_path=settings_path)
    except Exception:
        pass


def clear_trakt_401_alert(alerts_state_path: str = ALERTS_STATE_PATH) -> bool:
    """Remove trakt_401 alert cooldown entry if present."""
    if not os.path.exists(alerts_state_path):
        return False
    with open(alerts_state_path, "r", encoding="utf-8") as f:
        alert_state = json.load(f)
    if not isinstance(alert_state, dict) or "trakt_401" not in alert_state:
        return False
    alert_state.pop("trakt_401", None)
    _atomic_write_json(alerts_state_path, alert_state, mode=0o600)
    return True


def token_needs_refresh(
    state: dict[str, Any] | None,
    margin_seconds: int = DEFAULT_REFRESH_MARGIN_SECONDS,
    now: float | None = None,
) -> bool:
    """Return True when token state is missing or within margin_seconds of expiry."""
    if not state or not state.get("access_token") or not state.get("expires_at"):
        return True
    try:
        expires_at = float(state["expires_at"])
    except (TypeError, ValueError):
        return True
    current_time = time.time() if now is None else now
    return current_time >= expires_at - margin_seconds


def is_rate_limited_response(resp: requests.Response) -> bool:
    """Return True for Trakt 429 or Cloudflare Error 1015 (HTTP 403/429)."""
    if resp.status_code == 429:
        return True
    if resp.status_code == 403:
        body = (resp.text or "").lower()
        return "1015" in body or "rate limited" in body
    return False


def ensure_fresh_token(
    force: bool = False,
    failed_access_token: str | None = None,
    margin_seconds: int = DEFAULT_REFRESH_MARGIN_SECONDS,
    token_state_path: str = TOKEN_STATE_PATH,
    lock_path: str = TOKEN_LOCK_PATH,
    settings_path: str = SETTINGS_PATH,
    alerts_state_path: str = ALERTS_STATE_PATH,
    timeout: int = 15,
    session: requests.Session | None = None,
) -> RefreshResult:
    """Return a valid Trakt access token, refreshing headlessly under a cross-process lock."""
    lock_parent = os.path.dirname(os.path.abspath(lock_path)) or "."
    os.makedirs(lock_parent, exist_ok=True)

    with _THREAD_LOCK:
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)

            state = load_token_state(token_state_path)
            if not state or not state.get("refresh_token"):
                return RefreshResult(
                    ok=False,
                    error="No refresh token stored in .trakt_tokens.json; run reauth_trakt.py once.",
                )

            username = str(state.get("username") or "mrkm32")

            # Another process may have already rotated the token while we waited for the lock.
            if (
                failed_access_token
                and state.get("access_token")
                and state["access_token"] != failed_access_token
                and not token_needs_refresh(state, margin_seconds=60)
            ):
                _sync_settings_if_needed(username, state["access_token"], settings_path=settings_path)
                return RefreshResult(
                    ok=True,
                    access_token=state["access_token"],
                    username=username,
                    refreshed=False,
                    state=state,
                )

            if not force and not token_needs_refresh(state, margin_seconds=margin_seconds):
                return RefreshResult(
                    ok=True,
                    access_token=state["access_token"],
                    username=username,
                    refreshed=False,
                    state=state,
                )

            payload = {
                "refresh_token": state["refresh_token"],
                "client_id": TRAKT_CLIENT_ID,
                "client_secret": TRAKT_CLIENT_SECRET,
                "redirect_uri": TRAKT_REDIRECT_URI,
                "grant_type": "refresh_token",
            }
            headers = {
                "User-Agent": USER_AGENT,
                "Content-Type": "application/json",
                "trakt-api-key": TRAKT_CLIENT_ID,
                "trakt-api-version": "2",
            }

            try:
                requester = session if session is not None else requests
                resp = requester.post(
                    TRAKT_TOKEN_URL,
                    json=payload,
                    headers=headers,
                    timeout=timeout,
                )
            except requests.RequestException as exc:
                return RefreshResult(
                    ok=False,
                    username=username,
                    transient=True,
                    error=f"Network error refreshing Trakt token: {exc}",
                )

            if resp.status_code == 200:
                try:
                    data = resp.json()
                except ValueError as exc:
                    return RefreshResult(
                        ok=False,
                        username=username,
                        status_code=200,
                        transient=True,
                        error=f"Invalid JSON in Trakt token response: {exc}",
                    )
                access_token = str(data.get("access_token") or "").strip()
                if not access_token:
                    return RefreshResult(
                        ok=False,
                        username=username,
                        status_code=200,
                        transient=True,
                        error="Trakt token response missing access_token",
                    )

                new_refresh = str(data.get("refresh_token") or state["refresh_token"]).strip()
                merged = dict(data)
                merged["access_token"] = access_token
                merged["refresh_token"] = new_refresh

                # Persist rotated refresh token FIRST before any secondary file updates.
                new_state = save_token_state(
                    merged,
                    username=username,
                    token_state_path=token_state_path,
                )
                try:
                    update_settings_trakt_token(username, access_token, settings_path=settings_path)
                except Exception:
                    pass
                try:
                    clear_trakt_401_alert(alerts_state_path=alerts_state_path)
                except Exception:
                    pass

                return RefreshResult(
                    ok=True,
                    access_token=access_token,
                    username=username,
                    refreshed=True,
                    status_code=200,
                    state=new_state,
                )

            if is_rate_limited_response(resp):
                return RefreshResult(
                    ok=False,
                    username=username,
                    rate_limited=True,
                    status_code=resp.status_code,
                    error=f"Rate limited (HTTP {resp.status_code})",
                )

            if resp.status_code in (400, 401):
                snippet = (resp.text or "").strip()[:300]
                return RefreshResult(
                    ok=False,
                    username=username,
                    invalid_grant=True,
                    status_code=resp.status_code,
                    error=f"HTTP {resp.status_code}: {snippet}",
                )

            snippet = (resp.text or "").strip()[:300]
            return RefreshResult(
                ok=False,
                username=username,
                transient=True,
                status_code=resp.status_code,
                error=f"HTTP {resp.status_code}: {snippet}",
            )
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)
