"""Non-disruptive gateway ACL persistence and Primary-only live updates."""

import subprocess
from types import SimpleNamespace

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


@pytest.fixture
def node(tmp_path, monkeypatch):
    path = tmp_path / "gateway.toml"
    path.write_text(CONFIG)
    managed = tmp_path / "exports.d" / "ibhics-virtualstorage-clients.exports"
    monkeypatch.setattr(acl, "config_path", lambda name: path)
    monkeypatch.setattr(acl, "clients_path", lambda name: managed)
    commands, roles = [], ["Primary"]

    def run(args):
        commands.append(args)
        assert args[0] in {"drbdadm", "exportfs"}
        assert args[0] != "exportfs" or args[1] in {"-o", "-u", "-s"}
        if args[0] == "drbdadm":
            return roles.pop(0) if len(roles) > 1 else roles[0]
        return ""

    monkeypatch.setattr(acl, "run", run)
    return path, managed, commands, roles


def request(action, address=ADDRESS, remove=False):
    return acl.GatewayACLIn(name="virtualstorage", address=address, remove=remove, action=action)


def test_persist_atomic_mode_idempotent_and_preserves_other_clients(node, monkeypatch):
    path, managed, commands, roles = node
    original = acl.Path.replace
    replacements = []

    def replace(source, target):
        assert source.parent == managed.parent and source != managed
        assert source.stat().st_mode & 0o777 == 0o644
        replacements.append(source.read_text())
        return original(source, target)

    monkeypatch.setattr(acl.Path, "replace", replace)
    for _ in range(2):
        assert acl.node_acl(request("persist")) == {"persisted": True, "pending": []}
    expected = (
        "/srv/gateway-exports/virtualstorage 172.16.12.101/32"
        "(rw,all_squash,anonuid=0,anongid=0,fsid=abc-123)\n"
    )
    assert managed.read_text() == expected
    assert replacements == [expected, expected]
    acl.node_acl(request("persist", "192.0.2.1"))
    acl.node_acl(request("persist", remove=True))
    assert ADDRESS not in managed.read_text() and "192.0.2.1/32" in managed.read_text()
    assert path.read_text() == CONFIG
    assert commands == []
    assert list(managed.parent.iterdir()) == [managed]


@pytest.mark.parametrize("remove", [False, True])
def test_primary_live_apply_never_reloads(node, remove):
    path, managed, commands, roles = node
    acl.node_acl(request("persist", remove=remove))
    assert acl.node_acl(request("apply", remove=remove))["live_applied"]
    assert commands[-1] == (
        ["exportfs", "-u", ADDRESS + "/32:/srv/gateway-exports/virtualstorage"]
        if remove
        else [
            "exportfs",
            "-o",
            "rw,all_squash,anonuid=0,anongid=0,fsid=abc-123",
            ADDRESS + "/32:/srv/gateway-exports/virtualstorage",
        ]
    )
    assert path.read_text() == CONFIG


def test_secondary_persists_without_live_commands(node):
    path, managed, commands, roles = node
    roles[:] = ["Secondary"]
    assert acl.node_acl(request("inspect")) == {"role": "Secondary"}
    acl.node_acl(request("persist"))
    assert managed.exists()
    with pytest.raises(RuntimeError, match="no longer DRBD Primary"):
        acl.node_acl(request("apply"))
    assert all(c[0] == "drbdadm" for c in commands)


def test_role_change_blocks_live_apply(node):
    path, managed, commands, roles = node
    roles[:] = ["Primary", "Secondary"]
    with pytest.raises(RuntimeError, match="role changed"):
        acl.node_acl(request("apply"))
    assert all(c[0] == "drbdadm" for c in commands)


def test_client_in_toml_can_persist_but_removal_requires_maintenance(node):
    path, managed, commands, roles = node
    address = "172.16.12.104"
    assert acl.node_acl(request("persist", address))["pending"] == []
    assert acl.node_acl(request("apply", address))["live_applied"]
    commands.clear()
    result = acl.node_acl(request("persist", address, True))
    assert "maintenance window" in result["pending"][0]["error"]
    assert managed.read_text() == ""
    assert not acl.node_acl(request("apply", address, True))["live_applied"]
    assert commands == [] and path.read_text() == CONFIG


@pytest.mark.parametrize("still_exported", [False, "172.16.12.101/32", "172.16.12.101"])
def test_remove_already_absent_is_idempotent(node, monkeypatch, still_exported):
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
    if still_exported:
        with pytest.raises(subprocess.CalledProcessError):
            acl.node_acl(request("apply", remove=True))
    else:
        assert acl.node_acl(request("apply", remove=True))["live_applied"]


@pytest.mark.parametrize("remove", [False, True])
def test_controller_orders_all_inspects_then_all_persists_then_primary(
    tmp_path, monkeypatch, remove
):
    import ibhics.storage_cluster as sc

    def forbidden(*args, **kwargs):
        pytest.fail("ACL must never contact LINSTOR or run controller commands")

    monkeypatch.setattr(sc.httpx, "Client", forbidden)
    monkeypatch.setattr(sc.subprocess, "run", forbidden)
    nodes = [SimpleNamespace(name=n, local=False) for n in ["secondary", "primary"]]
    events = []

    def remote(member, method, path, json, **kwargs):
        assert method == "POST" and path == "/virtual-storage/client-acl"
        assert "digest" not in json and json["remove"] == remove
        action = json["action"]
        events.append((member.name, action))
        if action == "inspect":
            return {"role": "Primary" if member.name == "primary" else "Secondary"}
        if action == "persist":
            return {"persisted": True, "pending": []}
        assert member.name == "primary"
        return {"live_applied": True}

    monkeypatch.setattr(sc, "remote", remote)
    controller = StorageController(None, tmp_path)
    for _ in range(2):
        events.clear()
        assert controller.update_clients("virtualstorage", ADDRESS, remove, nodes) == {
            "persisted": ["secondary", "primary"],
            "live_applied": "primary",
            "pending": [],
        }
        assert events == [
            ("secondary", "inspect"),
            ("primary", "inspect"),
            ("secondary", "persist"),
            ("primary", "persist"),
            ("primary", "apply"),
        ]


