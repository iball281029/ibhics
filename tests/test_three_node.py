"""Compute expansion without changing the two storage replicas (in-process agents only)."""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from test_cluster import join
from test_ha import beat, fail_node2
from test_migration import Env

from ibhics.cluster import NodeRole
from ibhics.hypervisor import InvalidState, PoolSpec, PoolType
from ibhics.hypervisor.fake import FakeDriver
from ibhics.manager import create_app
from ibhics.manager.ha import HighAvailability
from ibhics.manager.leader import Leadership, Replicator
from ibhics.storage_cluster import StorageController

ADDRESS = "http://172.16.12.101:8007"


def third(env):
    driver = FakeDriver(memory_mb=524288, demo_console=False)
    env.agents.add(ADDRESS, "node3", NodeRole.COMPUTE, driver)
    return driver


def storage_state():
    return {
        "created": {
            "spec": {
                "name": "virtualstorage",
                "virtual_ip": "172.16.12.106",
                "nodes": [{"node": "node1"}, {"node": "node2"}],
            },
            "export": "/srv/gateway-exports/virtualstorage",
        },
        "controller_node": "node1",
    }


def test_join_only_then_explicit_attach_retry_idempotent_and_remove_acl(tmp_path, monkeypatch):
    env = Env(tmp_path)
    node3 = third(env)
    state = storage_state()
    # Scope discovery to the controller created for this test's Manager.
    monkeypatch.setattr(StorageController, "status", lambda self: state)
    changes = []
    unavailable = [True]

    def acl(self, name, address, remove=False):
        if unavailable[0]:
            raise RuntimeError("gateway unavailable")
        changes.append((name, address, remove))
        return {"persisted": ["node1", "node2"], "live_applied": "node1", "pending": []}

    monkeypatch.setattr(StorageController, "update_clients", acl)
    client = TestClient(create_app(env.cluster, virtual_storage_path=tmp_path / "virtual.json"))
    response = join(client, "node3", "compute", ADDRESS)
    assert response.status_code == 201
    assert response.json()["storage"]["status"] == "not attached"
    assert changes == []
    assert not any(p.name == "virtualstorage" for p in node3.list_pools())
    # Join itself never invokes ACL reconciliation or storage preparation.
    response = client.post("/api/v1/cluster/nodes/node3/attach-storage")
    assert response.json()["status"] == "storage not attached"
    members = client.get("/api/v1/cluster").json()["members"]
    assert (
        next(m for m in members if m["name"] == "node3")["storage"]["error"]
        == "gateway unavailable"
    )
    unavailable[0] = False
    for _ in range(2):
        response = client.post("/api/v1/cluster/nodes/node3/attach-storage")
        assert response.json() == {"status": "attached"}
    pool = next(p for p in node3.list_pools() if p.name == "virtualstorage")
    assert pool.source == "172.16.12.106:/srv/gateway-exports/virtualstorage"
    assert client.delete("/api/v1/cluster/nodes/node3").status_code == 204
    assert changes[-1] == ("virtualstorage", "172.16.12.101", True)
    assert state == storage_state()  # no change to data-node placement
    assert client.delete("/api/v1/cluster/nodes/node2").status_code == 422


def test_attachment_does_not_replace_a_conflicting_pool(tmp_path, monkeypatch):
    env = Env(tmp_path)
    node3 = third(env)
    assert join(env.client, "node3", "compute", ADDRESS).status_code == 201
    node3.create_pool(
        PoolSpec(name="virtualstorage", type=PoolType.NFS, host="other", export="/data")
    )
    controller = StorageController(env.cluster, tmp_path / "runtime")
    monkeypatch.setattr(controller, "status", storage_state)
    monkeypatch.setattr(controller, "_client_acl", lambda *args, **kw: None)
    result = controller.attach_storage(env.cluster.member("node3"))
    assert result["status"] == "storage not attached"
    assert "different storage" in result["error"]
    assert next(p for p in node3.list_pools() if p.name == "virtualstorage").source == "other:/data"


def test_ha_allows_a_client_without_the_pool_and_skips_it(tmp_path):
    env = Env(tmp_path)
    env.add_shared_pool()
    third(env)
    join(env.client, "node3", "compute", ADDRESS)
    env.ha = HighAvailability(env.cluster, grace_s=90)
    uuid = env.create_vm("protected", pool="shared", node="node2")
    env.ha.set_enabled(uuid, True)
    beat(env)
    fail_node2(env)
    assert env.ha.moved[uuid]["to"] == "node1"


