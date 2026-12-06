"""Directory role mapping, local isolation, persistence and shared TOTP enforcement."""

import json
import threading

import pytest
from fastapi.testclient import TestClient

from ibhics.hypervisor.fake import FakeDriver
from ibhics.manager import create_app
from ibhics.manager.auth import Auth, AuthError, Forbidden
from ibhics.manager.directory import Directory
from ibhics.manager.identity_api import directory_login
from ibhics.manager.ldap_client import LDAPError, LDAPUnavailable
from ibhics.manager.schemas import LoginRequest
from ibhics.manager.totp import totp

NOW = 1800000000


class FakeLDAP:
    groups = ["CN=Ops,DC=example"]
    urls = []
    filters = []

    def __init__(self, url, ca, insecure):
        self.urls.append(url)
        self.url = url

    def __enter__(self):
        if self.url == "ldaps://dead":
            raise LDAPUnavailable("LDAP connection unavailable")
        return self

    def __exit__(self, *args):
        pass

    def bind(self, dn, password):
        if password not in ("service-secret", "user-password"):
            raise LDAPError("LDAP bind rejected")

    def search(self, base, expression, attributes):
        self.filters.append(expression)
        if "1.2.840" in expression:
            return [{"dn": ["CN=Nested,DC=example"]}]
        return [{"dn": ["uid=alice,dc=example"], "memberof": list(self.groups)}]


@pytest.fixture
def setup(tmp_path):
    auth = Auth(tmp_path / "users.json", clock=lambda: NOW)
    auth.bootstrap("local-password", must_change=False)
    directory = Directory(tmp_path / "directory.json", auth, FakeLDAP)
    directory.configure(
        {
            "enabled": True,
            "urls": ["ldaps://dead", "ldaps://ok"],
            "base_dn": "dc=example",
            "bind_dn": "cn=service",
            "bind_password": "service-secret",
            "group_mappings": [{"group_dn": "cn=ops,dc=example", "role": "operator"}],
        }
    )
    return auth, directory


def login(auth, directory, password="user-password", **kwargs):
    return directory_login(
        auth, directory, LoginRequest(username="alice", password=password, **kwargs)
    )


def test_failover_mapping_and_sync(setup):
    auth, directory = setup
    session = login(auth, directory)
    user = auth.authenticate(session.token)
    assert user.source == "ldap" and user.password_hash == "" and user.role == "operator"
    assert user.name.startswith("ldap:")
    directory.configure({"group_mappings": [{"group_dn": "cn=ops,dc=example", "role": "viewer"}]})
    assert auth.authenticate(login(auth, directory).token).role == "viewer"
    with pytest.raises(AuthError):
        auth.authenticate(session.token)
    restored = Auth(auth._state_path)
    restored.load()
    assert restored.user(user.name).source == "ldap"
    assert restored.user(user.name).password_hash == ""


def test_unmapped_and_invalid_password_denied(setup):
    auth, directory = setup
    directory.configure({"group_mappings": []})
    with pytest.raises(AuthError, match="mapped"):
        login(auth, directory)
    assert len(auth.users()) == 1
    directory.configure({"group_mappings": [{"group_dn": "CN=Ops,DC=example", "role": "viewer"}]})
    with pytest.raises(AuthError):
        login(auth, directory, "")
    with pytest.raises(AuthError):
        login(auth, directory, "wrong")


def test_nested_custom_mapping(setup):
    auth, directory = setup
    auth.define_role("custom", ["vms"])
    directory.configure(
        {
            "nested_groups": True,
            "group_mappings": [{"group_dn": "CN=Nested,DC=example", "role": "custom"}],
        }
    )
    assert auth.authenticate(login(auth, directory).token).permissions == ["vms"]


def test_break_glass_and_provider_selection(setup):
    auth, directory = setup
    directory.configure({"urls": ["ldaps://dead"]})
    local = LoginRequest(username="admin", password="local-password")
    assert auth.authenticate(directory_login(auth, directory, local).token).name == "admin"
    with pytest.raises(AuthError):
        directory_login(auth, directory, LoginRequest(username="admin", password="wrong"))
    assert not any(u.source != "local" for u in auth.users())
    with pytest.raises(AuthError):
        login(auth, directory, provider="local")


def test_directory_io_does_not_block_local_admin(setup):
    auth, _ = setup
    entered, release = threading.Event(), threading.Event()
    errors = []

    def resolve():
        entered.set()
        release.wait(3)
        raise AuthError("LDAP unavailable")

    def worker():
        try:
            auth.login("ldap:slow", "", identity=("ldap", resolve))
        except AuthError as exc:
            errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert entered.wait(1)
        assert auth.login("admin", "local-password")
    finally:
        release.set()
        thread.join(3)
    assert errors


def test_external_totp_and_lockout(setup):
    auth, directory = setup
    user = auth.authenticate(login(auth, directory).token)
    user.totp_secret = "JBSWY3DPEHPK3PXP"
    with pytest.raises(AuthError, match="authentication code"):
        login(auth, directory)
    assert auth.authenticate(login(auth, directory, code=totp(user.totp_secret, NOW)).token) == user
    for _ in range(5):
        with pytest.raises(AuthError):
            login(auth, directory, "wrong")
    with pytest.raises(AuthError, match="too many"):
        login(auth, directory)


def test_config_and_api_secrets(setup):
    auth, directory = setup
    assert directory.view()["bind_password"] == "set"
    assert directory.path.stat().st_mode & 0o777 == 0o600
    assert "service-secret" not in json.dumps(directory.view())
    directory.configure({"bind_password": "set"})
    assert directory.snapshot()["bind_password"] == "service-secret"
    client = TestClient(create_app(FakeDriver(), auth=auth))
    app_directory = client.app.state.directory
    app_directory.configure(directory.snapshot())
    response = client.get("/api/v1/settings/directory")
    assert response.status_code == 401
    client.post("/api/v1/auth/login", json={"username": "admin", "password": "local-password"})
    response = client.get("/api/v1/settings/directory")
    assert response.status_code == 200
    assert "service-secret" not in response.text
    assert client.get("/api/v1/auth/providers").json()["directory"]
    assert client.get("/api/v1/settings/sso").json()["client_secret"] == ""
    auth.add_user("viewer", "viewer", "viewer-password")
    auth.user("viewer").must_change_password = False
    client.post("/api/v1/auth/login", json={"username": "viewer", "password": "viewer-password"})
    assert client.get("/api/v1/settings/directory").status_code == 403
    assert client.put("/api/v1/settings/sso", json={"enabled": True}).status_code == 403


def test_external_password_cannot_be_set(setup):
    auth, directory = setup
    user = auth.authenticate(login(auth, directory).token)
    with pytest.raises(ValueError, match="external passwords"):
        auth.update_user(user.name, password="local-new-password")
    with pytest.raises(Forbidden):
        auth.setup_2fa(user.name, "anything")
