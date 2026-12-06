"""Real RSA/EC signatures with OpenSSL, and OIDC through an HTTPX fake transport."""

import hashlib
import json
import subprocess
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from ibhics.manager.auth import Auth, AuthError
from ibhics.manager.ldap_client import children, decode
from ibhics.manager.sso import SSO, b64, verify_token

NOW = 1800000000
ISSUER = "https://id.example/tenant"
REDIRECT = "https://manager.example/api/v1/auth/sso/callback"


def openssl(*args, input=None):
    return subprocess.run(
        ["openssl", *args], input=input, capture_output=True, timeout=10, check=True
    ).stdout


@pytest.fixture(params=["RS256", "ES256"])
def signing(request, tmp_path):
    algorithm = request.param
    key = tmp_path / "private.pem"
    if algorithm == "RS256":
        openssl(
            "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(key)
        )
        der = openssl("rsa", "-in", str(key), "-RSAPublicKey_out", "-outform", "DER")
        parts = children(decode(der)[1])
        public = {
            "kid": "test",
            "kty": "RSA",
            "n": b64(parts[0][1].lstrip(b"\0")),
            "e": b64(parts[1][1]),
        }
    else:
        openssl(
            "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", str(key)
        )
        der = openssl("pkey", "-in", str(key), "-pubout", "-outform", "DER")
        point = children(decode(der)[1])[1][1][2:]
        public = {
            "kid": "test",
            "kty": "EC",
            "crv": "P-256",
            "x": b64(point[:32]),
            "y": b64(point[32:]),
        }
    public["alg"] = algorithm

    def sign(claims=None, header=None):
        payload = {
            "iss": ISSUER,
            "aud": "manager",
            "iat": NOW,
            "exp": NOW + 600,
            "nonce": "nonce",
            "sub": "stable-subject",
            "preferred_username": "alice@example",
            "groups": ["operators"],
        }
        payload.update(claims or {})
        header = header or {"alg": algorithm, "kid": "test"}
        message = (
            b64(json.dumps(header).encode()) + "." + b64(json.dumps(payload).encode())
        ).encode()
        signature = openssl("dgst", "-sha256", "-sign", str(key), input=message)
        if algorithm == "ES256":
            pair = children(decode(signature)[1])
            signature = b"".join(int.from_bytes(v).to_bytes(32) for _, v in pair)
        return message.decode() + "." + b64(signature)

    return public, sign


def test_signature_and_claim_validation(signing):
    key, sign = signing
    assert verify_token(sign(), [key], ISSUER, "manager", "nonce", NOW)["sub"] == "stable-subject"
    for claims in [
        {"iss": "https://evil.example"},
        {"aud": "other"},
        {"exp": NOW - 121},
        {"iat": NOW + 121},
        {"nonce": "wrong"},
        {"azp": "other"},
        {"aud": ["manager", "other"]},
        {"exp": "tomorrow"},
        {"iat": float("nan")},
        {"nbf": NOW + 121},
        {"sub": ""},
    ]:
        with pytest.raises(AuthError):
            verify_token(sign(claims), [key], ISSUER, "manager", "nonce", NOW)
    with pytest.raises(AuthError, match="algorithm"):
        verify_token(
            sign(header={"alg": "none", "kid": "test"}), [key], ISSUER, "manager", "nonce", NOW
        )
    token = sign()
    with pytest.raises(AuthError, match="signature"):
        verify_token(token[:-10] + "A" * 10, [key], ISSUER, "manager", "nonce", NOW)
    assert verify_token(
        sign({"aud": ["manager", "other"], "azp": "manager"}),
        [key],
        ISSUER,
        "manager",
        "nonce",
        NOW,
    )


def test_pkce_state_nonce_exchange_and_replay(signing, tmp_path):
    key, sign = signing
    observed = []
    authorization = {}

    def handler(request):
        assert request.url.scheme == "https"
        observed.append(request)
        if request.url.path.endswith("openid-configuration"):
            return httpx.Response(
                200,
                json={
                    "issuer": ISSUER,
                    "authorization_endpoint": "https://id.example/authorize",
                    "token_endpoint": "https://id.example/token",
                    "jwks_uri": "https://id.example/jwks",
                },
            )
        if request.url.path == "/token":
            body = parse_qs(request.content.decode())
            assert (
                b64(hashlib.sha256(body["code_verifier"][0].encode()).digest())
                == authorization["code_challenge"][0]
            )
            assert body["redirect_uri"] == [REDIRECT]
            assert request.headers["authorization"].startswith("Basic ")
            return httpx.Response(
                200, json={"id_token": sign({"nonce": authorization["nonce"][0]})}
            )
        return httpx.Response(200, json={"keys": [key]})

    auth = Auth()
    sso = SSO(tmp_path / "sso.json", auth, httpx.MockTransport(handler), clock=lambda: NOW)
    sso.configure(
        {
            "enabled": True,
            "issuer": ISSUER,
            "client_id": "manager",
            "client_secret": "secret",
            "mappings": [{"value": "operators", "role": "operator"}],
        }
    )
    url, browser = sso.start(REDIRECT)
    authorization.update(parse_qs(urlsplit(url).query))
    assert authorization["code_challenge_method"] == ["S256"]
    state = authorization["state"][0]
    with pytest.raises(AuthError, match="state"):
        sso.callback(state, "code", "wrong-browser", REDIRECT)
    profile = sso.callback(state, "code", browser, REDIRECT)
    assert profile["role"] == "operator"
    assert profile["subject"] == ISSUER + "|stable-subject"
    with pytest.raises(AuthError, match="state"):
        sso.callback(state, "code", browser, REDIRECT)
    ticket = sso.defer(profile)
    session = sso.complete(ticket, "")
    assert auth.authenticate(session.token).source == "sso"
    with pytest.raises(AuthError):
        sso.complete(ticket, "")
    assert "secret" not in json.dumps(sso.view()).replace("client_secret", "")
    assert sso.path.stat().st_mode & 0o777 == 0o600
    assert len([r for r in observed if r.url.path.endswith("openid-configuration")]) == 1


