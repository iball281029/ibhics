"""Manager orchestration of migration certificates on fake nodes."""

from threading import Event
from types import SimpleNamespace as NS

import pytest

from ibhics.cluster.migration_pki import PKIError
from ibhics.manager import migration_tls as mt

_WAIT_READY = mt.MigrationTLS._wait_ready


@pytest.fixture(autouse=True)
def activation_wait(monkeypatch):
    monkeypatch.setattr(mt.MigrationTLS, "_wait_ready", lambda self, member, instance=None: None)


class FakePKI:
    def __init__(self, has_ca=True):
        self._ca, self.calls = has_ca, []

    def has_ca(self):
        return self._ca

    def ca_cert(self):
        return "CA"

    def sign(self, csr, name, address, purpose):
        self.calls.append(("sign", name, address, purpose))
        return f"cert:{name}:{purpose}"

    def prepare(self, name):
        self.calls.append(("prepare", name))
        return {"control": "csr", "migration": "csr"}

    def install(self, name, address, ca, certs, peers):
        self.calls.append(("install", name, address, tuple(peers)))
        return {"backup": "/root/b"}

    def set_peers(self, peers):
        self.calls.append(("peers", tuple(peers)))
        return peers

    def status(self):
        return {"has_ca": self._ca, "control": {"renew": False} if self._ca else None}


class Remote:
    def __init__(self, name, address, log):
        self.name, self.log, self.address = name, log, address
        self.fail = None

    def request(self, method, path, json=None, timeout=None):
        self.log.append((self.name, method, path, json))
        if self.fail and path.endswith(self.fail):
            return NS(status_code=422, content=b"x", json=lambda: {"detail": "boom"}, text="")
        body = {"/prepare": {"control": "c", "migration": "m"}, "/install": {"backup": "b"}}
        return NS(status_code=200, content=b"{}", json=lambda: body.get(path[14:], {}))


def cluster(*remote_names):
    log = []
    local = NS(name="n1", role="compute", local=True, address=None, client=None)
    members = [local]
    for i, n in enumerate(remote_names, start=2):
        members.append(
            NS(
                name=n,
                role="compute",
                local=False,
                address=f"http://10.0.0.{i}:8007",
                client=Remote(n, f"10.0.0.{i}", log),
            )
        )
    members.append(
        NS(name="w", role="witness", local=False, address="http://10.0.0.9:8007", client=None)
    )
    return NS(members=lambda: members, is_healthy=lambda m: True), members, log


def test_enroll_signs_with_recorded_address_and_updates_every_compute():
    c, members, log = cluster("n2", "n3")
    pki, activated = FakePKI(), []
    tls = mt.MigrationTLS(c, "10.0.0.1", pki=pki, activate=lambda: activated.append("n1"))
    result = tls.enroll("n3")
    assert result["peers"] == ["n1", "n2", "n3"]
    assert ("sign", "n3", "10.0.0.3", "control") in pki.calls
    install = next(e for e in log if e[2] == "/migration-tls/install")
    assert install[0] == "n3" and install[3]["certs"] == {
        "control": "cert:n3:control",
        "migration": "cert:n3:migration",
    }
    assert ("n2", "POST", "/migration-tls/peers", {"peers": ["n1", "n2", "n3"]}) in log
    assert ("peers", ("n1", "n2", "n3")) in pki.calls  # the local node too
    activations = [e[0] for e in log if e[2] == "/migration-tls/activate"]
    assert sorted(activations) == ["n2", "n3"] and activated == ["n1"]
    assert tls.status()["events"][-1]["ok"] is True


def test_enroll_local_node_uses_local_address():
    c, _, _ = cluster("n2")
    pki = FakePKI()
    mt.MigrationTLS(c, "10.0.0.1", pki=pki, activate=lambda: None).enroll("n1")
    assert ("install", "n1", "10.0.0.1", ("n1", "n2")) in pki.calls


def test_enroll_failure_is_recorded_and_nothing_activated():
    c, members, log = cluster("n2")
    members[1].client.fail = "/install"
    tls = mt.MigrationTLS(c, "10.0.0.1", pki=FakePKI(), activate=lambda: log.append("local"))
    with pytest.raises(PKIError, match="boom"):
        tls.enroll("n2")
    assert not any(e == "local" or e[2] == "/migration-tls/activate" for e in log)
    event = tls.status()["events"][-1]
    assert event["ok"] is False and "boom" in event["error"]


def test_revoke_leaves_only_remaining_computes():
    c, members, log = cluster("n2")
    pki = FakePKI()
    del members[1]  # n3 already removed from the cluster
    tls = mt.MigrationTLS(c, "10.0.0.1", pki=pki, activate=lambda: None)
    assert tls.revoke("n3") == ["n1"]
    assert ("peers", ("n1",)) in pki.calls


