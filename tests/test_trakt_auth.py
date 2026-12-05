"""Unit tests for headless Trakt OAuth refresh_token rotation and integration."""

from __future__ import annotations

import json
import os
import stat
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from scripts import trakt_auth
from webapp.trakt_client import TraktClient


def _make_response(status_code: int, json_data: dict | None = None, text: str = "") -> MagicMock:
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status_code
    resp.headers = {}
    if json_data is not None:
        resp.json.return_value = json_data
        raw_text = json.dumps(json_data)
        resp.text = raw_text
        resp.content = raw_text.encode("utf-8")
    else:
        resp.json.side_effect = ValueError("no json")
        resp.text = text
        resp.content = text.encode("utf-8")
    return resp


def test_save_and_load_token_state_0600(tmp_path: Path) -> None:
    token_path = tmp_path / ".trakt_tokens.json"
    saved = trakt_auth.save_token_state(
        {
            "access_token": "acc_1",
            "refresh_token": "ref_1",
            "expires_in": 86400,
            "created_at": 1700000000,
            "token_type": "Bearer",
            "scope": "public",
        },
        username="mrkm32",
        token_state_path=str(token_path),
    )

    assert token_path.exists()
    mode = stat.S_IMODE(os.stat(token_path).st_mode)
    assert mode == 0o600
    assert saved["expires_at"] == 1700086400

    loaded = trakt_auth.load_token_state(str(token_path))
    assert loaded is not None
    assert loaded["access_token"] == "acc_1"
    assert loaded["refresh_token"] == "ref_1"
    assert loaded["username"] == "mrkm32"


def test_ensure_fresh_token_skips_when_fresh(tmp_path: Path) -> None:
    token_path = tmp_path / ".trakt_tokens.json"
    lock_path = tmp_path / ".trakt_tokens.lock"
    settings_path = tmp_path / "settings.json"
    alerts_path = tmp_path / ".alerts_state.json"

    now = int(time.time())
    trakt_auth.save_token_state(
        {
            "access_token": "fresh_acc",
            "refresh_token": "fresh_ref",
            "created_at": now,
            "expires_in": 86400,
        },
        username="mrkm32",
        token_state_path=str(token_path),
    )

    mock_session = MagicMock()
    res = trakt_auth.ensure_fresh_token(
        force=False,
        token_state_path=str(token_path),
        lock_path=str(lock_path),
        settings_path=str(settings_path),
        alerts_state_path=str(alerts_path),
        session=mock_session,
    )

    assert res.ok is True
    assert res.refreshed is False
    assert res.access_token == "fresh_acc"
    mock_session.post.assert_not_called()


def test_ensure_fresh_token_rotates_and_updates_files(tmp_path: Path) -> None:
    token_path = tmp_path / ".trakt_tokens.json"
    lock_path = tmp_path / ".trakt_tokens.lock"
    settings_path = tmp_path / "settings.json"
    alerts_path = tmp_path / ".alerts_state.json"

    settings_path.write_text(
        json.dumps(
            {
                "Trakt users": [["mrkm32", "old_acc"]],
                "Trakt library user": ["mrkm32", "old_acc"],
                "Trakt refresh user": ["mrkm32", "old_acc"],
                "Trakt lists": ["mrkm32's watchlist"],
            }
        ),
        encoding="utf-8",
    )
    alerts_path.write_text(json.dumps({"trakt_401": {"ts": 123}, "other": {"ts": 456}}), encoding="utf-8")

    now = int(time.time())
    trakt_auth.save_token_state(
        {
            "access_token": "old_acc",
            "refresh_token": "old_ref",
            "created_at": now - 82000,  # within 2h margin of 86400s
            "expires_in": 86400,
        },
        username="mrkm32",
        token_state_path=str(token_path),
    )

    mock_session = MagicMock()
    mock_session.post.return_value = _make_response(
        200,
        {
            "access_token": "new_acc",
            "refresh_token": "new_ref",
            "token_type": "Bearer",
            "expires_in": 86400,
            "scope": "public",
            "created_at": now,
        },
    )

    res = trakt_auth.ensure_fresh_token(
        force=False,
        token_state_path=str(token_path),
        lock_path=str(lock_path),
        settings_path=str(settings_path),
        alerts_state_path=str(alerts_path),
        session=mock_session,
    )

    assert res.ok is True
    assert res.refreshed is True
    assert res.access_token == "new_acc"

    mock_session.post.assert_called_once()
    call_kwargs = mock_session.post.call_args
    assert call_kwargs.args[0] == trakt_auth.TRAKT_TOKEN_URL
    sent_json = call_kwargs.kwargs["json"]
    assert sent_json["grant_type"] == "refresh_token"
    assert sent_json["redirect_uri"] == "urn:ietf:wg:oauth:2.0:oob"
    assert sent_json["refresh_token"] == "old_ref"
    assert sent_json["client_id"] == trakt_auth.TRAKT_CLIENT_ID
    assert sent_json["client_secret"] == trakt_auth.TRAKT_CLIENT_SECRET

    new_state = trakt_auth.load_token_state(str(token_path))
    assert new_state["access_token"] == "new_acc"
    assert new_state["refresh_token"] == "new_ref"

    updated_settings = json.loads(settings_path.read_text(encoding="utf-8"))
    assert updated_settings["Trakt users"] == [["mrkm32", "new_acc"]]
    assert updated_settings["Trakt library user"] == ["mrkm32", "new_acc"]
    assert updated_settings["Trakt refresh user"] == ["mrkm32", "new_acc"]
    assert updated_settings["Trakt lists"] == ["mrkm32's watchlist"]

    updated_alerts = json.loads(alerts_path.read_text(encoding="utf-8"))
    assert "trakt_401" not in updated_alerts
    assert "other" in updated_alerts