def test_nonce_failure_and_expiry(signing):
    key, sign = signing
    token = sign({"nonce": "unexpected"})
    with pytest.raises(AuthError, match="nonce"):
        verify_token(token, [key], ISSUER, "manager", "nonce", NOW)
    sso = SSO(None, Auth(), clock=lambda: NOW)
    sso.pending["expired"] = {"created": NOW - 301}
    with pytest.raises(AuthError, match="state"):
        sso.callback("expired", "code", "browser", REDIRECT)


def test_tls_and_algorithm_restrictions():
    sso = SSO(None, Auth())
    with pytest.raises(ValueError, match="HTTPS"):
        sso.configure({"issuer": "http://id.example"})
    with pytest.raises(AuthError, match="algorithm"):
        verify_token(
            b64(b'{"alg":"none"}') + "." + b64(b"{}") + ".", [], ISSUER, "manager", "nonce", NOW
        )


def test_oidc_api_cookie_and_totp(signing):
    from fastapi.testclient import TestClient

    from ibhics.hypervisor.fake import FakeDriver
    from ibhics.manager import create_app
    from ibhics.manager.identity_api import SSO_BROWSER
    from ibhics.manager.totp import totp

    key, sign = signing
    auth = Auth(clock=lambda: NOW)
    auth.bootstrap("local-password", must_change=False)
    app = create_app(FakeDriver(), auth=auth)
    sso = app.state.sso
    sso.clock = lambda: NOW
    sso.configure(
        {
            "enabled": True,
            "issuer": ISSUER,
            "client_id": "manager",
            "mappings": [{"value": "operators", "role": "operator"}],
        }
    )
    nonce = ""

    def handler(request):
        if request.url.path.endswith("openid-configuration"):
            return httpx.Response(
                200,
                json={
                    "issuer": ISSUER,
                    "authorization_endpoint": "https://id.example/authorize",
                    "token_endpoint": "https://id.example/token",
                    "jwks_uri": "https://id.example/jwks",
                },
            )
        if request.url.path == "/token":
            return httpx.Response(200, json={"id_token": sign({"nonce": nonce})})
        return httpx.Response(200, json={"keys": [key]})

    sso.transport = httpx.MockTransport(handler)
    client = TestClient(app, base_url="https://manager.example", follow_redirects=False)

    def callback():
        nonlocal nonce
        response = client.get("/api/v1/auth/sso/start")
        assert response.status_code == 302
        assert "Secure" in response.headers["set-cookie"]
        assert "HttpOnly" in response.headers["set-cookie"]
        query = parse_qs(urlsplit(response.headers["location"]).query)
        nonce = query["nonce"][0]
        assert client.cookies.get(SSO_BROWSER)
        return client.get(
            "/api/v1/auth/sso/callback", params={"state": query["state"][0], "code": "code"}
        )

    response = callback()
    assert response.status_code == 303
    me = client.get("/api/v1/auth/me").json()
    assert me["source"] == "sso"
    assert any(entry.action == "LOGIN" for entry in auth.audit())
    user = auth.user(me["name"])
    # Fresh, authenticated SSO session permits enrollment without a nonexistent local password.
    response = client.post("/api/v1/auth/2fa/setup", json={"password": ""})
    assert response.status_code == 200
    assert response.json()["secret"]
    user.totp_secret = "JBSWY3DPEHPK3PXP"
    response = callback()
    assert response.headers["location"] == "/login.html?sso=1"
    response = client.post("/api/v1/auth/sso/complete", json={"code": "bad"})
    assert response.status_code == 401
    response = client.post("/api/v1/auth/sso/complete", json={"code": totp(user.totp_secret, NOW)})
    assert response.status_code == 303
    assert client.get("/api/v1/auth/me").json()["name"] == user.name
