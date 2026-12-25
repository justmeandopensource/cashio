"""Registration, login, refresh tokens, API tokens (item 1a).

Two ways in: a browser login (JWT bearer) and a personal API token
(X-API-Key). Token management itself is JWT-only, so a leaked API token
cannot mint or revoke tokens. This is the only module that goes through the
real /user/login and, in one test, its rate limit.
"""

from datetime import datetime, timedelta, timezone

import jwt
import pytest
from pydantic import ValidationError

from tests.support import factories as f
from tests.support.api import Api
from tests.support.env import TEST_SECRET_KEY

NEW_USER = {
    "full_name": "Dana", "username": "dana", "email": "dana@example.test", "password": f.PASSWORD,
}


def _login(client, username, password=f.PASSWORD, expect=200):
    response = client.post("/user/login", data={"username": username, "password": password})
    assert response.status_code == expect, response.text
    return response.json()


@pytest.fixture
def registration_closed(monkeypatch):
    from app.repositories.settings import settings

    monkeypatch.setattr(settings, "REGISTRATION_ENABLED", False)


# -- registration ----------------------------------------------------------------


def test_first_user_can_always_register(client, db, registration_closed):
    assert client.get("/user/registration-status").json() == {"registration_open": True}
    response = client.post("/user/create", json=NEW_USER)
    assert response.status_code == 200 and response.json() == {"message": "user created successfully"}
    row = db.one("SELECT username, email, hashed_password, default_ledger_id FROM users")
    assert (row["username"], row["email"], row["default_ledger_id"]) == ("dana", "dana@example.test", None)
    assert row["hashed_password"] != f.PASSWORD and row["hashed_password"].startswith("$2b$")


def test_registration_closes_after_the_first_user(client, db, registration_closed):
    f.create_user(client, "alice")
    assert client.get("/user/registration-status").json() == {"registration_open": False}
    with db.unchanged():
        new = client.post("/user/create", json=NEW_USER)
        # An existing username gets the same answer, so a closed server does not reveal usernames.
        taken = client.post("/user/create", json={**NEW_USER, "username": "alice"})
    for response in (new, taken):
        assert response.status_code == 403
        assert response.json() == {"detail": "Registration is disabled on this server."}


def test_registration_open_by_setting(client, db):
    f.create_user(client, "alice")
    assert client.get("/user/registration-status").json() == {"registration_open": True}
    assert client.post("/user/create", json=NEW_USER).status_code == 200
    with db.unchanged():
        duplicate = client.post("/user/create", json=NEW_USER)
    assert duplicate.status_code == 400 and duplicate.json() == {"detail": "Username already registered"}


@pytest.mark.parametrize(
    "change", [{"password": "short"}, {"username": "ab"}, {"full_name": ""}, {"email": None}],
    ids=["short-password", "short-username", "empty-name", "no-email"],
)
def test_registration_validates_the_body(client, db, change):
    with db.unchanged():
        assert client.post("/user/create", json={**NEW_USER, **change}).status_code == 422


# -- login -----------------------------------------------------------------------


def test_login_gives_tokens_that_work(client, db):
    f.create_user(client, "alice")
    tokens = _login(client, "alice")
    assert tokens["token_type"] == "bearer" and tokens["access_token"] and tokens["refresh_token"]
    api = Api(client, {"Authorization": f"Bearer {tokens['access_token']}"})
    me = api.get("/user/me")
    assert (me["username"], me["full_name"], me["email"]) == ("alice", "Alice", "alice@example.test")
    assert api.post("/user/verify-token") == {"message": "token is valid"}
    # Only a hash of the refresh token is stored.
    stored = db.scalar("SELECT token_hash FROM refresh_tokens")
    assert stored != tokens["refresh_token"] and len(stored) == 64


def test_login_failures_are_401(client, db):
    f.create_user(client, "alice")
    with db.unchanged():
        wrong = _login(client, "alice", "not-the-password", expect=401)
        unknown = _login(client, "nobody", expect=401)
    assert wrong == unknown == {"detail": "Incorrect username or password"}


def test_sixth_login_in_a_minute_is_rate_limited(client):
    """The one test with the limiter on (5 logins a minute per client address)."""
    from app.rate_limit import limiter

    f.create_user(client, "alice")
    limiter.enabled = True
    statuses = [
        client.post("/user/login", data={"username": "alice", "password": "wrong-password"}).status_code
        for _ in range(6)
    ]
    assert statuses == [401, 401, 401, 401, 401, 429]
    # Even the right password is refused now.
    assert client.post("/user/login", data={"username": "alice", "password": f.PASSWORD}).status_code == 429


