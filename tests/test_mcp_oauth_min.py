"""SoloAS (single-client OAuth for wallet MCP) — Task 4 of the slim own-AS plan.

Provider-level cycle plus HTTP-level flow through the mounted walletMcp http app
(simulates OpenCode: authorize -> login -> code -> token -> Bearer MCP call ->
refresh -> revoke). PKCE-S256, client_secret and redirect checks are enforced
by the SDK handlers; these tests pin registration and scope behavior on top.
"""

import base64
import hashlib
import os
import sys
from datetime import date
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient
from pydantic import AnyUrl

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from config import Config
from main.app.authentication import mcp as solo
from main.app.authentication.session import SessionManager
from main.app.authentication.util import createAccessToken, hashPassword
from main.app.authentication.verifier import REVOKED_ACCESS_JTIS
from main.app.wallet.entries import EntriesManager, EntryCreate
from main.app.wallet.wallets import WalletsManager
from main.controller import wallet_controller as walletController
from main.models.user import User
from tests.test_wallet_positions import _live_ok

CLIENT_ID = "test-opencode"
CLIENT_SECRET = "test-secret-not-production"
REDIRECT_URI = "http://localhost:8080/callback"
VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")


def _use_test_env(monkeypatch, dbSession):
    monkeypatch.setattr(Config.USER, "MCP_OAUTH_CLIENT_ID", CLIENT_ID)
    monkeypatch.setattr(Config.USER, "MCP_OAUTH_CLIENT_SECRET", CLIENT_SECRET)
    monkeypatch.setattr("main.app.authentication.mcp.provider.SessionLocal", lambda: dbSession)
    monkeypatch.setattr("main.app.authentication.mcp.login.SessionLocal", lambda: dbSession)
    monkeypatch.setattr(walletController, "SessionLocal", lambda: dbSession)
    monkeypatch.setattr("main.app.wallet.positions.getSession", lambda: SimpleNamespace(get=_live_ok))
    provider = solo.SoloOAuthProvider()
    walletController.walletProvider.clear()
    REVOKED_ACCESS_JTIS.clear()
    return provider


def _seed_user(dbSession, username="oauthuser", password="correct-horse-9"):
    user = User(username=username, email=f"{username}@example.com", passwordHash=hashPassword(password), roles="USER")
    dbSession.add(user)
    dbSession.commit()
    dbSession.refresh(user)
    session = SessionManager.createSession(dbSession, user.userId, "pytest")
    return int(user.userId), session.sessionId


def _params(**override):
    from mcp.server.auth.provider import AuthorizationParams

    base = {
        "state": "xyz",
        "scopes": ["wallet"],
        "code_challenge": CHALLENGE,
        "redirect_uri": AnyUrl(REDIRECT_URI),
        "redirect_uri_provided_explicitly": True,
        "resource": None,
    }
    base.update(override)
    return AuthorizationParams(**base)


async def _login_code(provider, userId, sessionId, state="xyz"):
    client = await provider.get_client(CLIENT_ID)
    loginUrl = await provider.authorize(client, _params(state=state))
    requestId = parse_qs(urlparse(loginUrl).query)["request_id"][0]
    pending = provider.takePending(requestId)
    return provider.issueCode(
        pending["client_id"],
        str(userId),
        sessionId,
        pending["code_challenge"],
        pending["redirect_uri"],
        pending["redirect_provided"],
        pending["scopes"],
        pending["resource"] or f"{Config.USER.MCP_PUBLIC_BASE_URL.rstrip('/')}/wallet/mcp",
    )


async def test_full_cycle_provider_level(dbSession, monkeypatch):
    """Real HTTP /token route: code -> token -> refresh rotation (no SDK token methods)."""
    provider = _use_test_env(monkeypatch, dbSession)
    userId, _ = _seed_user(dbSession)
    with TestClient(_http_app(), raise_server_exceptions=False) as httpClient:
        minted = _basic_token_post(httpClient, _fresh_code(httpClient))
        assert minted.status_code == 200, minted.text
        tokens = minted.json()
        assert tokens["scope"] == "wallet" and tokens["refresh_token"]

        access = await provider.load_access_token(tokens["access_token"])
        assert access is not None and access.subject == str(userId)

        rotated = httpClient.post(
            "/token",
            data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]},
            headers=_basic_header(),
        )
        assert rotated.status_code == 200, rotated.text
        rotatedTokens = rotated.json()
        assert rotatedTokens["refresh_token"] != tokens["refresh_token"]

        stale = httpClient.post(
            "/token",
            data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]},
            headers=_basic_header(),
        )
        assert stale.status_code == 400 and "invalid_grant" in stale.text


