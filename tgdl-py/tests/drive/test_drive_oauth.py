from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from drive_fakes import CLIENT_ID, SCOPE, FakeDrive

from tgdl.remote.base import RemoteAuthError
from tgdl.remote.http import Http
from tgdl.remote.oauth import ClientSecrets, Credentials, Token, TokenStore, authorize


@pytest.fixture
def drive():
    with FakeDrive() as fake:
        yield fake


def test_client_secrets_reads_the_desktop_app_file(tmp_path: Path) -> None:
    path = tmp_path / "client_secret.json"
    path.write_text(
        json.dumps({"installed": {"client_id": "abc", "client_secret": "xyz", "token_uri": "http://t"}}),
        encoding="utf-8",
    )
    secrets = ClientSecrets.load(path)
    assert (secrets.client_id, secrets.client_secret, secrets.token_uri) == ("abc", "xyz", "http://t")
    assert secrets.auth_uri.startswith("https://accounts.google.com/")


def test_client_secrets_rejects_other_files(tmp_path: Path) -> None:
    with pytest.raises(RemoteAuthError, match="not found"):
        ClientSecrets.load(tmp_path / "missing.json")
    web = tmp_path / "web.json"
    web.write_text(json.dumps({"web": {"client_id": "abc"}}), encoding="utf-8")
    with pytest.raises(RemoteAuthError, match="Desktop app"):
        ClientSecrets.load(web)
    broken = tmp_path / "broken.json"
    broken.write_text("{nope", encoding="utf-8")
    with pytest.raises(RemoteAuthError, match="Cannot read"):
        ClientSecrets.load(broken)


def test_login_exchanges_the_code_with_pkce(drive: FakeDrive) -> None:
    shown: list[str] = []
    token = authorize(
        drive.secrets(), http=Http(timeout=10), open_browser=drive.browser(), on_url=shown.append, timeout=10
    )
    assert token.refresh_token == drive.refresh_token
    assert token.access_token in drive.valid_tokens
    assert token.expires_at > time.time() + 3000
    assert token.scope == SCOPE
    # The authorization request: loopback redirect, PKCE with S256, least-privilege scope.
    assert f"client_id={CLIENT_ID}" in shown[0]
    assert "code_challenge_method=S256" in shown[0]
    assert "redirect_uri=http%3A%2F%2F127.0.0.1%3A" in shown[0]
    exchange = drive.token_calls[0]
    assert exchange["grant_type"] == "authorization_code"
    assert len(exchange["code_verifier"]) >= 43


def test_login_denied_or_forged_or_silent(drive: FakeDrive) -> None:
    with pytest.raises(RemoteAuthError, match="access_denied"):
        authorize(drive.secrets(), http=Http(timeout=10), open_browser=drive.browser(deny=True), timeout=10)
    # An answer with another `state` is ignored: the login then times out.
    with pytest.raises(RemoteAuthError, match="timed out"):
        authorize(
            drive.secrets(), http=Http(timeout=10), open_browser=drive.browser(wrong_state=True), timeout=1.5
        )
    with pytest.raises(RemoteAuthError, match="timed out"):
        authorize(drive.secrets(), http=Http(timeout=10), open_browser=None, timeout=0.6)
    assert drive.token_calls == []  # no code ever reached the token endpoint


def test_token_store_round_trip(tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "drive" / "token.json")
    assert store.load() is None
    store.save(Token("a", "r", 123.0, "s"))
    assert store.load() == Token("a", "r", 123.0, "s")
    assert store.delete() is True
    assert store.delete() is False
    assert store.load() is None


def test_credentials_refresh_when_expired(drive: FakeDrive, tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "token.json")
    store.save(Token("stale", drive.refresh_token, time.time() - 10, SCOPE))
    credentials = Credentials(drive.secrets(), store, Http(timeout=10))
    assert credentials.logged_in
    fresh = credentials.access_token()
    assert fresh in drive.valid_tokens
    assert credentials.access_token() == fresh  # still valid: no second refresh
    assert [c["grant_type"] for c in drive.token_calls] == ["refresh_token"]
    saved = store.load()
    assert saved is not None
    assert saved.access_token == fresh
    assert saved.refresh_token == drive.refresh_token  # a refresh answer carries no refresh token


def test_credentials_invalidate_forces_a_refresh(drive: FakeDrive, tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "token.json")
    store.save(Token("rejected-by-server", drive.refresh_token, time.time() + 3600, SCOPE))
    credentials = Credentials(drive.secrets(), store, Http(timeout=10))
    assert credentials.access_token() == "rejected-by-server"
    credentials.invalidate()
    assert credentials.access_token() in drive.valid_tokens


def test_credentials_without_login_or_with_revoked_login(drive: FakeDrive, tmp_path: Path) -> None:
    credentials = Credentials(drive.secrets(), TokenStore(tmp_path / "none.json"), Http(timeout=10))
    assert not credentials.logged_in
    with pytest.raises(RemoteAuthError, match="tgdl drive login"):
        credentials.access_token()

    store = TokenStore(tmp_path / "token.json")
    store.save(Token("", "revoked", 0.0, SCOPE))
    revoked = Credentials(drive.secrets(), store, Http(timeout=10))
    with pytest.raises(RemoteAuthError, match="no longer works"):
        revoked.access_token()