def test_limiter_is_off_again_for_the_next_test(client):
    from app.rate_limit import limiter

    assert limiter.enabled is False
    f.create_user(client, "alice")
    assert [_login(client, "alice", "x" * 9, expect=401) for _ in range(8)]


# -- refresh tokens ----------------------------------------------------------------


def test_refresh_rotates_the_token(client, db):
    f.create_user(client, "alice")
    first = _login(client, "alice")
    second = client.post("/user/refresh", json={"refresh_token": first["refresh_token"]})
    assert second.status_code == 200
    second = second.json()
    assert second["refresh_token"] != first["refresh_token"]
    assert db.count("refresh_tokens") == 1
    # The used token is gone; the new one works.
    assert client.post("/user/refresh", json={"refresh_token": first["refresh_token"]}).status_code == 401
    assert client.post("/user/refresh", json={"refresh_token": second["refresh_token"]}).status_code == 200
    Api(client, {"Authorization": f"Bearer {second['access_token']}"}).get("/user/me")


def test_refresh_refuses_unknown_and_expired_tokens(client, db):
    f.create_user(client, "alice")
    tokens = _login(client, "alice")
    assert client.post("/user/refresh", json={"refresh_token": "made-up"}).status_code == 401
    db.execute("UPDATE refresh_tokens SET expires_at = now() - interval '1 minute'")
    response = client.post("/user/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert response.status_code == 401 and response.json() == {"detail": "Invalid or expired refresh token"}


def test_logout_revokes_the_refresh_token(client, db):
    f.create_user(client, "alice")
    tokens = _login(client, "alice")
    other_device = _login(client, "alice")
    assert client.post("/user/logout", json={"refresh_token": tokens["refresh_token"]}).status_code == 200
    assert client.post("/user/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 401
    assert client.post("/user/refresh", json={"refresh_token": other_device["refresh_token"]}).status_code == 200


def test_change_password_revokes_every_refresh_token(client, db):
    api = f.create_user(client, "alice")
    tokens = [_login(client, "alice") for _ in range(2)]
    with db.unchanged():
        api.put("/user/change-password",
                {"current_password": "not-the-password", "new_password": "a-new-passphrase"}, expect=401)
        api.put("/user/change-password", {"current_password": f.PASSWORD, "new_password": "short"}, expect=422)
    api.put("/user/change-password", {"current_password": f.PASSWORD, "new_password": "a-new-passphrase"})
    assert db.count("refresh_tokens") == 0
    for token in tokens:
        assert client.post("/user/refresh", json={"refresh_token": token["refresh_token"]}).status_code == 401
    _login(client, "alice", f.PASSWORD, expect=401)
    _login(client, "alice", "a-new-passphrase")


# -- JWTs --------------------------------------------------------------------------


def _jwt(claims, key=TEST_SECRET_KEY):
    return {"Authorization": f"Bearer {jwt.encode(claims, key, algorithm='HS256')}"}


def test_bad_jwts_are_401(client):
    f.create_user(client, "alice")
    soon = datetime.now(timezone.utc) + timedelta(minutes=5)
    past = datetime.now(timezone.utc) - timedelta(minutes=5)
    assert client.get("/user/me", headers=_jwt({"sub": "alice", "exp": soon})).status_code == 200
    for headers in (
        _jwt({"sub": "alice", "exp": past}),  # expired
        _jwt({"sub": "alice", "exp": soon}, key="another-secret-key-of-enough-length"),  # forged
        _jwt({"sub": "nobody", "exp": soon}),  # user does not exist
        _jwt({"exp": soon}),  # no subject
        {"Authorization": "Bearer garbage"},
        {"Authorization": "Basic YWxpY2U6cGFzcw=="},
        {},
    ):
        response = client.get("/user/me", headers=headers)
        assert response.status_code == 401, headers


# -- API tokens ----------------------------------------------------------------------


def test_api_token_lifecycle(world, db):
    w = world
    created = w.api.post("/user/api-tokens", {"name": "rb1n"})
    token = created["token"]
    assert token.startswith("cashio_pat_") and created["last4"] == token[-4:]
    assert (created["name"], created["revoked"], created["last_used_at"], created["expires_at"]) == (
        "rb1n", False, None, None)
    # Only the hash is stored, and the list never shows the token again.
    row = db.one("SELECT token_hash, last4 FROM api_tokens")
    assert token not in row["token_hash"] and len(row["token_hash"]) == 64
    (listed,) = w.api.get("/user/api-tokens")
    assert "token" not in listed and listed["id"] == created["id"]

    keyed = w.api.with_headers({"X-API-Key": token})
    assert [l["ledger_id"] for l in keyed.get("/ledger/list")] == [w.uk]
    assert keyed.get("/user/me")["username"] == "alice"
    f.expense(keyed, w.uk, w.current, "5.00", w.groceries)
    assert db.scalar("SELECT last_used_at FROM api_tokens") is not None

    assert w.api.delete(f"/user/api-tokens/{created['id']}") == {"message": "API token revoked"}
    with db.unchanged():
        keyed.get("/ledger/list", expect=401)
    (listed,) = w.api.get("/user/api-tokens")
    assert listed["revoked"] is True


def test_token_management_needs_a_browser_login(world, db):
    """A leaked API token must not be able to mint, list or revoke tokens."""
    w = world
    keyed = f.api_key_for(w.api)
    with db.unchanged(ignore=("api_tokens",)):
        keyed.post("/user/api-tokens", {"name": "second"}, expect=401)
        keyed.get("/user/api-tokens", expect=401)
        keyed.delete(f"/user/api-tokens/{keyed.token_id}", expect=401)
    assert db.count("api_tokens") == 1 and db.scalar("SELECT revoked FROM api_tokens") is False


def test_expired_and_misused_api_tokens_are_401(world, db):
    w = world
    expiring = w.api.post("/user/api-tokens", {"name": "short-lived", "expires_days": 1})
    assert expiring["expires_at"] is not None
    keyed = w.api.with_headers({"X-API-Key": expiring["token"]})
    keyed.get("/ledger/list")
    # An API token sent as a bearer token is not a JWT.
    w.api.with_headers({"Authorization": f"Bearer {expiring['token']}"}).get("/ledger/list", expect=401)
    w.api.with_headers({"X-API-Key": "cashio_pat_made-up"}).get("/ledger/list", expect=401)
    w.api.with_headers({"X-API-Key": "no-prefix"}).get("/ledger/list", expect=401)
    db.execute("UPDATE api_tokens SET expires_at = now() - interval '1 minute'")
    keyed.get("/ledger/list", expect=401)


def test_api_tokens_are_per_user(world, bob_world, db):
    mine = world.api.post("/user/api-tokens", {"name": "mine"})
    assert bob_world.api.get("/user/api-tokens") == []
    with db.unchanged():
        bob_world.api.delete(f"/user/api-tokens/{mine['id']}", expect=404)
        world.api.post("/user/api-tokens", {"name": ""}, expect=422)
        world.api.post("/user/api-tokens", {"name": "x", "expires_days": 0}, expect=422)
    # Alice's key opens Alice's data only.
    keyed = world.api.with_headers({"X-API-Key": mine["token"]})
    keyed.get(f"/ledger/{bob_world.ledger}", expect=404)


# -- profile -------------------------------------------------------------------------


def test_profile_update(world, db):
    w = world
    updated = w.api.put("/user/me", {"full_name": "Alice Example"})
    assert (updated["full_name"], updated["email"]) == ("Alice Example", "alice@example.test")
    assert db.scalar("SELECT full_name FROM users") == "Alice Example"


# -- SECRET_KEY guard ----------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [None, "", "   ", "xxxxxxxxxxxxxxxxxxxxxxxxxxxxx", "replace-with-a-long-random-string",
     "  replace-with-a-long-random-string  "],
    ids=["unset", "empty", "whitespace", "old-default", "setup-template", "template-padded"],
)
def test_settings_refuse_a_missing_or_placeholder_secret_key(monkeypatch, value):
    from app.repositories.settings import Settings

    if value is None:
        monkeypatch.delenv("SECRET_KEY")
    else:
        monkeypatch.setenv("SECRET_KEY", value)
    with pytest.raises(ValidationError, match="SECRET_KEY"):
        Settings(_env_file=None)


def test_settings_accept_a_real_secret_key(monkeypatch):
    from app.repositories.settings import Settings

    monkeypatch.setenv("SECRET_KEY", "5f2b8c0e4d7a4e0c9f3a1b6d8e2c7f40")
    assert Settings(_env_file=None).SECRET_KEY == "5f2b8c0e4d7a4e0c9f3a1b6d8e2c7f40"
