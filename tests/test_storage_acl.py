"""Gateway 2.3 ACL updates, with fake controller, DRBD roles and node commands."""

import base64
import subprocess
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from ibhics import storage_acl as acl
from ibhics.agent.app import create_agent_app
from ibhics.cluster.topology import NodeRole
from ibhics.hypervisor.fake import FakeDriver
from ibhics.storage_cluster import StorageController

EXPORT = (
    "directory=/srv/gateway-exports/virtualstorage fsid=abc-123 "
    "options='rw,all_squash,anonuid=0,anongid=0'"
)
CONFIG = (
    "# retain this comment\n[[promoter]]\n[promoter.resources.virtualstorage]\nstart = [\n"
    f'    "ocf:heartbeat:exportfs export_1_0 clientspec=172.16.12.104/32 {EXPORT}",\n'
    f'    "ocf:heartbeat:exportfs export_1_4 clientspec=172.16.12.103/32 {EXPORT}",\n'
    '    "ocf:heartbeat:portblock portunblock ip=172.16.12.106",\n]\n'
)
ADDRESS = "172.16.12.101"


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_edit_preserves_format_and_is_idempotent(newline):
    original = CONFIG.replace("\n", newline)
    updated = acl.edit_clients(original, ADDRESS)
    inserted = original.splitlines(keepends=True)[4].replace("export_1_0", "export_1_5")
    inserted = inserted.replace("172.16.12.104/32", ADDRESS + "/32")
    assert updated == original.replace(
        original.splitlines(keepends=True)[6], inserted + original.splitlines(keepends=True)[6]
    )
    assert acl.edit_clients(updated, ADDRESS) == updated
    assert acl.edit_clients(updated, ADDRESS, remove=True) == original
    assert acl.edit_clients(original, ADDRESS, remove=True) == original


def test_cannot_remove_last_client():
    one = acl.edit_clients(CONFIG, "172.16.12.103", remove=True)
    with pytest.raises(ValueError, match="last gateway client"):
        acl.edit_clients(one, "172.16.12.104", remove=True)


@pytest.fixture
def node(tmp_path, monkeypatch):
    path = tmp_path / "gateway.toml"
    content = acl.edit_clients(CONFIG, ADDRESS)
    path.write_text(content)
    monkeypatch.setattr(acl, "config_path", lambda name: path)
    commands = []
    roles = ["Primary"]

    def run(args):
        commands.append(args)
        if args[0] == "drbdadm":
            return roles.pop(0) if len(roles) > 1 else roles[0]
        return ""

    monkeypatch.setattr(acl, "run", run)
    return path, content, commands, roles


@pytest.mark.parametrize("remove", [False, True])
def test_primary_live_apply_never_reloads(node, remove):
    path, content, commands, roles = node
    if remove:
        content = CONFIG
        path.write_text(content)
    result = acl.node_acl(
        acl.GatewayACLIn(
            name="virtualstorage",
            address=ADDRESS,
            action="apply",
            digest=acl.digest(content),
            remove=remove,
        )
    )
    assert result == {"role": "Primary", "live_applied": True}
    if remove:
        assert commands[-1] == [
            "exportfs",
            "-u",
            ADDRESS + "/32:/srv/gateway-exports/virtualstorage",
        ]
    else:
        assert commands[-1] == [
            "exportfs",
            "-o",
            "rw,all_squash,anonuid=0,anongid=0,fsid=abc-123",
            ADDRESS + "/32:/srv/gateway-exports/virtualstorage",
        ]
    assert not any(c[0] == "systemctl" for c in commands)


def test_secondary_waits_for_exact_file_then_rechecks_role(node, monkeypatch):
    path, content, commands, roles = node
    roles[:] = ["Secondary"]
    path.write_text(CONFIG)
    sleeps = []

    def distribute(delay):
        sleeps.append(delay)
        assert not commands
        path.write_text(content)

    monkeypatch.setattr(acl.time, "sleep", distribute)
    assert acl.node_acl(
        acl.GatewayACLIn(
            name="virtualstorage", address=ADDRESS, action="apply", digest=acl.digest(content)
        )
    ) == {"role": "Secondary", "reloaded": True}
    assert sleeps == [0.2]
    assert commands == [
        ["drbdadm", "role", "virtualstorage"],
        ["drbdadm", "role", "virtualstorage"],
        ["systemctl", "reload", "drbd-reactor"],
    ]


def test_secondary_never_reloads_if_promoted(node):
    path, content, commands, roles = node
    roles[:] = ["Secondary", "Primary"]
    with pytest.raises(RuntimeError, match="role changed"):
        acl.node_acl(
            acl.GatewayACLIn(
                name="virtualstorage", address=ADDRESS, action="apply", digest=acl.digest(content)
            )
        )
    assert not any(c[0] in {"systemctl", "exportfs"} for c in commands)