def test_disabled_without_ca():
    c, _, _ = cluster("n2")
    tls = mt.MigrationTLS(c, "10.0.0.1", pki=FakePKI(has_ca=False), activate=lambda: None)
    assert not tls.enabled
    with pytest.raises(PKIError, match="no migration CA"):
        tls.enroll("n2")


def test_agent_exposes_certificate_steps():
    from fastapi.testclient import TestClient

    from ibhics.agent.app import create_agent_app
    from ibhics.cluster import NodeRole
    from ibhics.hypervisor.fake import FakeDriver

    pki = FakePKI()
    app = create_agent_app("n2", NodeRole.COMPUTE, "t", FakeDriver(), migration_pki=pki)
    client = TestClient(app)
    h = {"X-Ibhics-Token": "t"}
    assert client.post("/agent/v1/migration-tls/prepare", json={"name": "n2"}, headers=h).json()
    body = {
        "name": "n2",
        "address": "10.0.0.2",
        "ca": "CA",
        "certs": {"control": "a", "migration": "b"},
        "peers": ["n1", "n2"],
    }
    assert client.post("/agent/v1/migration-tls/install", json=body, headers=h).status_code == 200
    resp = client.post("/agent/v1/migration-tls/peers", json={"peers": "n1"}, headers=h)
    assert resp.status_code == 422
    assert client.get("/agent/v1/migration-tls").status_code == 401  # token required
    assert ("install", "n2", "10.0.0.2", ("n1", "n2")) in pki.calls
    plain = TestClient(create_agent_app("n2", NodeRole.COMPUTE, "t", FakeDriver()))
    assert plain.get("/agent/v1/migration-tls", headers=h).status_code == 404


def signer_node(monkeypatch, members, name, ca="CA", fail=False):
    original = mt._RemoteNode._call

    def call(self, method, path, body=None):
        if self._client is next(m.client for m in members if m.name == name):
            if path == "":
                return {"has_ca": True, "control": {"renew": False}}
            if path == "/ca":
                return {"ca": ca}
            if path == "/sign":
                if fail:
                    raise PKIError("signer disconnected")
                return {"cert": f"remote:{body['purpose']}"}
        return original(self, method, path, body)

    monkeypatch.setattr(mt._RemoteNode, "_call", call)


def test_remote_signer_enrolls_without_local_ca(monkeypatch):
    c, members, log = cluster("n2", "n3")
    signer_node(monkeypatch, members, "n2")
    pki = FakePKI(has_ca=False)
    tls = mt.MigrationTLS(c, "10.0.0.1", pki=pki)
    assert tls.enabled
    tls.enroll("n3", activate=False)
    install = next(e for e in log if e[2] == "/migration-tls/install")
    assert install[3]["ca"] == "CA"
    assert install[3]["certs"] == {"control": "remote:control", "migration": "remote:migration"}
    assert not any(call[0] == "sign" for call in pki.calls)


def test_multiple_different_cas_refused_before_preparing(monkeypatch):
    c, members, log = cluster("n2", "n3")
    signer_node(monkeypatch, members, "n2", ca="OTHER CA")
    tls = mt.MigrationTLS(c, "10.0.0.1", pki=FakePKI())
    with pytest.raises(PKIError, match="different migration CAs"):
        tls.enroll("n3", activate=False)
    assert not any(e[2].endswith(("/prepare", "/install", "/activate")) for e in log)
    assert "different migration CAs" in tls.status()["error"]


def test_old_agent_is_not_signer_and_known_tls_stays_enabled():
    c, _, _ = cluster("old-agent")
    tls = mt.MigrationTLS(c, "10.0.0.1", pki=FakePKI(False), tls_known=True)
    assert tls.enabled
    with pytest.raises(PKIError, match="original CA node"):
        tls.enroll("old-agent", activate=False)


def test_unreachable_known_signer_names_owner(monkeypatch):
    c, members, _ = cluster("n2")
    signer_node(monkeypatch, members, "n2")
    tls = mt.MigrationTLS(c, "10.0.0.1", pki=FakePKI(False))
    assert tls.enabled
    c.is_healthy = lambda _: False
    with pytest.raises(PKIError, match="start CA node.*n2"):
        tls.enroll("n2", activate=False)