async def test_register_client_and_scopes(dbSession, monkeypatch):
    provider = _use_test_env(monkeypatch, dbSession)
    assert await provider.get_client("unknown") is None
    from mcp.server.auth.provider import AuthorizeError
    from mcp.shared.auth import OAuthClientInformationFull

    client = await provider.get_client(CLIENT_ID)
    with pytest.raises(AuthorizeError):
        await provider.authorize(client, _params(scopes=["admin"]))
    publicClient = OAuthClientInformationFull(
        client_id="dcr-static-pin",
        redirect_uris=[AnyUrl(REDIRECT_URI)],
        token_endpoint_auth_method="none",
        grant_types=["authorization_code", "refresh_token"],
        scope="wallet",
    )
    await provider.register_client(publicClient)
    assert await provider.get_client("dcr-static-pin") == publicClient


async def test_empty_secret_refuses_authorize(dbSession, monkeypatch):
    provider = _use_test_env(monkeypatch, dbSession)
    monkeypatch.setattr(Config.USER, "MCP_OAUTH_CLIENT_SECRET", "")
    assert await provider.get_client(CLIENT_ID) is None


async def test_authorize_rejects_missing_pkce(dbSession, monkeypatch):
    provider = _use_test_env(monkeypatch, dbSession)
    from mcp.server.auth.provider import AuthorizeError

    client = await provider.get_client(CLIENT_ID)
    with pytest.raises(AuthorizeError):
        await provider.authorize(client, _params(code_challenge=""))


async def test_authorize_rejects_plain_pkce(dbSession, monkeypatch):
    provider = _use_test_env(monkeypatch, dbSession)
    from mcp.server.auth.provider import AuthorizeError

    client = await provider.get_client(CLIENT_ID)
    params = _params()
    plain = SimpleNamespace(
        state=params.state,
        scopes=params.scopes,
        code_challenge=params.code_challenge,
        code_challenge_method="plain",
        redirect_uri=params.redirect_uri,
        redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
        resource=params.resource,
    )
    with pytest.raises(AuthorizeError):
        await provider.authorize(client, plain)


def test_expired_refresh_rejected(dbSession, monkeypatch):
    """Real HTTP /token route rejects an expired refresh token with invalid_grant."""
    import time

    from main.controller import wallet_controller as walletController

    _use_test_env(monkeypatch, dbSession)
    _seed_user(dbSession)
    with TestClient(_http_app(), raise_server_exceptions=False) as httpClient:
        tokens = _basic_token_post(httpClient, _fresh_code(httpClient)).json()
        record = walletController.walletProvider.authlibStore.refreshTokens[tokens["refresh_token"]]
        record.expiresAt = time.time() - 10
        expired = httpClient.post(
            "/token",
            data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]},
            headers=_basic_header(),
        )
        assert expired.status_code == 400 and "invalid_grant" in expired.text


async def test_revoked_session_access_fails(dbSession, monkeypatch):
    provider = _use_test_env(monkeypatch, dbSession)
    userId, sessionId = _seed_user(dbSession)
    token = createAccessToken({"userId": str(userId), "sessionId": sessionId})
    assert await provider.load_access_token(token) is not None
    assert SessionManager.revokeSession(dbSession, sessionId, userId)
    assert await provider.load_access_token(token) is None


def _http_app():
    from main.controller.wallet_controller import mcp as walletMcp

    return walletMcp.http_app(path="/", transport="streamable-http", stateless_http=True)


def _authorize_request_id(client):
    response = client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT_URI,
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
            "state": "xyz",
            "scope": "wallet",
        },
        follow_redirects=False,
    )
    assert response.status_code == 302
    return parse_qs(urlparse(response.headers["location"]).query)["request_id"][0]


def _login_post(client, requestId, username="oauthuser", password="correct-horse-9"):
    response = client.post(
        f"/oauth/login?request_id={requestId}",
        data={"username": username, "password": password},
        follow_redirects=False,
    )
    # The session cookie is Secure (prod parity): httpx's jar drops Secure
    # cookies on http, so propagate it explicitly like a browser on localhost.
    raw = response.headers.get("set-cookie", "")
    for part in raw.split(";"):
        if part.strip().startswith("mansa_token="):
            client.cookies.set("mansa_token", part.strip().split("=", 1)[1].strip('"'))
    return response


