#!/usr/bin/env python3
import argparse
import sys
import os
import time
import json
import subprocess
import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from scripts.trakt_auth import (
    ALERTS_STATE_PATH,
    SETTINGS_PATH,
    TOKEN_STATE_PATH,
    TRAKT_CLIENT_ID as CLIENT_ID,
    TRAKT_CLIENT_SECRET as CLIENT_SECRET,
    clear_trakt_401_alert,
    ensure_fresh_token,
    is_rate_limited_response,
    save_token_state,
    update_settings_trakt_token,
)

DAEMON_LABEL = "com.plexdebrid.daemon"
DAEMON_PLIST = os.path.expanduser(f"~/Library/LaunchAgents/{DAEMON_LABEL}.plist")
ACTIVATE_URL = "https://auth.trakt.tv/activate"


def _is_rate_limited(resp):
    """Return True for Trakt 429 or Cloudflare Error 1015 (HTTP 403/429)."""
    return is_rate_limited_response(resp)


def _wait_for_rate_limit(resp, context="request"):
    """Wait out a 429 or Cloudflare 1015 rate limit with a visible countdown."""
    raw_retry = resp.headers.get("Retry-After")
    retry_after = 60
    if raw_retry is not None:
        try:
            retry_after = max(1, int(raw_retry))
        except (TypeError, ValueError):
            retry_after = 60
    kind = "Cloudflare Error 1015" if resp.status_code == 403 else "Trakt 429"
    print(f"\n[!] {kind} rate limit hit during {context} (HTTP {resp.status_code}). Waiting {retry_after}s...")
    sys.stdout.flush()
    remaining = retry_after
    while remaining > 0:
        step = min(15, remaining)
        print(f"    {remaining}s remaining...")
        sys.stdout.flush()
        time.sleep(step)
        remaining -= step


def _copy_to_clipboard(text):
    """Copy text to the macOS clipboard via pbcopy, returning True on success."""
    try:
        subprocess.run(
            ["pbcopy"],
            input=text,
            text=True,
            check=True,
            capture_output=True,
        )
        return True
    except Exception as e:
        print(f"[!] Could not copy code to clipboard: {e}")
        return False


def _open_in_chrome(url):
    """Open url in Google Chrome via macOS open, returning True on success."""
    try:
        subprocess.run(
            ["open", "-a", "Google Chrome", url],
            check=True,
            capture_output=True,
            text=True,
        )
        return True
    except Exception as e:
        print(f"[!] Could not open Google Chrome: {e}")
        return False