def test_fallback_when_one_signer_disappears(monkeypatch):
    c, members, log = cluster("n2", "n3", "n4")
    signer_node(monkeypatch, members, "n2", fail=True)
    signer_node(monkeypatch, members, "n3")
    tls = mt.MigrationTLS(c, "10.0.0.1", pki=FakePKI(False))
    tls.enroll("n4", activate=False)
    assert any(e[2] == "/migration-tls/install" for e in log)


def test_activation_new_node_first_local_last_and_waits(monkeypatch):
    c, members, log = cluster("n2", "n3")
    calls = []
    monkeypatch.setattr(mt._RemoteNode, "activate", lambda self: calls.append(self._client.name))
    monkeypatch.setattr(
        mt.MigrationTLS,
        "_wait_ready",
        lambda self, member, instance=None: calls.append(f"ready:{member.name}"),
    )
    tls = mt.MigrationTLS(c, "10.0.0.1", pki=FakePKI(), activate=lambda: calls.append("n1"))
    tls.enroll("n3")
    assert calls == ["n3", "ready:n3", "n2", "ready:n2", "n1"]


def test_activation_timeout_stops_before_next_node(monkeypatch):
    c, _, log = cluster("n2", "n3")

    def timeout(self, member, instance=None):
        raise PKIError(f"{member.name} did not return healthy")

    monkeypatch.setattr(mt.MigrationTLS, "_wait_ready", timeout)
    tls = mt.MigrationTLS(c, "10.0.0.1", pki=FakePKI(), activate=lambda: log.append("local"))
    with pytest.raises(PKIError, match="n3 did not return healthy"):
        tls.enroll("n3")
    assert [e[0] for e in log if e[2] == "/migration-tls/activate"] == ["n3"]
    assert any(e["action"] == "activate" and not e["ok"] for e in tls.events)


def test_wait_ready_requires_restart_then_health(monkeypatch):
    c, members, _ = cluster("n2")
    replies = iter([{"name": "n2"}, RuntimeError("offline"), {"name": "n2"}])

    def health():
        result = next(replies)
        if isinstance(result, Exception):
            raise result
        return result

    members[1].client.health = health
    tls = mt.MigrationTLS(c, "10.0.0.1", pki=FakePKI(), poll_interval=0)
    _WAIT_READY(tls, members[1])
    assert next(replies, None) is None


def test_wait_ready_detects_fast_restart_from_instance(monkeypatch):
    c, members, _ = cluster("n2")
    members[1].client.health = lambda: {"name": "n2"}
    instances = iter(["before", "after"])

    def status(self):
        self.instance = next(instances)
        return {}

    monkeypatch.setattr(mt._RemoteNode, "status", status)
    tls = mt.MigrationTLS(c, "10.0.0.1", pki=FakePKI(), poll_interval=0)
    _WAIT_READY(tls, members[1], "before")
    assert next(instances, None) is None


def test_wait_ready_times_out_on_unchanged_healthy_agent():
    c, members, _ = cluster("n2")
    members[1].client.health = lambda: {"name": "n2"}
    tls = mt.MigrationTLS(c, "10.0.0.1", pki=FakePKI(), activation_timeout=0.001, poll_interval=0)
    with pytest.raises(PKIError, match="n2 did not return healthy"):
        _WAIT_READY(tls, members[1])


def test_join_enrollment_reports_warning_and_later_success_does_not_repeat(monkeypatch):
    import threading

    c, _, _ = cluster("n2")
    tls = mt.MigrationTLS(c, "10.0.0.1", pki=FakePKI(False), tls_known=True)
    events, done = [], threading.Event()
    tls.event = lambda *args: (events.append(args), done.set())
    tls.enroll_background("n2")
    assert done.wait(2)
    assert events[0][0] == "node.migration_cert_missing"
    assert "original CA node" in events[0][1]
    tls._pki._ca = True
    original = tls.enroll

    def enroll(name):
        original(name, activate=False)
        done.set()

    monkeypatch.setattr(tls, "enroll", enroll)
    done.clear()
    tls.enroll_background("n2")
    assert done.wait(2)
    assert len(events) == 1


@pytest.fixture
def manager_tls(tmp_path):
    from fastapi.testclient import TestClient

    from ibhics.cluster import Cluster
    from ibhics.hypervisor.fake import FakeDriver
    from ibhics.manager.app import create_app
    from ibhics.manager.auth import Auth

    c = Cluster.standalone("n1", FakeDriver())
    tls = mt.MigrationTLS(c, "10.0.0.1", pki=FakePKI(), activate=lambda: None)
    auth = Auth(tmp_path / "users.json")
    password = "Migration-password-42"
    auth.bootstrap(password, must_change=False)
    app = create_app(c, auth=auth, migration_tls=tls)
    client = TestClient(app)
    client.post("/api/v1/auth/login", json={"username": "admin", "password": password})
    return client, tls, auth, password