@pytest.mark.parametrize("ineligible", ["maintenance", "network", "source", "inactive", "offline"])
def test_ha_filters_targets_before_sorting_ram(tmp_path, ineligible):
    env = Env(tmp_path)
    env.add_shared_pool()
    node3 = third(env)
    node3.create_pool(PoolSpec(name="shared", type=PoolType.NFS, host="nas1", export="/vms"))
    join(env.client, "node3", "compute", ADDRESS)
    env.ha = HighAvailability(env.cluster, grace_s=90)
    uuid = env.create_vm("protected", pool="shared", node="node2")
    env.ha.set_enabled(uuid, True)
    beat(env)
    if ineligible == "maintenance":
        env.cluster.member("node3").maintenance = True
    elif ineligible == "network":
        node3._networks = {}
    elif ineligible == "source":
        node3._pools["shared"][0].host = "different"
    elif ineligible == "inactive":
        # FakeDriver pools are always active; simulate a reporting agent.
        original = node3.list_pools

        def inactive():
            rows = original()
            for p in rows:
                if p.name == "shared":
                    p.active = False
            return rows

        node3.list_pools = inactive
    else:
        env.agents.down.add(ADDRESS)
    fail_node2(env)
    if ineligible == "offline":
        assert not env.ha._eligible(
            next(m for m in env.cluster.members() if m.name == "node3"), env.ha.records[uuid]
        )
        assert uuid not in env.ha.moved  # losing two of four votes also loses quorum
    else:
        assert env.ha.moved[uuid]["to"] == "node1"


@pytest.mark.parametrize("ambiguous", [False, True])
def test_ha_tries_next_target_only_after_confirming_stopped(tmp_path, monkeypatch, ambiguous):
    env = Env(tmp_path)
    env.add_shared_pool()
    node3 = third(env)
    node3.create_pool(PoolSpec(name="shared", type=PoolType.NFS, host="nas1", export="/vms"))
    join(env.client, "node3", "compute", ADDRESS)
    env.ha = HighAvailability(env.cluster, grace_s=90)
    uuid = env.create_vm("protected", pool="shared", node="node2")
    env.ha.set_enabled(uuid, True)
    beat(env)
    start = node3.start_vm

    def failed(uuid):
        if ambiguous:
            start(uuid)
        raise InvalidState("start failed")

    monkeypatch.setattr(node3, "start_vm", failed)
    fail_node2(env)
    if ambiguous:
        assert env.node1.list_vms() == []
        assert node3.get_vm(uuid).state == "running"
        assert env.ha.records[uuid]["uncertain_start"] == "node3"
    else:
        assert env.ha.moved[uuid]["to"] == "node1"
        assert node3.list_vms() == []


def test_license_counts_offline_computes_and_blocks_join(tmp_path, monkeypatch):
    env = Env(tmp_path)
    third(env)
    env.agents.down.add("http://node2:8007")
    env.clock.now += 30
    env.cluster.refresh()
    settings = env.client.app.state.settings
    assert settings.node_count() == 2
    settings.data["license"] = {"present": True}
    monkeypatch.setattr(settings, "license", lambda: {"nodes": 2})
    response = join(env.client, "node3", "compute", ADDRESS)
    assert response.status_code == 403
    assert "License" in response.json()["detail"]
    assert len(env.cluster.compute_members(healthy_only=False)) == 2
    monkeypatch.setattr(settings, "license", lambda: {"nodes": 3})
    assert join(env.client, "node3", "compute", ADDRESS).status_code == 201


@pytest.mark.parametrize(
    "fstype,allowed",
    [("ext4", False), ("nfs4", True), ("nfs", True), ("ceph", True), ("fuse.glusterfs", True)],
)
def test_leader_requires_shared_filesystem(tmp_path, monkeypatch, fstype, allowed):
    monkeypatch.setattr(
        "ibhics.manager.leader.subprocess.run",
        lambda *args, **kw: SimpleNamespace(returncode=0, stdout=fstype),
    )
    leader = Leadership(tmp_path / "state", "node3", "172.16.12.101", require_shared=True)
    assert leader.try_acquire() is allowed
    if not allowed:
        assert not leader.shared.exists()
    if leader.fd is not None:
        import os

        os.close(leader.fd)