def test_ensure_fresh_token_double_check_skips_when_already_rotated(tmp_path: Path) -> None:
    token_path = tmp_path / ".trakt_tokens.json"
    lock_path = tmp_path / ".trakt_tokens.lock"
    settings_path = tmp_path / "settings.json"
    alerts_path = tmp_path / ".alerts_state.json"

    settings_path.write_text(
        json.dumps({"Trakt users": [["mrkm32", "old_acc"]]}),
        encoding="utf-8",
    )

    now = int(time.time())
    trakt_auth.save_token_state(
        {
            "access_token": "new_acc",
            "refresh_token": "new_ref",
            "created_at": now,
            "expires_in": 86400,
        },
        username="mrkm32",
        token_state_path=str(token_path),
    )

    mock_session = MagicMock()
    res = trakt_auth.ensure_fresh_token(
        force=True,
        failed_access_token="old_acc",
        token_state_path=str(token_path),
        lock_path=str(lock_path),
        settings_path=str(settings_path),
        alerts_state_path=str(alerts_path),
        session=mock_session,
    )

    assert res.ok is True
    assert res.refreshed is False
    assert res.access_token == "new_acc"
    mock_session.post.assert_not_called()
    # Also ensures settings.json is synced with the rotated token on disk
    updated_settings = json.loads(settings_path.read_text(encoding="utf-8"))
    assert updated_settings["Trakt users"] == [["mrkm32", "new_acc"]]


@pytest.mark.parametrize(
    "status_code,text,expected_attr",
    [
        (429, "rate limited", "rate_limited"),
        (403, "Error 1015: You are being rate limited", "rate_limited"),
        (400, '{"error":"invalid_grant"}', "invalid_grant"),
        (401, '{"error":"invalid_client"}', "invalid_grant"),
    ],
)
def test_ensure_fresh_token_error_flags_preserve_state(
    tmp_path: Path, status_code: int, text: str, expected_attr: str
) -> None:
    token_path = tmp_path / ".trakt_tokens.json"
    lock_path = tmp_path / ".trakt_tokens.lock"
    settings_path = tmp_path / "settings.json"
    alerts_path = tmp_path / ".alerts_state.json"

    now = int(time.time())
    initial = trakt_auth.save_token_state(
        {
            "access_token": "keep_acc",
            "refresh_token": "keep_ref",
            "created_at": now,
            "expires_in": 86400,
        },
        username="mrkm32",
        token_state_path=str(token_path),
    )

    mock_session = MagicMock()
    mock_session.post.return_value = _make_response(status_code, text=text)

    res = trakt_auth.ensure_fresh_token(
        force=True,
        token_state_path=str(token_path),
        lock_path=str(lock_path),
        settings_path=str(settings_path),
        alerts_state_path=str(alerts_path),
        session=mock_session,
    )

    assert res.ok is False
    assert res.status_code == status_code
    assert getattr(res, expected_attr) is True
    assert trakt_auth.load_token_state(str(token_path)) == initial


def test_ensure_fresh_token_missing_file(tmp_path: Path) -> None:
    res = trakt_auth.ensure_fresh_token(
        token_state_path=str(tmp_path / "missing.json"),
        lock_path=str(tmp_path / "missing.lock"),
        settings_path=str(tmp_path / "settings.json"),
        alerts_state_path=str(tmp_path / "alerts.json"),
    )
    assert res.ok is False
    assert "No refresh token stored" in res.error