def test_stale_file_does_not_run_commands(node, monkeypatch):
    path, content, commands, roles = node
    path.write_text(CONFIG)
    monkeypatch.setattr(acl.time, "sleep", lambda delay: None)
    with pytest.raises(RuntimeError, match="not reached"):
        acl.node_acl(
            acl.GatewayACLIn(
                name="virtualstorage", address=ADDRESS, action="apply", digest=acl.digest(content)
            )
        )
    assert commands == []


@pytest.mark.parametrize(
    "remove,already", [(False, False), (True, False), (False, True), (True, True)]
)
def test_controller_persists_then_reconciles_both_nodes(tmp_path, monkeypatch, remove, already):
    present = remove != already
    state = [acl.edit_clients(CONFIG, ADDRESS) if present else CONFIG]
    events = []

    def handle(request):
        assert request.url.host == "127.0.0.1" and request.url.port == 3370
        assert (
            request.url.raw_path
            == b"/v1/files/%2Fetc%2Fdrbd-reactor.d%2Flinstor-gateway-nfs-virtualstorage.toml"
        )
        events.append(request.method)
        if request.method == "PUT":
            import json

            state[0] = base64.b64decode(json.loads(request.content)["content"]).decode()
        return httpx.Response(200, json={"content": base64.b64encode(state[0].encode()).decode()})

    original = httpx.Client
    monkeypatch.setattr(
        "ibhics.storage_cluster.httpx.Client",
        lambda **kw: original(transport=httpx.MockTransport(handle), **kw),
    )
    nodes = [
        SimpleNamespace(name="secondary", local=False),
        SimpleNamespace(name="primary", local=False),
    ]

    def remote(member, method, path, json, **kwargs):
        assert path == "/virtual-storage/client-acl"
        events.append((member.name, json["action"]))
        role = "Primary" if member.name == "primary" else "Secondary"
        if json["action"] == "inspect":
            return {"role": role}
        assert json["digest"] == acl.digest(state[0])
        return {"role": role, "live_applied" if role == "Primary" else "reloaded": True}

    monkeypatch.setattr("ibhics.storage_cluster.remote", remote)
    result = StorageController(None, tmp_path).update_clients(
        "virtualstorage", ADDRESS, remove, nodes
    )
    assert result["persisted"] and result["live_applied"] == "primary"
    assert result["reloaded"] == ["secondary"]
    assert events[: 1 if already else 2] == (["GET"] if already else ["GET", "PUT"])
    assert events[-2:] == [("primary", "apply"), ("secondary", "apply")]
    assert (ADDRESS + "/32" in state[0]) != remove
    assert result["pending"] == [
        {"node": "primary", "reason": "Promoter uses new config on next restart"}
    ]


def test_agent_acl_is_authenticated_and_narrow(tmp_path, monkeypatch):
    app = create_agent_app("node1", NodeRole.COMPUTE, "secret", FakeDriver(), storage_root=tmp_path)
    client = TestClient(app)
    route = "/agent/v1/virtual-storage/client-acl"
    body = {"name": "virtualstorage", "address": ADDRESS}
    assert client.post(route, json=body).status_code == 401
    monkeypatch.setattr("ibhics.agent.app.node_acl", lambda body: {"role": "Secondary"})
    headers = {"X-Ibhics-Token": "secret"}
    assert client.post(route, json=body, headers=headers).json() == {"role": "Secondary"}
    for invalid in [{"name": "../other"}, {"action": "restart"}, {"command": "anything"}]:
        assert client.post(route, json=body | invalid, headers=headers).status_code == 422


@pytest.mark.parametrize("still_exported", [False, "172.16.12.101/32", "172.16.12.101"])
def test_remove_already_absent_is_idempotent(node, monkeypatch, still_exported):
    path, content, commands, roles = node
    path.write_text(CONFIG)
    original_run = acl.run

    def run(args):
        if args[:2] == ["exportfs", "-u"]:
            raise subprocess.CalledProcessError(1, args)
        if args == ["exportfs", "-s"]:
            return (
                f"/srv/gateway-exports/virtualstorage {still_exported}(rw)\n"
                if still_exported
                else ""
            )
        return original_run(args)

    monkeypatch.setattr(acl, "run", run)
    body = acl.GatewayACLIn(
        name="virtualstorage",
        address=ADDRESS,
        remove=True,
        action="apply",
        digest=acl.digest(CONFIG),
    )
    if still_exported:
        with pytest.raises(subprocess.CalledProcessError):
            acl.node_acl(body)
    else:
        assert acl.node_acl(body)["live_applied"]
    assert not any(c[0] == "systemctl" for c in commands)