@pytest.mark.parametrize("failure", ["inspect", "persist", "apply", "maintenance", "split"])
def test_partial_failure_and_retry(tmp_path, monkeypatch, failure):
    nodes = [SimpleNamespace(name=n, local=False) for n in ["primary", "secondary"]]
    events, unavailable = [], [True]

    def remote(member, method, path, json, **kwargs):
        action = json["action"]
        events.append((member.name, action))
        if unavailable[0] and action == failure:
            raise RuntimeError("Unavailable")
        if action == "inspect":
            return {
                "role": "Primary"
                if member.name == "primary" or (unavailable[0] and failure == "split")
                else "Secondary"
            }
        if action == "persist":
            return {
                "persisted": True,
                "pending": [{"error": "maintenance window"}]
                if unavailable[0] and failure == "maintenance"
                else [],
            }
        return {"live_applied": True}

    monkeypatch.setattr("ibhics.storage_cluster.remote", remote)
    controller = StorageController(None, tmp_path)
    result = controller.update_clients("virtualstorage", ADDRESS, nodes=nodes)
    assert result["live_applied"] is None and any("error" in p for p in result["pending"])
    if failure in {"inspect", "split"}:
        assert result["persisted"] == []
    if failure != "apply":
        assert not any(action == "apply" for _, action in events)
    unavailable[0] = False
    result = controller.update_clients("virtualstorage", ADDRESS, nodes=nodes)
    assert result == {
        "persisted": ["primary", "secondary"],
        "live_applied": "primary",
        "pending": [],
    }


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


def test_controller_agent_preserves_nodes_and_result(tmp_path, monkeypatch):
    app = create_agent_app("node1", NodeRole.COMPUTE, "secret", FakeDriver(), storage_root=tmp_path)
    expected = {"persisted": ["node1", "node2"], "live_applied": "node1", "pending": []}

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


@pytest.mark.parametrize("remove", [False, True])
def test_controller_with_real_node_operations(tmp_path, monkeypatch, remove):
    import ibhics.storage_cluster as sc

    current = ["secondary"]
    nodes = [
        SimpleNamespace(name="secondary", local=True),
        SimpleNamespace(name="primary", local=False),
    ]
    configs, managed, commands = {}, {}, []
    for member in nodes:
        root = tmp_path / member.name
        root.mkdir()
        configs[member.name] = root / "gateway.toml"
        # Each node's export template is read locally.
        configs[member.name].write_text(CONFIG.replace("abc-123", member.name))
        managed[member.name] = root / "exports.d" / "ibhics-virtualstorage-clients.exports"
    monkeypatch.setattr(acl, "config_path", lambda name: configs[current[0]])
    monkeypatch.setattr(acl, "clients_path", lambda name: managed[current[0]])

    def run(args):
        commands.append((current[0], args))
        if args[0] == "drbdadm":
            return "Primary" if current[0] == "primary" else "Secondary"
        assert current[0] == "primary" and args[0] == "exportfs"
        assert args[1] == ("-u" if remove else "-o")
        assert all(p.exists() for p in managed.values())
        if not remove:
            assert "fsid=primary" in args[2]
        return ""

    def remote(member, method, path, json, **kwargs):
        assert path == "/virtual-storage/client-acl"
        current[0] = member.name
        try:
            return acl.node_acl(acl.GatewayACLIn(**json))
        finally:
            current[0] = "secondary"

    def forbidden(*args, **kwargs):
        pytest.fail("LINSTOR access is forbidden")

    monkeypatch.setattr(acl, "run", run)
    monkeypatch.setattr(sc, "remote", remote)
    monkeypatch.setattr(sc.httpx, "Client", forbidden)
    controller = StorageController(None, tmp_path)
    for _ in range(2):
        result = controller.update_clients("virtualstorage", ADDRESS, remove, nodes)
        assert result == {
            "persisted": ["secondary", "primary"],
            "live_applied": "primary",
            "pending": [],
        }
    assert all(args[0] == "drbdadm" for node, args in commands if node == "secondary")
    for name, path in configs.items():
        assert path.read_text() == CONFIG.replace("abc-123", name)
        content = managed[name].read_text()
        assert content == "" if remove else f"fsid={name}" in content


def test_failed_atomic_replace_preserves_existing_file(node, monkeypatch):
    path, managed, commands, roles = node
    acl.node_acl(request("persist"))
    original = managed.read_text()

    def fail(*args):
        raise OSError("rename failed")

    monkeypatch.setattr(acl.Path, "replace", fail)
    with pytest.raises(OSError, match="rename failed"):
        acl.node_acl(request("persist", "192.0.2.1"))
    assert managed.read_text() == original
    assert list(managed.parent.iterdir()) == [managed]
    assert path.read_text() == CONFIG and commands == []


def test_satellite_without_gateway_config_cannot_participate_in_acl(node):
    path, managed, commands, roles = node
    path.rename(path.with_suffix(".saved"))
    with pytest.raises(FileNotFoundError):
        acl.node_acl(request("inspect"))
    assert not commands and not managed.exists()