def _token_post(client, data):
    return client.post("/token", data=data)


def _basic_header(secret=CLIENT_SECRET, clientId=CLIENT_ID):
    return {"Authorization": f"Basic {base64.b64encode(f'{clientId}:{secret}'.encode()).decode()}"}


def _fresh_code(httpClient):
    requestId = _authorize_request_id(httpClient)
    login = _login_post(httpClient, requestId)
    assert login.status_code == 302
    return parse_qs(urlparse(login.headers["location"]).query)["code"][0]


def test_http_basic_only_exchange_200_and_bearer_call(dbSession, monkeypatch):
    """OpenCode shape: Basic-only token POST (no body client_id) mints + Bearer MCP call works."""
    _use_test_env(monkeypatch, dbSession)
    _seed_user(dbSession)
    with TestClient(_http_app(), raise_server_exceptions=False) as httpClient:
        minted = _basic_token_post(httpClient, _fresh_code(httpClient))
        assert minted.status_code == 200, minted.text
        minted = minted.json()
        assert minted["scope"] == "wallet" and minted["refresh_token"]
        refreshed = httpClient.post(
            "/token",
            data={"grant_type": "refresh_token", "refresh_token": minted["refresh_token"]},
            headers=_basic_header(),
        )
        assert refreshed.status_code == 200, refreshed.text
        call = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "wallet_positions", "arguments": {"authorization": f"Bearer {minted['access_token']}"}},
        }
        authed = httpClient.post(
            "/",
            json=call,
            headers={
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {minted['access_token']}",
            },
        )
        assert authed.status_code == 200, authed.text


def _basic_token_post(httpClient, code, secret=CLIENT_SECRET, clientId=CLIENT_ID):
    return httpClient.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": VERIFIER,
        },
        headers=_basic_header(secret, clientId),
    )


def test_http_basic_only_exchange_posts_without_body_id(dbSession, monkeypatch):
    _use_test_env(monkeypatch, dbSession)
    _seed_user(dbSession)
    with TestClient(_http_app(), raise_server_exceptions=False) as httpClient:
        first = _basic_token_post(httpClient, _fresh_code(httpClient))
        assert first.status_code == 200, first.text
        assert first.json()["scope"] == "wallet"


def test_http_basic_wrong_secret_401(dbSession, monkeypatch):
    _use_test_env(monkeypatch, dbSession)
    _seed_user(dbSession)
    with TestClient(_http_app(), raise_server_exceptions=False) as httpClient:
        wrong = _basic_token_post(httpClient, _fresh_code(httpClient), secret="nope")
        assert wrong.status_code == 401 and "invalid_client" in wrong.text


def test_http_missing_both_client_id_and_basic_401(dbSession, monkeypatch):
    _use_test_env(monkeypatch, dbSession)
    _seed_user(dbSession)
    with TestClient(_http_app(), raise_server_exceptions=False) as httpClient:
        missing = _token_post(
            httpClient,
            {
                "grant_type": "authorization_code",
                "code": _fresh_code(httpClient),
                "redirect_uri": REDIRECT_URI,
                "code_verifier": VERIFIER,
            },
        )
        assert missing.status_code == 401 and "invalid_client" in missing.text


def test_http_body_shape_still_200(dbSession, monkeypatch):
    """Pre-Basic contract: body client_id+client_secret keeps minting (no regression)."""
    _use_test_env(monkeypatch, dbSession)
    _seed_user(dbSession)
    with TestClient(_http_app(), raise_server_exceptions=False) as httpClient:
        body = _token_post(
            httpClient,
            {
                "grant_type": "authorization_code",
                "code": _fresh_code(httpClient),
                "redirect_uri": REDIRECT_URI,
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "code_verifier": VERIFIER,
            },
        )
        assert body.status_code == 200, body.text


def test_issuer_advertises_public_base(dbSession, monkeypatch):
    """RFC 8414 §3.3: metadata issuer must equal the public origin clients fetch from."""
    _use_test_env(monkeypatch, dbSession)
    with TestClient(_http_app(), raise_server_exceptions=False) as httpClient:
        meta = httpClient.get("/.well-known/oauth-authorization-server")
        assert meta.status_code == 200, meta.text
        body = meta.json()
        public = Config.USER.MCP_PUBLIC_BASE_URL.rstrip("/")
        assert body["issuer"] == f"{public}/"
        assert str(body["authorization_endpoint"]).startswith(public)
        assert str(body["token_endpoint"]).startswith(public)