def test_webapp_trakt_client_retries_once_on_401() -> None:
    client = TraktClient()  # settings_path is None
    resp_401 = _make_response(401, text="Unauthorized")
    resp_200 = _make_response(200, json_data=[{"ok": True}])

    client.session = MagicMock()
    client.session.request.side_effect = [resp_401, resp_200]

    current_token = {"val": "expired_tok"}

    def fake_refresh(force=False, failed_access_token=None):
        current_token["val"] = "refreshed_tok"
        return trakt_auth.RefreshResult(ok=True, access_token="refreshed_tok", refreshed=True)

    with patch("webapp.trakt_client.get_trakt_token", side_effect=lambda _: current_token["val"]):
        with patch("scripts.trakt_auth.ensure_fresh_token", side_effect=fake_refresh) as mock_refresh:
            resp = client._request("GET", "/users/me/watchlist")

    assert resp.status_code == 200
    assert client.session.request.call_count == 2
    assert client.session.request.call_args_list[0].kwargs["headers"]["Authorization"] == "Bearer expired_tok"
    assert client.session.request.call_args_list[1].kwargs["headers"]["Authorization"] == "Bearer refreshed_tok"
    mock_refresh.assert_called_once_with(force=True, failed_access_token="expired_tok")


def test_content_trakt_apply_and_get_retry_on_401() -> None:
    import ui  # noqa: F401 - required before importing content.services.trakt
    import content.services.trakt as trakt_svc

    orig_current = list(trakt_svc.current_user)
    orig_users = [list(u) for u in trakt_svc.users]
    orig_lib_user = getattr(trakt_svc.library, "user", None)
    orig_ref_user = getattr(trakt_svc.library.refresh, "user", None)
    orig_rate = trakt_svc._rate_limit_until
    orig_auth_fail = trakt_svc._auth_failed_until
    orig_session = trakt_svc.session
    orig_check_ts = trakt_svc._last_token_check_ts
    orig_mtime = trakt_svc._last_token_file_mtime

    try:
        trakt_svc.current_user = ["mrkm32", "old_tok"]
        trakt_svc.users = [["mrkm32", "old_tok"], ["other", "keep_other"]]
        trakt_svc.library.user = ["mrkm32", "old_tok"]
        trakt_svc.library.refresh.user = ["mrkm32", "old_tok"]

        trakt_svc._apply_access_token("mid_tok", username="mrkm32")
        assert trakt_svc.current_user[1] == "mid_tok"
        assert trakt_svc.users[0][1] == "mid_tok"
        assert trakt_svc.users[1][1] == "keep_other"
        assert trakt_svc.library.user[1] == "mid_tok"
        assert trakt_svc.library.refresh.user[1] == "mid_tok"

        trakt_svc._rate_limit_until = 0
        trakt_svc._auth_failed_until = 0
        trakt_svc._last_token_check_ts = time.time()

        resp_401 = _make_response(401, text="Unauthorized")
        resp_200 = _make_response(200, json_data={"username": "mrkm32"})
        mock_sess = MagicMock()
        mock_sess.get.side_effect = [resp_401, resp_200]
        trakt_svc.session = mock_sess

        def fake_sync(force=False, failed_token=None):
            if force:
                assert failed_token == "mid_tok"
                trakt_svc._apply_access_token("new_tok", username="mrkm32")
                return True
            return False

        with patch.object(trakt_svc, "_sync_or_refresh_token", side_effect=fake_sync):
            data, _headers = trakt_svc.get("https://api.trakt.tv/users/me")

        assert isinstance(data, SimpleNamespace)
        assert data.username == "mrkm32"
        assert trakt_svc.current_user[1] == "new_tok"
        assert mock_sess.get.call_count == 2
        first_auth = mock_sess.get.call_args_list[0].kwargs["headers"]["Authorization"]
        second_auth = mock_sess.get.call_args_list[1].kwargs["headers"]["Authorization"]
        assert first_auth == "Bearer mid_tok"
        assert second_auth == "Bearer new_tok"
    finally:
        trakt_svc.current_user = orig_current
        trakt_svc.users = orig_users
        trakt_svc.library.user = orig_lib_user
        trakt_svc.library.refresh.user = orig_ref_user
        trakt_svc._rate_limit_until = orig_rate
        trakt_svc._auth_failed_until = orig_auth_fail
        trakt_svc.session = orig_session
        trakt_svc._last_token_check_ts = orig_check_ts
        trakt_svc._last_token_file_mtime = orig_mtime
