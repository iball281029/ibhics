"""Directory and OIDC routes using the manager's existing authorization/session policy."""

import asyncio
import hashlib

from fastapi import Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from .auth import AuthError, Forbidden
from .directory import Directory
from .settings_api import limited_json_body
from .sso import SSO

SSO_BROWSER = "ibhics_oidc_browser"
SSO_TICKET = "ibhics_oidc_ticket"


class TestCredentials(BaseModel):
    username: str = Field(max_length=256)
    password: str = Field(max_length=4096, repr=False)


class CompleteCode(BaseModel):
    code: str = Field(default="", max_length=64, repr=False)


def initialize(app, settings, auth):
    path = settings.path
    directory = Directory(path.with_name("directory.json") if path else None, auth)
    sso = SSO(path.with_name("sso.json") if path else None, auth)
    app.state.directory, app.state.sso = directory, sso
    if auth:

        def reauth(user, password):
            profile = directory.identity(user.external_username, password)
            return profile["subject"] == user.subject

        auth.external_reauth = reauth
    return directory, sso


def directory_login(auth, directory, body):
    try:
        local = auth.user(body.username)
    except LookupError:
        local = None
    use_directory = body.provider == "directory" or (
        body.provider is None and local is None and directory.snapshot()["enabled"]
    )
    if use_directory:
        # All directory spellings use one case-insensitive failure bucket.
        return auth.login(
            "ldap:" + body.username.casefold(),
            "",
            body.code,
            identity=("ldap", lambda: directory.identity(body.username, body.password)),
        )
    return auth.login(body.username, body.password, body.code)


def install(api, public, auth, directory, sso, session_cookie):
    def admin(request):
        user = getattr(request.state, "user", None)
        if not auth or not user or user.role != "admin":
            raise Forbidden("this needs the admin role")

    @api.get("/settings/directory")
    def directory_view(request: Request, response: Response):
        admin(request)
        response.headers["Cache-Control"] = "no-store"
        return directory.view()

    @api.put("/settings/directory")
    async def directory_save(request: Request):
        admin(request)
        body = await limited_json_body(request, 131072)
        return await asyncio.to_thread(directory.configure, body)

    @api.post("/settings/directory/test")
    def directory_test(body: TestCredentials, request: Request):
        admin(request)
        return directory.test(body.username, body.password)

    @api.get("/settings/sso")
    def sso_view(request: Request, response: Response):
        admin(request)
        response.headers["Cache-Control"] = "no-store"
        return {**sso.view(), "redirect_uri": redirect_uri(request)}

    @api.put("/settings/sso")
    async def sso_save(request: Request):
        admin(request)
        return sso.configure(await limited_json_body(request, 131072))

    @public.get("/auth/providers")
    def providers(response: Response):
        response.headers["Cache-Control"] = "no-store"
        config = sso.snapshot()
        return {
            "directory": bool(auth and directory.snapshot()["enabled"]),
            "sso": [{"name": config["name"], "url": "/api/v1/auth/sso/start"}]
            if auth and config["enabled"]
            else [],
        }

    def redirect_uri(request):
        return str(request.url.replace(scheme="https", path="/api/v1/auth/sso/callback", query=""))

    @public.get("/auth/sso/start")
    def start(request: Request):
        if not auth:
            raise AuthError("sign-in is not enabled on this manager")
        url, browser = sso.start(redirect_uri(request))
        response = RedirectResponse(url, status_code=302)
        response.headers["Cache-Control"] = "no-store"
        response.set_cookie(
            SSO_BROWSER,
            browser,
            max_age=300,
            httponly=True,
            secure=True,
            samesite="lax",
            path="/api/v1/auth/sso",
        )
        return response

    def record(request, name, success):
        address = request.client.host if request.client else ""
        auth.record(
            name, "LOGIN", "SSO ok" if success else "SSO failed", 200 if success else 401, address
        )

    def session_response(session):
        response = RedirectResponse("/", status_code=303)
        response.headers["Cache-Control"] = "no-store"
        response.set_cookie(
            session_cookie, session.token, httponly=True, secure=True, samesite="strict", path="/"
        )
        response.delete_cookie(SSO_BROWSER, path="/api/v1/auth/sso")
        response.delete_cookie(SSO_TICKET, path="/api/v1/auth/sso")
        return response

    @public.get("/auth/sso/callback")
    def callback(request: Request, state: str = "", code: str = ""):
        if not auth:
            raise AuthError("sign-in is not enabled on this manager")
        profile = None

        def resolve():
            nonlocal profile
            profile = sso.callback(
                state, code, request.cookies.get(SSO_BROWSER, ""), redirect_uri(request)
            )
            return profile

        address = request.client.host if request.client else ""
        # Invalid state/token attempts and TOTP challenges are bounded by the same Auth lockout.
        bucket = "oidc-callback:" + hashlib.sha256(address.encode()).hexdigest()
        try:
            session = auth.login(bucket, "", identity=("sso", resolve))
        except AuthError as exc:
            record(request, "-", False)
            if profile and "authentication code" in str(exc):
                ticket = sso.defer(profile)
                response = RedirectResponse("/login.html?sso=1", status_code=303)
                response.headers["Cache-Control"] = "no-store"
                response.set_cookie(
                    SSO_TICKET,
                    ticket,
                    max_age=300,
                    httponly=True,
                    secure=True,
                    samesite="strict",
                    path="/api/v1/auth/sso",
                )
                return response
            raise
        record(request, session.user, True)
        return session_response(session)

    @public.post("/auth/sso/complete")
    def complete(body: CompleteCode, request: Request):
        if not auth:
            raise AuthError("sign-in is not enabled on this manager")
        try:
            session = sso.complete(request.cookies.get(SSO_TICKET, ""), body.code)
        except AuthError:
            record(request, "-", False)
            raise
        record(request, session.user, True)
        return session_response(session)