def test_http_no_session_shows_login_form(dbSession, monkeypatch):
    _use_test_env(monkeypatch, dbSession)
    _seed_user(dbSession)
    with TestClient(_http_app(), raise_server_exceptions=False) as httpClient:
        requestId = _authorize_request_id(httpClient)
        page = httpClient.get(f"/oauth/login?request_id={requestId}")
        assert page.status_code == 200
        assert "<form" in page.text and "password" in page.text


def test_http_full_flow_token_refresh_revoke(dbSession, monkeypatch):
    _use_test_env(monkeypatch, dbSession)
    _seed_user(dbSession)
    with TestClient(_http_app(), raise_server_exceptions=False) as httpClient:
        requestId = _authorize_request_id(httpClient)
        login = _login_post(httpClient, requestId)
        assert login.status_code == 302
        code = parse_qs(urlparse(login.headers["location"]).query)["code"][0]

        tokenBody = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "code_verifier": VERIFIER,
        }
        first = _token_post(httpClient, tokenBody)
        assert first.status_code == 200, first.text
        firstTokens = first.json()
        assert firstTokens["scope"] == "wallet" and firstTokens["refresh_token"]

        reuse = _token_post(httpClient, tokenBody)
        assert reuse.status_code == 400 and "invalid_grant" in reuse.text

        refreshed = _token_post(
            httpClient,
            {
                "grant_type": "refresh_token",
                "refresh_token": firstTokens["refresh_token"],
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
            },
        )
        assert refreshed.status_code == 200, refreshed.text
        secondTokens = refreshed.json()
        assert secondTokens["refresh_token"] != firstTokens["refresh_token"]

        staleRefresh = _token_post(
            httpClient,
            {
                "grant_type": "refresh_token",
                "refresh_token": firstTokens["refresh_token"],
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
            },
        )
        assert staleRefresh.status_code == 400 and "invalid_grant" in staleRefresh.text

        revoke = httpClient.post(
            "/revoke",
            data={"token": secondTokens["access_token"], "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET},
        )
        assert revoke.status_code == 200
        assert walletController.walletProvider.authlibStore.codes == {}


def test_revoke_invalidates_db_session(dbSession, monkeypatch):
    """POST /revoke must run provider.revoke_token -> SessionManager.revokeSession."""
    from main.app.authentication.tokens import rawClaims
    from main.app.authentication.verifier import verifyAccessTokenClaims

    _use_test_env(monkeypatch, dbSession)
    _seed_user(dbSession)
    with TestClient(_http_app(), raise_server_exceptions=False) as httpClient:
        token = _basic_token_post(httpClient, _fresh_code(httpClient)).json()["access_token"]
        claims = rawClaims(token)
        sibling = createAccessToken({"userId": str(claims["userId"]), "sessionId": claims["sessionId"]})
        assert verifyAccessTokenClaims(sibling, dbSession) is not None

        revoke = httpClient.post(
            "/revoke",
            data={"token": token, "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET},
        )
        assert revoke.status_code == 200
        assert verifyAccessTokenClaims(sibling, dbSession) is None


def test_revoke_refresh_token_invalidates_db_session(dbSession, monkeypatch):
    """Revoking a refresh token must also revoke the backing DB session."""
    from main.app.authentication.tokens import rawClaims
    from main.app.authentication.verifier import verifyAccessTokenClaims

    _use_test_env(monkeypatch, dbSession)
    _seed_user(dbSession)
    with TestClient(_http_app(), raise_server_exceptions=False) as httpClient:
        tokens = _basic_token_post(httpClient, _fresh_code(httpClient)).json()
        claims = rawClaims(tokens["access_token"])
        sibling = createAccessToken({"userId": str(claims["userId"]), "sessionId": claims["sessionId"]})
        assert verifyAccessTokenClaims(sibling, dbSession) is not None

        revoke = httpClient.post(
            "/revoke",
            data={"token": tokens["refresh_token"], "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET},
        )
        assert revoke.status_code == 200
        assert verifyAccessTokenClaims(sibling, dbSession) is None


def test_http_pkce_mismatch_and_wrong_secret(dbSession, monkeypatch):
    _use_test_env(monkeypatch, dbSession)
    _seed_user(dbSession)
    with TestClient(_http_app(), raise_server_exceptions=False) as httpClient:
        requestId = _authorize_request_id(httpClient)
        code = parse_qs(urlparse(_login_post(httpClient, requestId).headers["location"]).query)["code"][0]
        bad = _token_post(
            httpClient,
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "code_verifier": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
            },
        )
        # Authlib follows RFC 6749: grant failures (bad code, PKCE mismatch)
        # are 400 invalid_grant; bad client secrets are 401 invalid_client.
        assert bad.status_code == 400 and "invalid_grant" in bad.text

        requestId = _authorize_request_id(httpClient)
        page = httpClient.get(f"/oauth/login?request_id={requestId}", follow_redirects=False)
        assert page.status_code == 302
        code = parse_qs(urlparse(page.headers["location"]).query)["code"][0]
        wrongSecret = _token_post(
            httpClient,
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "client_id": CLIENT_ID,
                "client_secret": "nope",
                "code_verifier": VERIFIER,
            },
        )
        assert wrongSecret.status_code == 401 and "invalid_client" in wrongSecret.text


def test_http_session_cookie_resumes_login(dbSession, monkeypatch):
    _use_test_env(monkeypatch, dbSession)
    _seed_user(dbSession)
    with TestClient(_http_app(), raise_server_exceptions=False) as httpClient:
        requestId = _authorize_request_id(httpClient)
        assert _login_post(httpClient, requestId).status_code == 302
        secondId = _authorize_request_id(httpClient)
        resume = httpClient.get(f"/oauth/login?request_id={secondId}", follow_redirects=False)
        assert resume.status_code == 302
        assert "code=" in resume.headers["location"]


def test_http_bearer_mcp_call_refresh_revoke_cycle(dbSession, monkeypatch):
    """OpenCode-shaped E2E: token -> Bearer MCP call -> refresh still works -> revoke kills access."""
    _use_test_env(monkeypatch, dbSession)
    userId, _ = _seed_user(dbSession)
    wallet = WalletsManager.getMyWallet(dbSession, userId)
    EntriesManager.addEntry(
        dbSession,
        wallet,
        EntryCreate(side="Compra", asset_type="ACOES", ticker="PETR4", date=date(2026, 1, 2), quantity=10, price=10.0),
    )
    with TestClient(_http_app(), raise_server_exceptions=False) as httpClient:
        requestId = _authorize_request_id(httpClient)
        code = parse_qs(urlparse(_login_post(httpClient, requestId).headers["location"]).query)["code"][0]
        tokens = _token_post(
            httpClient,
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "code_verifier": VERIFIER,
            },
        ).json()
        bearer = {"Authorization": f"Bearer {tokens['access_token']}"}

        anonymous = httpClient.post(
            "/",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "1"},
                },
            },
            headers={"Accept": "application/json, text/event-stream"},
        )
        assert anonymous.status_code == 401

        call = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "wallet_positions", "arguments": {"authorization": f"Bearer {tokens['access_token']}"}},
        }
        authed = httpClient.post("/", json=call, headers={"Accept": "application/json, text/event-stream", **bearer})
        assert authed.status_code == 200, authed.text
        assert "PETR4" in authed.text

        httpClient.post(
            "/revoke", data={"token": tokens["access_token"], "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}
        )
        after = httpClient.post("/", json=call, headers={"Accept": "application/json, text/event-stream", **bearer})
        assert after.status_code == 401 and "invalid_token" in after.text


def test_prm_resource_has_no_trailing_slash(dbSession, monkeypatch):
    """RFC 9728 exact-match: PRM resource == canonical wallet MCP URL (no slash)."""
    _use_test_env(monkeypatch, dbSession)
    with TestClient(_http_app(), raise_server_exceptions=False) as httpClient:
        meta = httpClient.get("/.well-known/oauth-protected-resource/wallet/mcp", follow_redirects=False)
        assert meta.status_code == 200, meta.text
        assert meta.json()["resource"] == f"{Config.USER.MCP_PUBLIC_BASE_URL.rstrip('/')}/wallet/mcp"
        assert not meta.json()["resource"].endswith("/")


def test_http_login_form_has_google_link(dbSession, monkeypatch):
    """No-session authorize form offers Google with the same request_id preserved."""
    _use_test_env(monkeypatch, dbSession)
    _seed_user(dbSession)
    with TestClient(_http_app(), raise_server_exceptions=False) as httpClient:
        requestId = _authorize_request_id(httpClient)
        page = httpClient.get(f"/oauth/login?request_id={requestId}")
        assert page.status_code == 200
        assert "Continue with Google" in page.text
        assert "/auth/google" in page.text
        assert requestId in page.text
        assert "redirect_url" in page.text


def test_google_entry_preserves_oauth_resume(dbSession, monkeypatch):
    """SSO entry keeps an OAuth resume target as state (mocked, no network)."""
    from unittest.mock import AsyncMock, patch

    from fastapi import FastAPI
    from fastapi.responses import RedirectResponse

    from main.controller.authentication_controller import router as authRouter

    _use_test_env(monkeypatch, dbSession)
    resume = solo.oauthResumePath("req-abc-123")

    app = FastAPI()
    app.include_router(authRouter)
    mockSSO = AsyncMock()
    mockSSO.__aenter__ = AsyncMock(return_value=mockSSO)
    mockSSO.__aexit__ = AsyncMock(return_value=False)
    mockSSO.get_login_redirect = AsyncMock(return_value=RedirectResponse("https://accounts.google.com/x"))
    with patch("main.controller.authentication_controller.getGoogleSSO", return_value=mockSSO):
        with TestClient(app, raise_server_exceptions=False) as authClient:
            authClient.get("/auth/google", params={"redirect_url": resume}, follow_redirects=False)
    assert mockSSO.get_login_redirect.call_args[1]["state"] == resume


def test_oauth_resume_guard_rejects_open_redirect():
    from main.controller.authentication_controller import isSafeOAuthResume

    assert isSafeOAuthResume("/wallet/mcp/oauth/login?request_id=abc")
    assert isSafeOAuthResume("/oauth/login?request_id=abc")
    assert not isSafeOAuthResume("https://evil.example/callback")
    assert not isSafeOAuthResume("//evil.example/wallet/mcp/oauth/login?request_id=abc")
    assert not isSafeOAuthResume("/evil?request_id=abc")
    assert not isSafeOAuthResume("/wallet/mcp/oauth/login")
    assert not isSafeOAuthResume("/wallet/mcp/oauth/login?request_id=")
    assert not isSafeOAuthResume("/oauth/evil?request_id=abc")


def test_oauth_resume_guard_rejects_edge_strings():
    from main.controller.authentication_controller import isSafeOAuthResume

    assert not isSafeOAuthResume("/oauth/login?request_id=x\\evil")
    assert not isSafeOAuthResume("/oauth\\login?request_id=x")
    assert not isSafeOAuthResume("/oauth/login/../x?request_id=x")
    assert not isSafeOAuthResume("/oauth/login%2F..%2Fx?request_id=x")
    assert not isSafeOAuthResume("/oauth/login%5C?request_id=x")
    assert not isSafeOAuthResume("/oauth/login?request_id=a&request_id=b")
    assert not isSafeOAuthResume("/oauth/login?request_id=")


def test_oauth_resume_guard_pins_fragment_and_params_accept():
    from main.controller.authentication_controller import isSafeOAuthResume

    # Fragment is never sent over the wire; urlparse splits it off so the
    # guard still sees path /oauth/login + single request_id -> accepts (harmless).
    assert isSafeOAuthResume("/oauth/login?request_id=x#frag")
    # urlparse splits ;evil into params, path stays /oauth/login, so the
    # guard accepts -> pinned True; params change neither route nor query (harmless).
    assert isSafeOAuthResume("/oauth/login;evil?request_id=x")


def test_google_callback_resumes_pending_authorize(dbSession, monkeypatch):
    """Mocked Google callback sets the session cookie, then login resumes to a code."""
    from unittest.mock import AsyncMock, MagicMock, patch
    from urllib.parse import parse_qs, quote, urlparse

    from fastapi import FastAPI

    from config import getSession
    from main.controller.authentication_controller import router as authRouter

    _use_test_env(monkeypatch, dbSession)
    with TestClient(_http_app(), raise_server_exceptions=False) as httpClient:
        requestId = _authorize_request_id(httpClient)
        resume = solo.oauthResumePath(requestId)

        authApp = FastAPI()
        authApp.include_router(authRouter)
        authApp.dependency_overrides[getSession] = lambda: dbSession
        mockSSO = AsyncMock()
        mockSSO.__aenter__ = AsyncMock(return_value=mockSSO)
        mockSSO.__aexit__ = AsyncMock(return_value=False)
        info = MagicMock()
        info.id = "google-oauth-1"
        info.email = "oauthgoogle@example.com"
        mockSSO.verify_and_process = AsyncMock(return_value=info)
        with patch("main.controller.authentication_controller.getGoogleSSO", return_value=mockSSO):
            with TestClient(authApp, raise_server_exceptions=False) as authClient:
                callback = authClient.get(
                    f"/auth/callback?state={quote(resume, safe='')}&code=fake", follow_redirects=False
                )
        assert callback.status_code in (302, 303, 307), callback.text
        assert urlparse(callback.headers["location"]).path in (
            "/oauth/login",
            "/wallet/mcp/oauth/login",
        )
        assert parse_qs(urlparse(callback.headers["location"]).query)["request_id"][0] == requestId
        raw = callback.headers.get("set-cookie", "")
        token = ""
        for part in raw.split(";"):
            if part.strip().startswith("mansa_token="):
                token = part.strip().split("=", 1)[1].strip('"')
        assert token
        httpClient.cookies.set("mansa_token", token)
        resumed = httpClient.get(f"/oauth/login?request_id={requestId}", follow_redirects=False)
        assert resumed.status_code == 302
        assert "code=" in resumed.headers["location"]


def test_http_google_user_session_resumes_login(dbSession, monkeypatch):
    """Passwordless Google-created users resume with their session cookie (no duplicate mint)."""
    from urllib.parse import parse_qs, urlparse

    from main.app.authentication.authentication import AuthenticationManager
    from main.app.authentication.util import createAccessToken

    _use_test_env(monkeypatch, dbSession)
    AuthenticationManager.createUserAccount(
        dbSession, username="guser", email="guser@example.com", googleId="google-xyz"
    )
    user = AuthenticationManager.authenticateGoogleUser(dbSession, "google-xyz")
    assert user is not None
    session = SessionManager.createSession(dbSession, int(user["userId"]), "pytest")
    token = createAccessToken({"userId": str(user["userId"]), "sessionId": session.sessionId})
    with TestClient(_http_app(), raise_server_exceptions=False) as httpClient:
        requestId = _authorize_request_id(httpClient)
        httpClient.cookies.set("mansa_token", token)
        resumed = httpClient.get(f"/oauth/login?request_id={requestId}", follow_redirects=False)
        assert resumed.status_code == 302
        assert "code" in parse_qs(urlparse(resumed.headers["location"]).query)


def test_transport_fallback_resolves_empty_arg(dbSession, monkeypatch):
    """Empty tool arg + transport token set -> resolves to the token's user."""
    from fastapi import HTTPException  # noqa: F401 (asserts raise type below)

    from fastmcp.server.auth import AccessToken as FastAccessToken
    from mcp.server.auth.middleware.auth_context import auth_context_var
    from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser

    from main.controller import wallet_controller as walletController

    _use_test_env(monkeypatch, dbSession)
    userId, sessionId = _seed_user(dbSession, username="transportuser")
    token = createAccessToken({"userId": str(userId), "sessionId": sessionId})
    # Backing store: mcp/server/auth/middleware/auth_context.py:8 auth_context_var.
    transport = FastAccessToken(token=token, client_id=CLIENT_ID, scopes=["wallet"])
    varToken = auth_context_var.set(AuthenticatedUser(transport))
    try:
        claims = walletController.resolveMcpIdentity("", dbSession)
    finally:
        auth_context_var.reset(varToken)
    assert claims["userId"] == str(userId)
    assert claims["sessionId"] == sessionId


def test_empty_arg_no_transport_401(dbSession, monkeypatch):
    """Empty arg + NO transport context -> same 401 as today (no stale leak)."""
    from fastapi import HTTPException

    from main.controller import wallet_controller as walletController

    _use_test_env(monkeypatch, dbSession)
    _seed_user(dbSession)
    for empty in ("", "   "):
        with pytest.raises(HTTPException) as exc:
            walletController.resolveMcpIdentity(empty, dbSession)
        assert exc.value.status_code == 401


def test_tool_arg_wins_over_transport(dbSession, monkeypatch):
    """Arg present + DIFFERENT transport token -> per-tool arg wins (pool precedence)."""
    from fastmcp.server.auth import AccessToken as FastAccessToken
    from mcp.server.auth.middleware.auth_context import auth_context_var
    from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser

    from main.controller import wallet_controller as walletController

    _use_test_env(monkeypatch, dbSession)
    userA, sessionA = _seed_user(dbSession, username="arguser")
    userB, _ = _seed_user(dbSession, username="othertransport")
    tokenA = createAccessToken({"userId": str(userA), "sessionId": sessionA})
    tokenB = createAccessToken({"userId": str(userB), "sessionId": sessionA})
    # Backing store: mcp/server/auth/middleware/auth_context.py:8 auth_context_var.
    transport = FastAccessToken(token=tokenB, client_id=CLIENT_ID, scopes=["wallet"])
    varToken = auth_context_var.set(AuthenticatedUser(transport))
    try:
        claims = walletController.resolveMcpIdentity(f"Bearer {tokenA}", dbSession)
    finally:
        auth_context_var.reset(varToken)
    assert claims["userId"] == str(userA)


def test_http_bearer_only_call_without_tool_arg_200(dbSession, monkeypatch):
    """OpenCode shape: ONLY Authorization Bearer header, NO authorization arg -> 200 owner's data."""
    _use_test_env(monkeypatch, dbSession)
    userId, _ = _seed_user(dbSession)
    wallet = WalletsManager.getMyWallet(dbSession, userId)
    EntriesManager.addEntry(
        dbSession,
        wallet,
        EntryCreate(side="Compra", asset_type="ACOES", ticker="PETR4", date=date(2026, 1, 2), quantity=10, price=10.0),
    )
    with TestClient(_http_app(), raise_server_exceptions=False) as httpClient:
        minted = _basic_token_post(httpClient, _fresh_code(httpClient))
        assert minted.status_code == 200, minted.text
        accessToken = minted.json()["access_token"]
        call = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "wallet_positions", "arguments": {}},
        }
        authed = httpClient.post(
            "/",
            json=call,
            headers={
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {accessToken}",
            },
        )
        assert authed.status_code == 200, authed.text
        assert "PETR4" in authed.text