def test_active_keeps_running_through_a_slow_mount_check(tmp_path, monkeypatch):
    # Live: an exportfs during a node join made findmnt slow on the active
    # manager, which stepped down and lost the join. Only acquisition checks it.
    leader = Leadership(tmp_path, "node1", "172.16.12.104", require_shared=True)
    monkeypatch.setattr(leader, "on_shared_mount", lambda: True)
    assert leader.try_acquire()
    monkeypatch.setattr(leader, "on_shared_mount", lambda: False)
    stopped = []
    Replicator(leader, [], on_replaced=lambda: stopped.append(True)).step()
    assert stopped == []
    import os

    os.close(leader.fd)


def test_ha_requires_one_target_with_all_disk_pools(tmp_path):
    env = Env(tmp_path)
    env.add_shared_pool()
    node3 = third(env)
    join(env.client, "node3", "compute", ADDRESS)
    for driver in (env.node2, node3):
        driver.create_pool(PoolSpec(name="extra", type=PoolType.NFS, host="nas1", export="/extra"))
    env.ha = HighAvailability(env.cluster)
    response = env.client.post(
        "/api/v1/vms",
        json={
            "name": "two-disks",
            "node": "node2",
            "disks": [{"size_gb": 1, "pool": "shared"}, {"size_gb": 1, "pool": "extra"}],
        },
    )
    assert response.status_code == 201, response.text
    uuid = response.json()["uuid"]
    with pytest.raises(InvalidState, match="another compute node"):
        env.ha.set_enabled(uuid, True)  # each target has only one of the two pools
    env.node1.create_pool(PoolSpec(name="extra", type=PoolType.NFS, host="nas1", export="/extra"))
    env.ha.set_enabled(uuid, True)
    assert uuid in env.ha.enabled


def test_unknown_start_state_blocks_future_targets_and_survives_restart(tmp_path, monkeypatch):
    env = Env(tmp_path)
    env.add_shared_pool()
    node3 = third(env)
    node3.create_pool(PoolSpec(name="shared", type=PoolType.NFS, host="nas1", export="/vms"))
    join(env.client, "node3", "compute", ADDRESS)
    path = tmp_path / "ha.json"
    env.ha = HighAvailability(env.cluster, state_path=path, grace_s=90)
    uuid = env.create_vm("protected", pool="shared", node="node2")
    env.ha.set_enabled(uuid, True)
    beat(env)

    def failed(*args):
        raise RuntimeError("response lost")

    monkeypatch.setattr(node3, "start_vm", failed)
    monkeypatch.setattr(node3, "get_vm", failed)
    monkeypatch.setattr(node3, "list_vms", lambda: [])
    fail_node2(env)
    assert env.ha.records[uuid]["uncertain_start"] == "node3"
    env.ha = HighAvailability(env.cluster, state_path=path, grace_s=90)
    beat(env, 120)
    assert env.node1.list_vms() == []
    assert env.ha.records[uuid]["uncertain_start"] == "node3"


def test_leader_does_not_trust_an_inherited_lock_on_a_local_mount(tmp_path, monkeypatch):
    monkeypatch.setenv("IBHICS_LEADER_FD", "123")
    leader = Leadership(tmp_path, "node3", "172.16.12.101", require_shared=True)
    monkeypatch.setattr(leader, "on_shared_mount", lambda: False)
    assert not leader.try_acquire()
    assert not (tmp_path / "leader.json").exists()


@pytest.mark.parametrize(
    "result",
    [
        None,
        {"live_applied": None, "pending": []},
        {"live_applied": "node1", "pending": [{"error": "maintenance window"}]},
    ],
)
def test_attachment_requires_confirmed_live_acl(tmp_path, monkeypatch, result):
    env = Env(tmp_path)
    third(env)
    assert join(env.client, "node3", "compute", ADDRESS).status_code == 201
    controller = StorageController(env.cluster, tmp_path / "runtime")
    monkeypatch.setattr(controller, "status", storage_state)
    monkeypatch.setattr(StorageController, "update_clients", lambda *args, **kwargs: result)
    attached = controller.attach_storage(env.cluster.member("node3"))
    assert attached["status"] == "storage not attached"
    assert "ACL reconciliation is pending" in attached["error"]