def _run_headless_refresh(force=False):
    """Proactively or forcibly refresh the stored Trakt OAuth token headlessly."""
    res = ensure_fresh_token(force=force)
    if not res.ok:
        print(f"[!] Trakt token refresh failed: {res.error}")
        return 1
    expires_at = (res.state or {}).get("expires_at")
    ttl_hours = max(0.0, (float(expires_at) - time.time()) / 3600.0) if expires_at else 24.0
    if res.refreshed:
        print(f"[✓] Refreshed Trakt token for '{res.username}' (expires in ~{ttl_hours:.1f}h).")
    else:
        print(f"[✓] Trakt token for '{res.username}' is still fresh (expires in ~{ttl_hours:.1f}h).")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="plex_debrid Trakt OAuth re-authorization and token refresh")
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--refresh",
        action="store_true",
        help="Headlessly check and refresh the Trakt access token if near expiry",
    )
    group.add_argument(
        "--force-refresh",
        action="store_true",
        help="Headlessly force an immediate refresh_token rotation without browser login",
    )
    args = parser.parse_args(argv)

    if args.refresh or args.force_refresh:
        sys.exit(_run_headless_refresh(force=args.force_refresh))

    print("\n" + "=" * 60)
    print("plex_debrid Trakt Re-Authorization")
    print("=" * 60)

    # Stop background daemon so it doesn't compete or trigger rate limits during OAuth
    uid = os.getuid()
    print(f"Stopping {DAEMON_LABEL} daemon before OAuth...")
    sys.stdout.flush()
    subprocess.run(
        ["launchctl", "bootout", f"gui/{uid}/{DAEMON_LABEL}"],
        capture_output=True,
        text=True,
    )

    print("Requesting device code from Trakt...")
    sys.stdout.flush()

    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Content-Type": "application/json",
        "trakt-api-key": CLIENT_ID,
        "trakt-api-version": "2"
    }

    data = None
    for attempt in range(5):
        try:
            r = requests.post(
                "https://api.trakt.tv/oauth/device/code",
                json={"client_id": CLIENT_ID},
                headers=headers,
                timeout=15
            )
            if _is_rate_limited(r):
                _wait_for_rate_limit(r, context="device code request")
                continue
            r.raise_for_status()
            data = r.json()
            break
        except Exception as e:
            if attempt == 4:
                print(f"Error connecting to Trakt: {e}")
                sys.exit(1)
            time.sleep(3)

    device_code = data["device_code"]
    user_code = data["user_code"]
    expires_in = data.get("expires_in", 600)
    interval = data.get("interval", 6)

    copied = _copy_to_clipboard(user_code)
    opened = _open_in_chrome(ACTIVATE_URL)

    url_note = " (opened in Google Chrome)" if opened else ""
    code_note = " (copied to clipboard)" if copied else ""

    print("\n" + "*" * 60)
    print(f" ACTION REQUIRED:")
    print(f" 1. Go to: {ACTIVATE_URL}{url_note}")
    print(f" 2. Enter code: {user_code}{code_note}")
    print(f" 3. Make sure you are logged into Trakt as 'mrkm32'")
    print(f" 4. Click 'Authorize'")
    print("*" * 60 + "\n")
    print(f"Waiting for your authorization (expires in {expires_in // 60} minutes)...")
    sys.stdout.flush()

    poll_payload = {
        "code": device_code,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET
    }

    start_time = time.time()
    access_token = None
    token_data = None

    while time.time() - start_time < expires_in:
        time.sleep(interval)
        try:
            poll_r = requests.post(
                "https://api.trakt.tv/oauth/device/token",
                json=poll_payload,
                headers=headers,
                timeout=10
            )
            if poll_r.status_code == 200:
                token_data = poll_r.json()
                access_token = token_data.get("access_token")
                print("\n[✓] Authorization successful!")
                sys.stdout.flush()
                break
            elif poll_r.status_code == 400:
                # Pending approval
                sys.stdout.write(".")
                sys.stdout.flush()
                continue
            elif poll_r.status_code == 404:
                print("\n[!] Device code not found or expired.")
                sys.exit(1)
            elif poll_r.status_code == 409:
                print("\n[!] Code already used.")
                sys.exit(1)
            elif poll_r.status_code == 410:
                print("\n[!] Code expired. Please rerun the script.")
                sys.exit(1)
            elif poll_r.status_code == 418:
                print("\n[!] User denied authorization.")
                sys.exit(1)
            elif _is_rate_limited(poll_r):
                _wait_for_rate_limit(poll_r, context="token polling")
                continue
            else:
                sys.stdout.write(f"\n[?] Unexpected response: {poll_r.status_code}\n")
                sys.stdout.flush()
        except requests.RequestException as e:
            sys.stdout.write(f"\n[!] Network issue: {e}\n")
            sys.stdout.flush()

    if not access_token:
        print("\n[!] Timed out waiting for authorization.")
        sys.exit(1)

    # Verify user identity
    print("Retrieving Trakt user profile...")
    sys.stdout.flush()
    username = "mrkm32"
    try:
        user_r = requests.get(
            "https://api.trakt.tv/users/me",
            headers={
                "Content-Type": "application/json",
                "trakt-api-key": CLIENT_ID,
                "trakt-api-version": "2",
                "Authorization": f"Bearer {access_token}"
            },
            timeout=10
        )
        if user_r.status_code == 200:
            user_data = user_r.json()
            username = user_data.get("username", "mrkm32")
            print(f"[✓] Authenticated as user: {username}")
    except Exception as e:
        print(f"Warning: Could not fetch username: {e}. Defaulting to 'mrkm32'.")

    # Persist full token payload (including refresh_token) for headless auto-refresh
    try:
        saved_state = save_token_state(token_data or {"access_token": access_token}, username=username)
        ttl_hours = max(1, round(int(saved_state.get("expires_in", 86400)) / 3600))
        has_refresh = bool(saved_state.get("refresh_token"))
        if has_refresh:
            print(f"[✓] Saved refresh_token to {TOKEN_STATE_PATH} (expires in ~{ttl_hours}h; auto-refresh enabled).")
        else:
            print(f"[!] Saved {TOKEN_STATE_PATH}, but Trakt did not return a refresh_token.")
    except Exception as e:
        print(f"[!] Failed to save {TOKEN_STATE_PATH}: {e}")
        sys.exit(1)

    # Update settings.json
    print(f"Updating {SETTINGS_PATH}...")
    try:
        update_settings_trakt_token(username, access_token)
        print("[✓] settings.json updated successfully.")
    except Exception as e:
        print(f"[!] Failed to update settings.json: {e}")
        sys.exit(1)

    # Clear trakt_401 alert state so future alerts work cleanly
    try:
        if clear_trakt_401_alert():
            print("[✓] Cleared trakt_401 cooldown state in .alerts_state.json.")
    except Exception as e:
        print(f"Warning: Could not update .alerts_state.json: {e}")

    # Restart launchd daemon
    print("Restarting plex_debrid launchd daemon...")
    try:
        subprocess.run(
            ["launchctl", "bootstrap", f"gui/{uid}", DAEMON_PLIST],
            capture_output=True,
            text=True
        )
        res = subprocess.run(
            ["launchctl", "kickstart", "-k", f"gui/{uid}/{DAEMON_LABEL}"],
            capture_output=True,
            text=True
        )
        if res.returncode == 0:
            print("[✓] Daemon successfully restarted!")
        else:
            print(f"[!] launchctl returned code {res.returncode}: {res.stderr.strip()}")
    except Exception as e:
        print(f"[!] Failed to restart daemon: {e}")

    print("\nDone! plex_debrid should now be syncing without 401 errors.")

if __name__ == "__main__":
    main()