async def test_dcr_public_client_full_flow(dbSession, monkeypatch):
    """Tiny MCP client: /register -> authorize -> login -> code -> token -> refresh, no secret."""
    provider = _use_test_env(monkeypatch, dbSession)
    userId, _ = _seed_user(dbSession)
    dcrRedirect = "http://127.0.0.1:8099/callback"
    with TestClient(_http_app(), raise_server_exceptions=False) as httpClient:
        registered = httpClient.post(
            "/register",
            json={
                "redirect_uris": [dcrRedirect],
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "scope": "wallet",
                "client_name": "dcr-test",
            },
        )
        assert registered.status_code == 201, registered.text
        dcrClient = registered.json()
        dcrClientId = dcrClient["client_id"]
        assert dcrClient["token_endpoint_auth_method"] == "none"
        assert dcrClient.get("client_secret") is None

        wrongRedirect = httpClient.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": dcrClientId,
                "redirect_uri": "http://localhost:8080/callback",
                "code_challenge": CHALLENGE,
                "code_challenge_method": "S256",
                "state": "dcr-state",
                "scope": "wallet",
            },
            follow_redirects=False,
        )
        assert wrongRedirect.status_code == 400

        authorize = httpClient.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": dcrClientId,
                "redirect_uri": dcrRedirect,
                "code_challenge": CHALLENGE,
                "code_challenge_method": "S256",
                "state": "dcr-state",
                "scope": "wallet",
            },
            follow_redirects=False,
        )
        assert authorize.status_code == 302, authorize.text
        requestId = parse_qs(urlparse(authorize.headers["location"]).query)["request_id"][0]
        login = _login_post(httpClient, requestId)
        assert login.status_code == 302, login.text
        code = parse_qs(urlparse(login.headers["location"]).query)["code"][0]

        minted = httpClient.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": dcrRedirect,
                "client_id": dcrClientId,
                "code_verifier": VERIFIER,
            },
        )
        assert minted.status_code == 200, minted.text
        tokens = minted.json()
        assert tokens["scope"] == "wallet" and tokens["refresh_token"]
        access = await provider.load_access_token(tokens["access_token"])
        assert access is not None and access.subject == str(userId)

        rotated = httpClient.post(
            "/token",
            data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": dcrClientId},
        )
        assert rotated.status_code == 200, rotated.text
        assert rotated.json()["refresh_token"] != tokens["refresh_token"]