def test_enroll_api_returns_202_before_work_finishes_and_rejects_duplicate(
    manager_tls, monkeypatch
):
    client, tls, *_ = manager_tls
    started, release = Event(), Event()

    def enroll(name, activate):
        started.set()
        assert release.wait(5)
        return {"node": name}

    monkeypatch.setattr(tls, "_enroll", enroll)
    path = "/api/v1/cluster/migration-tls/nodes/n1/enroll"
    try:
        response = client.post(path, json={})
        assert response.status_code == 202, response.text
        assert response.json() == {"node": "n1", "status": "accepted"}
        assert started.wait(2)
        response = client.post(path)
        assert response.status_code == 409
        assert "already in progress" in response.json()["detail"]
    finally:
        release.set()
        assert tls._lock.acquire(timeout=2)
        tls._lock.release()
    assert tls.events[-1]["ok"]


def test_enroll_api_validates_node_and_signer_synchronously(manager_tls):
    client, tls, *_ = manager_tls
    base = "/api/v1/cluster/migration-tls/nodes"
    response = client.post(f"{base}/missing/enroll")
    assert response.status_code == 422
    assert "no compute node" in response.json()["detail"]
    tls._pki._ca = False
    response = client.post(f"{base}/n1/enroll")
    assert response.status_code == 422
    assert "original CA node" in response.json()["detail"]
    assert not tls._pki.calls and not tls._lock.locked()


def test_enroll_background_failure_is_recorded_and_can_retry(manager_tls, monkeypatch):
    client, tls, *_ = manager_tls
    notified = Event()
    original_event = tls.event

    def event(*args):
        original_event(*args)
        notified.set()

    def fail(name, activate):
        raise PKIError("install failed")

    monkeypatch.setattr(tls, "event", event)
    monkeypatch.setattr(tls, "_enroll", fail)
    path = "/api/v1/cluster/migration-tls/nodes/n1/enroll"
    assert client.post(path).status_code == 202
    assert notified.wait(2)
    assert tls._lock.acquire(timeout=2)
    tls._lock.release()
    assert tls.events[-1]["action"] == "enroll"
    assert not tls.events[-1]["ok"] and "install failed" in tls.events[-1]["error"]
    notification = client.get("/api/v1/notifications").json()["events"][0]
    assert notification["event_id"] == "node.migration_cert_missing"
    assert "press Fix it" in notification["message"]
    monkeypatch.setattr(tls, "_enroll", lambda name, activate: {"node": name})
    assert client.post(path).status_code == 202
    assert tls._lock.acquire(timeout=2)
    tls._lock.release()
    assert tls.events[-1]["ok"]


@pytest.mark.parametrize("role", ["viewer", "operator", "cluster-admin"])
def test_enroll_and_renew_require_admin(manager_tls, role):
    client, tls, auth, password = manager_tls
    if role == "cluster-admin":
        auth.define_role(role, ["cluster"])
    auth.add_user(role, role, password)
    auth.user(role).must_change_password = False
    client.post("/api/v1/auth/login", json={"username": role, "password": password})
    for path in ("nodes/n1/enroll", "renew"):
        assert client.post(f"/api/v1/cluster/migration-tls/{path}").status_code == 403
    assert not tls._pki.calls


def test_remove_node_returns_before_revoke_activation_and_records_failure(tmp_path, monkeypatch):
    import test_cluster
    from fastapi.testclient import TestClient

    from ibhics.manager.app import create_app

    old_client, c, *_ = test_cluster.env.__wrapped__(tmp_path)
    test_cluster.build_two_node_witness(old_client)
    tls = mt.MigrationTLS(c, "10.0.0.1", pki=FakePKI(), activate=lambda: None)
    client = TestClient(create_app(c, migration_tls=tls))
    started, release, finished = Event(), Event(), Event()
    original_record = tls._record

    def activate(members):
        started.set()
        assert release.wait(5)
        raise PKIError("restart failed")

    def record(action, node, error=None):
        original_record(action, node, error)
        if action == "revoke-background":
            finished.set()

    monkeypatch.setattr(tls, "_activate_all", activate)
    monkeypatch.setattr(tls, "_record", record)
    try:
        response = client.delete("/api/v1/cluster/nodes/node2")
        assert response.status_code == 204, response.text
        assert started.wait(2)
        assert "node2" not in [m.name for m in c.members()]
    finally:
        release.set()
        assert finished.wait(2)
    failure = next(e for e in tls.events if e["action"] == "revoke")
    assert not failure["ok"] and "restart failed" in failure["error"]
