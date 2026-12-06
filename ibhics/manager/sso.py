"""OIDC code/PKCE flow and mandatory OpenSSL verification without crypto wheels."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import secrets
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import httpx

from .auth import AuthError
from .directory import PrivateConfig, mapped_role, validate_mappings, validate_types
from .ldap_client import ber, integer


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(value):
    if not isinstance(value, str) or len(value) > 131072:
        raise ValueError("Invalid OIDC encoding")
    return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)


def https_url(value):
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.fragment
    ):
        raise ValueError("OIDC endpoints require HTTPS without embedded credentials")
    return value


def jwk_pem(key, algorithm):
    if key.get("use", "sig") != "sig" or "verify" not in key.get("key_ops", ["verify"]):
        raise ValueError("OIDC key cannot verify signatures")
    if key.get("alg", algorithm) != algorithm:
        raise ValueError("OIDC key algorithm mismatch")
    if algorithm == "RS256" and key.get("kty") == "RSA":
        n, e = int.from_bytes(unb64(key["n"])), int.from_bytes(unb64(key["e"]))
        if not 2048 <= n.bit_length() <= 8192 or not 3 <= e <= 0xFFFFFFFF or e % 2 == 0:
            raise ValueError("OIDC invalid RSA key")
        rsa = ber(0x30, integer(n) + integer(e))
        der = ber(0x30, bytes.fromhex("300d06092a864886f70d0101010500") + ber(3, b"\0" + rsa))
    elif algorithm == "ES256" and key.get("kty") == "EC" and key.get("crv") == "P-256":
        x, y = unb64(key["x"]), unb64(key["y"])
        if len(x) != 32 or len(y) != 32:
            raise ValueError("OIDC invalid EC coordinates")
        der = ber(
            0x30,
            bytes.fromhex("301306072a8648ce3d020106082a8648ce3d030107") + ber(3, b"\0\x04" + x + y),
        )
    else:
        raise ValueError("OIDC unsupported signing key")
    encoded = base64.b64encode(der).decode()
    return (
        "-----BEGIN PUBLIC KEY-----\n"
        + "\n".join(encoded[i : i + 64] for i in range(0, len(encoded), 64))
        + "\n-----END PUBLIC KEY-----\n"
    ).encode()


def verify_signature(message, signature, key, algorithm):
    if algorithm not in ("RS256", "ES256"):
        raise AuthError("SSO unsupported token algorithm")
    try:
        pem = jwk_pem(key, algorithm)
        if algorithm == "ES256":
            if len(signature) != 64:
                return False
            signature = ber(
                0x30,
                integer(int.from_bytes(signature[:32])) + integer(int.from_bytes(signature[32:])),
            )
        with tempfile.TemporaryDirectory(prefix="ibhics-oidc-") as root:
            paths = [Path(root) / name for name in ("key.pem", "message", "signature")]
            for path, data in zip(paths, (pem, message, signature), strict=True):
                path.write_bytes(data)
                path.chmod(0o600)
            result = subprocess.run(
                [
                    "openssl",
                    "dgst",
                    "-sha256",
                    "-verify",
                    str(paths[0]),
                    "-signature",
                    str(paths[2]),
                    str(paths[1]),
                ],
                capture_output=True,
                timeout=10,
                check=False,
            )
            return result.returncode == 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return False


def verify_token(token, keys, issuer, client_id, nonce, now=None):
    now = time.time() if now is None else now
    try:
        header64, payload64, signature64 = token.split(".")
        header, claims = json.loads(unb64(header64)), json.loads(unb64(payload64))
        algorithm = header.get("alg")
        if algorithm not in ("RS256", "ES256") or header.get("crit"):
            raise AuthError("SSO unsupported token algorithm")
        candidates = [k for k in keys if k.get("kid") == header.get("kid")]
        if len(candidates) != 1 or not verify_signature(
            f"{header64}.{payload64}".encode(),
            unb64(signature64),
            candidates[0],
            algorithm,
        ):
            raise AuthError("SSO token signature verification failed")
        if claims.get("iss") != issuer:
            raise AuthError("SSO token issuer mismatch")
        audience = claims.get("aud")
        if isinstance(audience, str):
            audience = [audience]
        if not isinstance(audience, list) or client_id not in audience:
            raise AuthError("SSO token audience mismatch")
        if (len(audience) > 1 or "azp" in claims) and claims.get("azp") != client_id:
            raise AuthError("SSO token authorized party mismatch")
        for name in ("exp", "iat"):
            value = claims.get(name)
            if type(value) not in (int, float) or not math.isfinite(value):
                raise AuthError("SSO token missing valid timestamps; check node clock")
        if claims["exp"] < now - 120 or claims["iat"] > now + 120 or claims["exp"] <= claims["iat"]:
            raise AuthError("SSO token expired or node clock incorrect")
        if "nbf" in claims and (
            type(claims["nbf"]) not in (int, float)
            or not math.isfinite(claims["nbf"])
            or claims["nbf"] > now + 120
        ):
            raise AuthError("SSO token not yet valid; check node clock")
        if not isinstance(claims.get("nonce"), str) or not hmac.compare_digest(
            claims["nonce"],
            nonce,
        ):
            raise AuthError("SSO nonce mismatch")
        if not isinstance(claims.get("sub"), str) or not claims["sub"]:
            raise AuthError("SSO token missing subject")
        return claims
    except (ValueError, KeyError, TypeError, AttributeError):
        raise AuthError("SSO invalid identity token") from None


class SSO(PrivateConfig):
    secret_field = "client_secret"
    defaults = {
        "enabled": False,
        "name": "Sign in with Microsoft",
        "issuer": "",
        "client_id": "",
        "client_secret": "",
        "scopes": "openid profile email",
        "role_claim": "groups",
        "mappings": [],
        "username_claim": "preferred_username",
    }

    def __init__(self, path, auth, transport=None, clock=time.time):
        super().__init__(path, auth)
        self.transport, self.clock = transport, clock
        self.pending = {}
        self.completions = {}
        self.discovery_cache = {}

    def configure(self, changes):
        result = super().configure(changes)
        with self.lock:
            self.pending.clear()
            self.completions.clear()
            self.discovery_cache.clear()
        return result

    def validate(self, data):
        validate_types(data, self.defaults)
        if data["issuer"]:
            parsed = urlsplit(https_url(data["issuer"]))
            if parsed.query:
                raise ValueError("OIDC issuer cannot have a query")
        if "openid" not in data["scopes"].split():
            raise ValueError("OIDC scopes must include openid")
        if not data["role_claim"] or not data["username_claim"]:
            raise ValueError("OIDC role and username claims are required")
        validate_mappings(data["mappings"], "value", self.auth)
        if data["enabled"] and not all(data[k] for k in ("issuer", "client_id", "name")):
            raise ValueError("OIDC needs issuer, client ID and button name")

    def _request(self, method, url, **kwargs):
        https_url(url)
        try:
            with httpx.Client(
                timeout=10,
                verify=True,
                follow_redirects=False,
                trust_env=False,
                transport=self.transport,
            ) as client:
                response = client.request(method, url, **kwargs)
                response.raise_for_status()
                if len(response.content) > 1024 * 1024:
                    raise ValueError("OIDC response too large")
                return response.json()
        except (httpx.HTTPError, ValueError):
            raise AuthError("SSO provider connection or response failed") from None

    def discovery(self, data):
        issuer = data["issuer"]
        with self.lock:
            cached = self.discovery_cache.get(issuer)
            if cached and self.clock() - cached[0] < 3600:
                return cached[1]
        doc = self._request("GET", issuer.rstrip("/") + "/.well-known/openid-configuration")
        if not isinstance(doc, dict) or doc.get("issuer") != issuer:
            raise AuthError("SSO discovery issuer mismatch")
        for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            https_url(doc.get(key, ""))
        if "S256" not in doc.get("code_challenge_methods_supported", ["S256"]):
            raise AuthError("SSO provider does not support PKCE S256")
        with self.lock:
            self.discovery_cache[issuer] = (self.clock(), doc)
        return doc

    def _prune(self):
        now = self.clock()
        for table in (self.pending, self.completions):
            for key in [k for k, v in table.items() if now - v["created"] > 300]:
                del table[key]

    def start(self, redirect_uri):
        data = self.snapshot()
        if not data["enabled"]:
            raise AuthError("SSO sign-in is disabled")
        https_url(redirect_uri)
        doc = self.discovery(data)
        state, nonce, verifier, browser = [secrets.token_urlsafe(32) for _ in range(4)]
        with self.lock:
            self._prune()
            if len(self.pending) >= 1000:
                raise AuthError("SSO too many pending sign-ins; try again later")
            self.pending[state] = {
                "created": self.clock(),
                "nonce": nonce,
                "verifier": verifier,
                "browser": browser,
                "redirect_uri": redirect_uri,
                "config": data,
            }
        query = urlencode(
            {
                "response_type": "code",
                "client_id": data["client_id"],
                "redirect_uri": redirect_uri,
                "scope": data["scopes"],
                "state": state,
                "nonce": nonce,
                "code_challenge": b64(hashlib.sha256(verifier.encode()).digest()),
                "code_challenge_method": "S256",
            }
        )
        separator = "&" if "?" in doc["authorization_endpoint"] else "?"
        return doc["authorization_endpoint"] + separator + query, browser

    def callback(self, state, code, browser, redirect_uri):
        with self.lock:
            self._prune()
            pending = self.pending.get(state)
            if not pending or not browser or not hmac.compare_digest(browser, pending["browser"]):
                raise AuthError("SSO state mismatch or expired")
            del self.pending[state]  # one use, including failed exchanges
        data = pending["config"]
        if data != self.snapshot() or pending["redirect_uri"] != redirect_uri or not code:
            raise AuthError("SSO state configuration mismatch")
        doc = self.discovery(data)
        body = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": data["client_id"],
            "code_verifier": pending["verifier"],
        }
        kwargs = {}
        if data["client_secret"]:
            methods = doc.get("token_endpoint_auth_methods_supported", ["client_secret_basic"])
            if "client_secret_basic" in methods:
                # OAuth HTTP Basic encodes each component as application/x-www-form-urlencoded.
                from urllib.parse import quote_plus

                credentials = (
                    quote_plus(data["client_id"]) + ":" + quote_plus(data["client_secret"])
                )
                kwargs["headers"] = {
                    "Authorization": "Basic " + base64.b64encode(credentials.encode()).decode()
                }
            elif "client_secret_post" in methods:
                body["client_secret"] = data["client_secret"]
            else:
                raise AuthError("SSO unsupported client authentication method")
        tokens = self._request("POST", doc["token_endpoint"], data=body, **kwargs)
        jwks = self._request("GET", doc["jwks_uri"])
        try:
            claims = verify_token(
                tokens["id_token"],
                jwks["keys"],
                data["issuer"],
                data["client_id"],
                pending["nonce"],
                self.clock(),
            )
            values = claims.get(data["role_claim"], [])
            if isinstance(values, str):
                values = [values]
            if not isinstance(values, list):
                raise AuthError("SSO invalid role claim")
            role = mapped_role(values, data["mappings"], "value", self.auth)
            username = claims.get(data["username_claim"])
            if not isinstance(username, str) or not username:
                raise AuthError("SSO username claim missing")
            return {
                "subject": data["issuer"] + "|" + claims["sub"],
                "username": username,
                "role": role,
            }
        except (KeyError, TypeError):
            raise AuthError("SSO invalid token response") from None

    def defer(self, profile):
        with self.lock:
            self._prune()
            if len(self.completions) >= 1000:
                raise AuthError("SSO too many pending sign-ins")
            ticket = secrets.token_urlsafe(32)
            self.completions[ticket] = {
                "created": self.clock(),
                "profile": profile,
                "config": self.snapshot(),
            }
            return ticket

    def complete(self, ticket, code):
        with self.lock:
            self._prune()
            pending = self.completions.get(ticket)
            if not pending or pending["config"] != self.snapshot():
                raise AuthError("SSO state expired; sign in again")
            profile = pending["profile"]
            session = self.auth.login(
                "sso:" + profile["subject"], "", code, identity=("sso", lambda: profile)
            )
            del self.completions[ticket]
            return session