def test_controller_agent_preserves_nodes_and_result(tmp_path, monkeypatch):
    app = create_agent_app("node1", NodeRole.COMPUTE, "secret", FakeDriver(), storage_root=tmp_path)
    expected = {"persisted": True, "live_applied": "node1", "reloaded": ["node2"], "pending": []}

    def update(self, name, address, remove=False, nodes=None):
        assert (name, address, remove) == ("virtualstorage", ADDRESS, False)
        assert [(n.name, n.local) for n in nodes] == [("node1", True), ("node2", False)]
        assert nodes[1].client._headers["X-Ibhics-Token"] == "peer-secret"
        return expected

    monkeypatch.setattr(StorageController, "update_clients", update)
    result = TestClient(app).post(
        "/agent/v1/virtual-storage/clients",
        headers={"X-Ibhics-Token": "secret"},
        json={
            "name": "virtualstorage",
            "address": ADDRESS,
            "nodes": [
                {"name": "node1", "address": "http://127.0.0.1:8007"},
                {"name": "node2", "address": "http://192.0.2.2:8007", "token": "peer-secret"},
            ],
        },
    )
    assert result.status_code == 200
    assert result.json() == expected


@pytest.mark.parametrize("failure", ["primary", "secondary", "inspect"])
def test_partial_failure_can_retry_without_second_put(tmp_path, monkeypatch, failure):
    state = [CONFIG]
    puts = []
    unavailable = [True]

    def handle(request):
        if request.method == "PUT":
            import json

            puts.append(request.content)
            state[0] = base64.b64decode(json.loads(request.content)["content"]).decode()
        return httpx.Response(200, json={"content": base64.b64encode(state[0].encode()).decode()})

    original = httpx.Client
    monkeypatch.setattr(
        "ibhics.storage_cluster.httpx.Client",
        lambda **kw: original(transport=httpx.MockTransport(handle), **kw),
    )
    nodes = [
        SimpleNamespace(name="primary", local=False),
        SimpleNamespace(name="secondary", local=False),
    ]
    calls = []

    def remote(member, method, path, json, **kwargs):
        action = json["action"]
        calls.append((member.name, action))
        if unavailable[0] and (
            (failure == "inspect" and action == "inspect")
            or (failure == member.name and action == "apply")
        ):
            raise RuntimeError("Unavailable")
        return {"role": "Primary" if member.name == "primary" else "Secondary"} | (
            {}
            if action == "inspect"
            else {"live_applied" if member.name == "primary" else "reloaded": True}
        )

    monkeypatch.setattr("ibhics.storage_cluster.remote", remote)
    controller = StorageController(None, tmp_path)
    result = controller.update_clients("virtualstorage", ADDRESS, nodes=nodes)
    assert result["persisted"]
    assert any("error" in p for p in result["pending"])
    if failure == "primary":
        assert ("secondary", "apply") not in calls
    unavailable[0] = False
    result = controller.update_clients("virtualstorage", ADDRESS, nodes=nodes)
    assert result["live_applied"] == "primary" and result["reloaded"] == ["secondary"]
    assert not any("error" in p for p in result["pending"])
    assert len(puts) == 1


def test_client_acl_sends_cluster_token_for_members_without_their_own(monkeypatch, tmp_path):
    # Live: the manager's own node has no per-member token, so the Secondary's
    # agent rejected the empty one and the ACL was never reloaded there.
    from types import SimpleNamespace

    import ibhics.storage_cluster as sc

    members = {
        "node1": SimpleNamespace(
            name="node1", address="http://192.0.2.1:8007", agent_token="t1", local=False
        ),
        "node2": SimpleNamespace(name="node2", address=None, agent_token="", local=True),
        "node3": SimpleNamespace(
            name="node3", address="http://192.0.2.3:8007", agent_token="", local=False
        ),
    }
    cluster = SimpleNamespace(
        member=lambda n: members[n], local_agent="http://192.0.2.2:8007", _token="cluster-secret"
    )
    sent = {}

    def fake_remote(member, method, path, **kw):
        sent.update(kw["json"])
        return {"live_applied": "node1", "pending": []}

    monkeypatch.setattr(sc, "remote", fake_remote)
    controller = sc.StorageController(cluster, tmp_path)
    state = {
        "controller_node": "node1",
        "created": {"spec": {"name": "vs", "nodes": [{"node": "node1"}, {"node": "node2"}]}},
    }
    controller._client_acl(members["node3"], state)
    assert sent["nodes"] == [
        {"name": "node1", "address": "http://192.0.2.1:8007", "token": "t1"},
        {"name": "node2", "address": "http://192.0.2.2:8007", "token": "cluster-secret"},
    ]
