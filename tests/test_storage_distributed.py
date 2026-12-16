"""Authenticated controller proxy and automatic single-pool defaults, without lab I/O."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient
from test_distributed_disks import Linstor
from test_migration import NFS, Env

from ibhics.agent import create_agent_app
from ibhics.cluster.remote import AgentClient
from ibhics.cluster.topology import NodeRole
from ibhics.hypervisor import InvalidState
from ibhics.hypervisor import distributed as dd
from ibhics.hypervisor.fake import FakeDriver
from ibhics.storage_cluster import StorageController
from ibhics.storage_distributed import (
    LinstorCommand,
    cluster_identity,
    discover_config,
    execute_command,
    provider_config,
    validate_command,
)

CREATED = {
    "spec": {
        "name": "virtualstorage",
        "size_gib": 6700,
        "nodes": [{"node": "node1"}, {"node": "node2"}],
    }
}
CATALOG = {"replicas": 2, "nodes": {"compute3": {}}}
RESOURCE = "ibvm-" + "b" * 32
CLUSTER = cluster_identity(CREATED)


def runtime(tmp_path):
    root = tmp_path / "virtual-storage-runtime"
    root.mkdir()
    (root / "created.json").write_text(json.dumps(CREATED))
    (root / "scaleout.json").write_text(json.dumps(CATALOG))
    return root


@pytest.mark.parametrize(
    "args,machine",
    [
        (["node", "delete", "node1"], False),
        (["storage-pool", "delete", "node1", dd.POOL], False),
        (["resource-definition", "delete", "virtualstorage"], False),
        (
            [
                "resource-definition",
                "create",
                "../ibvm-x",
                "--resource-group",
                "ibhics-vmdisks-rf2",
            ],
            False,
        ),
        (["resource-definition", "set-property", RESOURCE, dd.OWNER, "other"], False),
        (
            ["resource-definition", "set-property", RESOURCE, "DrbdOptions/Resource/quorum", "off"],
            False,
        ),
        (["resource-definition", "set-property", RESOURCE, "Aux/arbitrary", "yes"], False),
        (["resource-group", "create", "other"], False),
        (["resource", "create", "witness", RESOURCE, "--drbd-diskless"], False),
        (["resource", "create", "node1", RESOURCE], False),
        (["resource", "create", "node1", RESOURCE, "--drbd-diskless", "--force"], False),
        (["volume-definition", "set-size", RESOURCE, "1", "20K"], False),
        (["volume-definition", "create", RESOURCE, "-1G"], False),
        (["volume-definition", "list", RESOURCE], True),
        (["volume-definition", "list", "-r", RESOURCE], False),
        (["volume-definition", "list", "-r", "virtualstorage"], True),
        (["volume-definition", "list", "-r", RESOURCE, RESOURCE], True),
        (["resource", "list", "--help"], True),
        (["resource", "list"], False),
        (["resource-definition", "delete", RESOURCE], True),
    ],
)
def test_proxy_rejects_every_command_outside_exact_patterns(args, machine):
    with pytest.raises(ValueError, match="whitelist"):
        validate_command(args, machine, cluster_id=CLUSTER, nodes={"node1", "node2", "compute3"})


@pytest.mark.parametrize("selection", [[], ["-r", RESOURCE]])
def test_proxy_allows_machine_volume_list(selection):
    validate_command(
        ["volume-definition", "list", *selection],
        True,
        cluster_id=CLUSTER,
        nodes={"node1", "node2", "compute3"},
    )


def test_agent_requires_auth_and_controller_and_rejects_before_cli(tmp_path, monkeypatch):
    run = Mock()
    monkeypatch.setattr("subprocess.run", run)
    client = TestClient(
        create_agent_app(
            "node1",
            NodeRole.COMPUTE,
            "secret",
            FakeDriver(),
            storage_root=tmp_path / "virtual-storage",
        )
    )
    payload = dict(args=["storage-pool", "list"], machine=True)
    assert client.post("/agent/v1/virtual-storage/linstor", json=payload).status_code == 401
    headers = {"X-Ibhics-Token": "secret"}
    assert (
        client.post("/agent/v1/virtual-storage/linstor", json=payload, headers=headers).status_code
        == 422
    )
    runtime(tmp_path)
    payload["args"] = ["resource-definition", "delete", "virtualstorage"]
    assert (
        client.post("/agent/v1/virtual-storage/linstor", json=payload, headers=headers).status_code
        == 422
    )
    run.assert_not_called()


def test_provider_entire_lifecycle_via_authenticated_proxy_with_only_local_drbd(
    tmp_path, monkeypatch
):
    root = runtime(tmp_path)
    cli = Linstor()
    requests = []

    def handler(request):
        assert request.headers["X-Ibhics-Token"] == "controller-token"
        requests.append(json.loads(request.content))
        result = execute_command(LinstorCommand(**requests[-1]), root=root, node="node1", run=cli)
        return httpx.Response(200, json=result)

    def client(address, token, **kwargs):
        return AgentClient(
            address,
            token,
            http=httpx.Client(base_url=address, transport=httpx.MockTransport(handler)),
        )

    monkeypatch.setattr("ibhics.cluster.remote.AgentClient", client)
    monkeypatch.setattr(Path, "exists", lambda path: True)
    local = []

    def local_run(args, **kwargs):
        assert args[0] in ("udevadm", "drbdsetup")
        local.append(args)
        return cli(args, **kwargs)

    config = provider_config(
        CREATED,
        CATALOG,
        node="compute3",
        owner="node1",
        address="http://controller:8007",
        token="controller-token",
    )
    provider = dd.Provider(config, run=local_run)
    volume = provider.create(20, 2)
    assert volume.info() == (0, 20 * 1024**3, 20 * 1024**3)
    cli.status["name"] = volume.resource
    provider.guard(volume.resource, CLUSTER)
    with provider.migration([(volume.resource, CLUSTER)]):
        assert cli.definitions[0]["props"]["DrbdOptions/Net/allow-two-primaries"] == "yes"
    volume.resize(30 * 1024**3)
    assert {
        "args": ["volume-definition", "list", "-r", volume.resource],
        "machine": True,
    } in requests
    provider.detach(volume.resource)
    provider.delete(volume.resource)
    assert len(requests) > 20
    assert all(cmd[2] == "http://127.0.0.1:3370" for cmd in cli.calls if cmd[0] == "linstor")
    assert {cmd[0] for cmd in local} == {"udevadm", "drbdsetup"}


def test_discovery_uses_saved_membership_and_controller_view_without_config_file(
    tmp_path, monkeypatch
):
    membership = tmp_path / "cluster.json"
    membership.write_text(
        json.dumps(
            {
                "members": [
                    {
                        "name": "node1",
                        "role": "compute",
                        "address": "http://controller:8007",
                        "agent_token": "secret",
                    }
                ]
            }
        )
    )
    monkeypatch.setenv("IBHICS_STATE_FILE", str(membership))
    monkeypatch.setenv("IBHICS_NODE_NAME", "compute3")
    monkeypatch.setattr("ibhics.storage_distributed.RUNTIME", tmp_path / "no-local-controller")
    monkeypatch.setattr(dd, "CONFIG", tmp_path / "absent.json")
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"created": CREATED, "scaleout": CATALOG})

    def client(address, token):
        return AgentClient(
            address,
            token,
            http=httpx.Client(base_url=address, transport=httpx.MockTransport(handler)),
        )

    monkeypatch.setattr("ibhics.cluster.remote.AgentClient", client)
    provider = dd.Provider()
    assert provider.config["agent"] == "http://controller:8007"
    assert provider.cluster_id == CLUSTER and provider.node == "compute3"
    assert calls[0].headers["X-Ibhics-Token"] == "secret"
    assert calls[0].url.path == "/agent/v1/virtual-storage/manager-status"
    assert not dd.CONFIG.exists()
    monkeypatch.setenv("IBHICS_NODE_NAME", "arbiter-01")
    with pytest.raises(InvalidState):
        discover_config()


@pytest.mark.parametrize(
    "scaleout,choice,expected",
    [
        (True, None, True),
        (True, False, False),
        (False, None, False),
        (True, True, True),
    ],
)
def test_manager_default_and_explicit_file_override(
    tmp_path, monkeypatch, scaleout, choice, expected
):
    env = Env(tmp_path)
    assert (
        env.client.post(
            "/api/v1/nodes/node1/pools", json={**NFS, "name": "virtualstorage"}
        ).status_code
        == 201
    )
    received = []
    original = env.node1.create_vm

    def create(spec):
        received.append(spec)
        return original(spec)

    monkeypatch.setattr(env.node1, "create_vm", create)
    monkeypatch.setattr(
        StorageController,
        "status",
        lambda self: {
            "created": CREATED if scaleout else None,
            "controller_node": "node1",
            "scaleout": {"replicas": 3, "nodes": {"compute3": {}} if scaleout else {}},
        },
    )
    monkeypatch.setattr(dd, "CONFIG", tmp_path / "missing")
    payload = dict(name="automatic", node="node1", disks=[dict(size_gb=20, pool="virtualstorage")])
    if choice is not None:
        payload["distributed_disks"] = choice
    response = env.client.post("/api/v1/vms", json=payload)
    assert response.status_code == 201, response.text
    assert received[0].distributed_disks is expected
    if expected:
        assert received[0].distributed_rf == 3


def test_pool_total_is_once_and_usage_includes_existing_data(tmp_path, monkeypatch):
    env = Env(tmp_path)
    for node in ("node1", "node2"):
        assert (
            env.client.post(
                f"/api/v1/nodes/{node}/pools", json={**NFS, "name": "virtualstorage"}
            ).status_code
            == 201
        )
    before = next(
        p for p in env.client.get("/api/v1/storage").json() if p["name"] == "virtualstorage"
    )
    monkeypatch.setattr(
        StorageController,
        "status",
        lambda self: {
            "created": CREATED,
            "controller_node": "node1",
            "scaleout": CATALOG,
        },
    )
    monkeypatch.setattr(
        dd,
        "Provider",
        lambda config: SimpleNamespace(
            capacity=lambda rf: {
                "capacity_gib": 9800,
                "allocated_gib": 20,
                "available_gib": 9780,
            }
        ),
    )
    result = next(
        p for p in env.client.get("/api/v1/storage").json() if p["name"] == "virtualstorage"
    )
    assert result["capacity_gb"] == 9800
    assert result["allocation_gb"] == before["allocation_gb"] + 20
    assert result["available_gb"] == 9800 - result["allocation_gb"]
    assert len(result["attachments"]) == 2
    monkeypatch.setattr(dd, "Provider", Mock(side_effect=InvalidState("controller unavailable")))
    unknown = next(
        p for p in env.client.get("/api/v1/storage").json() if p["name"] == "virtualstorage"
    )
    assert unknown["capacity_gb"] is unknown["allocation_gb"] is unknown["available_gb"] is None


def test_thin_telemetry_unknown_duplicate_or_missing_is_rejected():
    provider = dd.Provider(
        dict(
            controller="http://127.0.0.1:3370",
            node="node1",
            cluster_id=CLUSTER,
            nodes=["node1", "node2", "compute3"],
        )
    )
    for rows in [
        [{"storage_pool_name": dd.POOL, "node_name": "node1", "free_capacity": 100}],
        [{"storage_pool_name": dd.POOL, "node_name": "node1", "total_capacity": 101 * 1024**2}],
        [{"storage_pool_name": dd.POOL, "node_name": "node1", "total_capacity": float("nan")}],
    ]:
        provider.command = Mock(return_value=rows)
        with pytest.raises(InvalidState):
            provider.capacity(2)


@pytest.mark.parametrize("override,expected", [(None, True), (False, False)])
def test_new_disk_edit_defaults_and_rf_survive_agent_transport(
    tmp_path, monkeypatch, override, expected
):
    from ibhics.hypervisor.serialize import edit_from_json, edit_to_json

    env = Env(tmp_path)
    vm = env.create_vm("existing")
    captured = []
    original = env.node1.update_vm

    def update(uuid, edit):
        captured.append(edit_from_json(edit_to_json(edit)))
        return original(uuid, edit)

    monkeypatch.setattr(env.node1, "update_vm", update)
    monkeypatch.setattr(
        StorageController,
        "status",
        lambda self: {
            "created": CREATED,
            "controller_node": "node1",
            "scaleout": {"replicas": 3, "nodes": {"compute3": {}}},
        },
    )
    disk = dict(size_gb=20, pool="default")
    # The default is only applied to virtualstorage, while an explicit false is preserved.
    assert (
        env.client.post(
            "/api/v1/nodes/node1/pools", json={**NFS, "name": "virtualstorage"}
        ).status_code
        == 201
    )
    disk["pool"] = "virtualstorage"
    if override is not None:
        disk["distributed"] = override
    response = env.client.patch(
        f"/api/v1/vms/{vm}", json={"disks": [dict(index=0, size_gb=20), disk]}
    )
    assert response.status_code == 200, response.text
    added = captured[0].disks[1]
    assert added.distributed is expected and added.distributed_rf == 3


def test_controller_discovery_uses_local_creation_without_cli_or_network(tmp_path, monkeypatch):
    root = runtime(tmp_path)
    monkeypatch.setattr("ibhics.storage_distributed.RUNTIME", root)
    monkeypatch.setenv("IBHICS_STATE_FILE", str(tmp_path / "no-membership"))
    monkeypatch.setenv("IBHICS_NODE_NAME", "node1")
    client = Mock(side_effect=AssertionError("Controller discovery must be local"))
    monkeypatch.setattr("ibhics.cluster.remote.AgentClient", client)
    config = discover_config()
    assert config["cluster_id"] == CLUSTER and config["node"] == "node1"
    assert "agent" not in config
    assert config["nodes"] == ["compute3", "node1", "node2"]
    client.assert_not_called()


def test_proxy_cannot_mutate_another_clusters_disk(tmp_path):
    root = runtime(tmp_path)
    cli = Linstor()
    cli.definitions = [dict(name=RESOURCE, props={dd.OWNER: "another-cluster"})]
    with pytest.raises(InvalidState, match="owned by another"):
        execute_command(
            LinstorCommand(args=["resource-definition", "delete", RESOURCE]),
            root=root,
            node="node1",
            run=cli,
        )
    assert len(cli.calls) == 1 and cli.calls[0][-2:] == ["resource-definition", "list"]


@pytest.mark.parametrize("shared_env", [True, False])
def test_agent_only_discovers_from_shared_manager_membership(tmp_path, monkeypatch, shared_env):
    shared = tmp_path / "shared"
    (shared / "state").mkdir(parents=True)
    (shared / "state/cluster.json").write_text(
        json.dumps(
            {
                "members": [
                    dict(
                        name="node1",
                        role="compute",
                        address="http://controller:8007",
                        agent_token="secret",
                    )
                ]
            }
        )
    )
    monkeypatch.setenv("IBHICS_STATE_FILE", str(tmp_path / "absent"))
    monkeypatch.setenv("IBHICS_NODE_NAME", "compute3")
    monkeypatch.setattr("ibhics.storage_distributed.RUNTIME", tmp_path / "absent-runtime")
    monkeypatch.setattr("ibhics.storage_distributed.SHARED_STATE", shared)
    if shared_env:
        monkeypatch.setenv("IBHICS_SHARED_STATE", str(shared))
    else:
        monkeypatch.delenv("IBHICS_SHARED_STATE", raising=False)

    def handler(request):
        assert request.headers["X-Ibhics-Token"] == "secret"
        return httpx.Response(200, json=dict(created=CREATED, scaleout=CATALOG))

    def client(address, token):
        return AgentClient(
            address,
            token,
            http=httpx.Client(base_url=address, transport=httpx.MockTransport(handler)),
        )

    monkeypatch.setattr("ibhics.cluster.remote.AgentClient", client)
    assert discover_config()["agent"] == "http://controller:8007"


def test_discovery_reports_missing_membership_without_network(tmp_path, monkeypatch):
    monkeypatch.setenv("IBHICS_STATE_FILE", str(tmp_path / "absent"))
    monkeypatch.setenv("IBHICS_SHARED_STATE", str(tmp_path / "shared"))
    monkeypatch.setattr("ibhics.storage_distributed.RUNTIME", tmp_path / "runtime")
    with pytest.raises(InvalidState, match="cluster.json: FileNotFoundError"):
        discover_config()


def test_agent_config_is_authenticated_atomic_private_and_bound_to_compute(tmp_path, monkeypatch):
    config_path = tmp_path / "etc/distributed-disks.json"
    monkeypatch.setattr(dd, "CONFIG", config_path)
    client = TestClient(
        create_agent_app(
            "compute3", NodeRole.COMPUTE, "secret", FakeDriver(), storage_root=tmp_path / "storage"
        )
    )
    config = provider_config(
        CREATED,
        CATALOG,
        node="compute3",
        owner="node1",
        address="http://controller:8007",
        token="controller-token",
    )
    url = "/agent/v1/virtual-storage/distributed-config"
    assert client.put(url, json=config).status_code == 401
    headers = {"X-Ibhics-Token": "secret"}
    assert client.put(url, json=config, headers=headers).status_code == 200
    assert json.loads(config_path.read_text()) == config
    assert config_path.stat().st_mode & 0o777 == 0o600
    bad = {**config, "node": "another-node"}
    assert client.put(url, json=bad, headers=headers).status_code == 422
    assert json.loads(config_path.read_text()) == config
    assert list(config_path.parent.iterdir()) == [config_path]


def test_manager_status_pushes_owner_config_to_all_compute_and_reports_retry(tmp_path, monkeypatch):
    root = runtime(tmp_path)
    sent = {}
    members = [
        SimpleNamespace(
            name=name,
            local=name == "node1",
            address="http://" + name + ":8007",
            agent_token="owner-secret" if name == "node1" else "peer-secret",
            client=Mock(),
        )
        for name in ("node1", "node2", "compute3")
    ]
    cluster = SimpleNamespace(
        members=lambda: members,
        compute_members=lambda: members,
        member=lambda name: next(m for m in members if m.name == name),
        _token="cluster-token",
    )

    def remote(member, method, path, **kwargs):
        assert method == "PUT" and path.endswith("/distributed-config")
        sent[member.name] = kwargs["json"]
        if member.name == "compute3":
            raise RuntimeError("offline")
        return {"configured": True}

    monkeypatch.setattr("ibhics.storage_cluster.remote", remote)
    monkeypatch.setattr(StorageController, "_gateway", staticmethod(lambda: []))
    result = StorageController(cluster, root).status()
    assert set(sent) == {"node1", "node2", "compute3"}
    assert sent["compute3"]["agent"] == "http://node1:8007"
    assert sent["compute3"]["token"] == "owner-secret"
    assert result["config_errors"] == {"compute3": "RuntimeError"}
    assert "agent" not in sent["node1"]


def test_manager_local_compute_uses_local_agent_url_and_token(tmp_path, monkeypatch):
    root = runtime(tmp_path)
    local = SimpleNamespace(name="node1", address=None, local=True, agent_token="", client=None)
    cluster = SimpleNamespace(
        member=lambda name: local,
        compute_members=lambda: [local],
        local_agent="http://local:8007",
        _token="local-token",
    )
    calls = []
    http = httpx.Client(
        base_url=cluster.local_agent,
        transport=httpx.MockTransport(
            lambda request: calls.append(request) or httpx.Response(200, json={"configured": True})
        ),
    )

    def client(address, token):
        assert address == cluster.local_agent and token == "local-token"
        return AgentClient(address, token, http=http)

    monkeypatch.setattr("ibhics.cluster.remote.AgentClient", client)
    assert StorageController(cluster, root).sync_distributed_config(CREATED, CATALOG, "node1") == {}
    assert json.loads(calls[0].content)["node"] == "node1"
    assert http.is_closed


def test_failed_config_replace_preserves_previous_private_file(tmp_path, monkeypatch):
    from ibhics.storage_distributed import DistributedConfig, save_config

    config_path = tmp_path / "distributed-disks.json"
    config_path.write_text("previous")
    monkeypatch.setattr(dd, "CONFIG", config_path)

    def fail_replace(self, target):
        raise OSError("atomic replacement failed")

    monkeypatch.setattr(Path, "replace", fail_replace)
    config = provider_config(
        CREATED,
        CATALOG,
        node="compute3",
        owner="node1",
        address="http://controller:8007",
        token="secret",
    )
    with pytest.raises(OSError, match="atomic replacement failed"):
        save_config(DistributedConfig(**config), node="compute3")
    assert config_path.read_text() == "previous"
    assert list(tmp_path.iterdir()) == [config_path]


@pytest.mark.parametrize(
    "membership", [[], {"members": "invalid"}, {"members": [None]}, {"members": []}]
)
def test_bad_local_membership_reports_cause(tmp_path, monkeypatch, membership):
    path = tmp_path / "cluster.json"
    path.write_text(json.dumps(membership))
    monkeypatch.setenv("IBHICS_STATE_FILE", str(path))
    monkeypatch.setenv("IBHICS_SHARED_STATE", str(tmp_path / "absent-shared"))
    monkeypatch.setattr("ibhics.storage_distributed.RUNTIME", tmp_path / "absent-runtime")
    with pytest.raises(InvalidState, match="cluster.json:"):
        discover_config()


@pytest.mark.parametrize("address,token", [("", "secret"), ("http://controller:8007", "")])
def test_peer_config_requires_controller_address_and_credentials(address, token):
    with pytest.raises(InvalidState, match="address and token"):
        provider_config(
            CREATED, CATALOG, node="compute3", owner="node1", address=address, token=token
        )
