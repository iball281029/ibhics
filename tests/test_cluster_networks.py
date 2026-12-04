"""Desired state, offline convergence and transactions through real agent transport."""

import json
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from test_migration import Env

from ibhics.hypervisor import InvalidState, NetworkSpec, VMState
from ibhics.hypervisor.containers import ContainerSpec
from ibhics.manager import create_app


@pytest.fixture
def env(tmp_path):
    env = Env(tmp_path)
    env.client = TestClient(create_app(env.cluster, edge_state=tmp_path / "edge.json"))
    return env


def net(env, name="service"):
    return next(n for n in env.client.get("/api/v1/networks").json() if n["name"] == name)


def add(env):
    r = env.client.post("/api/v1/networks", json={"name": "service", "vlan": 101})
    assert r.status_code == 201, r.text


def offline(env):
    member = next(m for m in env.cluster.members() if m.name == "node2")
    member.last_seen = -100
    return member


def online(env, member):
    member.last_seen = env.clock()


def guests(driver):
    from ibhics.hypervisor import DiskSpec, NicSpec, VMSpec

    v = driver.create_vm(
        VMSpec(name="web", disks=[DiskSpec(size_gb=1)], nics=[NicSpec(network="service")])
    )
    driver.start_vm(v.uuid)
    driver.containers().create(ContainerSpec("ct", network="service"))
    driver.containers().action("ct", "start")
    return v.uuid


def test_bootstrap_union_read_only_and_persist(env, tmp_path, monkeypatch):
    env.node1.create_network(NetworkSpec("VLAN10", 10))
    env.node2.create_network(NetworkSpec("vlan123", 123))
    env.node2.create_network(NetworkSpec("VLAN10", 11))
    for d in (env.node1, env.node2):
        for method in ("create_network", "delete_network", "retag_network", "rename_network"):
            monkeypatch.setattr(d, method, Mock(side_effect=AssertionError("read only")))
    rows = env.client.get("/api/v1/networks").json()
    assert {n["name"] for n in rows} == {"default", "VLAN10", "vlan123"}
    assert net(env, "VLAN10")["drift"] == [
        {"node": "node2", "problem": "VLAN differs from desired"}
    ]
    state = json.loads((tmp_path / "networks.json").read_text())
    assert state["VLAN10"]["revision"] == 1
    assert state["vlan123"]["vlan"] == 123
    assert net(env, "default")["bridge"] == "br0"


def test_matching_upgrade_and_repeated_reconcile_no_writes(env, monkeypatch):
    for d in (env.node1, env.node2):
        d.create_network(NetworkSpec("VLAN10", 10))
        d.create_network(NetworkSpec("vlan123", 123))
        for method in ("create_network", "delete_network", "retag_network", "rename_network"):
            monkeypatch.setattr(d, method, Mock(side_effect=AssertionError("no mutations")))
    before = env.client.get("/api/v1/networks").json()
    assert env.client.app.state.sync_networks() == []
    assert env.client.get("/api/v1/networks").json() == before
    assert all(not n["drift"] for n in before)


def test_offline_retag_converges_and_survives_restart(env, tmp_path):
    add(env)
    member = offline(env)
    r = env.client.put("/api/v1/networks/service", json={"name": "service", "vlan": 102})
    assert r.status_code == 200, r.text
    assert net(env)["revision"] == 2
    assert net(env)["drift"]
    assert env.node2.list_networks()[-1].vlan == 101
    env.client = TestClient(create_app(env.cluster, edge_state=tmp_path / "edge.json"))
    online(env, member)
    env.client.app.state.sync_networks()
    assert env.node2.list_networks()[-1].vlan == 102
    assert net(env)["drift"] == []


@pytest.mark.parametrize("busy", [False, True])
def test_offline_delete_tombstone_or_drift(env, busy):
    add(env)
    if busy:
        guests(env.node2)
    member = offline(env)
    assert env.client.delete("/api/v1/networks/service").status_code == 204
    online(env, member)
    response = env.client.post("/api/v1/networks/service/sync")
    assert response.status_code == 200, response.text
    assert bool(response.json()["drift"]) == busy
    names = [n["name"] for n in env.client.get("/api/v1/networks").json()]
    assert ("service" in names) == busy
    if busy:
        assert "deleted" in net(env)["drift"][0]["problem"]
        assert env.node2.containers().get("ct").state == "running"


def test_external_network_adopted(env, tmp_path):
    env.client.get("/api/v1/networks")
    env.node2.create_network(NetworkSpec("external", 222))
    env.client.app.state.sync_networks()
    assert net(env, "external")["nodes"] == ["node1", "node2"]
    assert json.loads((tmp_path / "networks.json").read_text())["external"]["vlan"] == 222


def test_running_consumers_retag_without_stop(env, monkeypatch):
    add(env)
    ids = [guests(d) for d in (env.node1, env.node2)]
    for d in (env.node1, env.node2):
        monkeypatch.setattr(d, "stop_vm", Mock(side_effect=AssertionError("must not stop")))
        monkeypatch.setattr(
            d.containers(), "action", Mock(side_effect=AssertionError("must not stop"))
        )
    r = env.client.put("/api/v1/networks/service", json={"name": "service", "vlan": 200})
    assert r.status_code == 200, r.text
    for d, uuid in zip((env.node1, env.node2), ids, strict=True):
        assert d.get_vm(uuid).state == VMState.RUNNING
        assert d.containers().get("ct").state == "running"
        assert (
            next(
                n for n in d.list_networks() if n.name == d.get_vm(uuid).spec.nics[0].network
            ).bridge
            == "ibr200"
        )
        assert (
            next(
                n for n in d.list_networks() if n.name == d.containers().get("ct").spec.network
            ).bridge
            == "ibr200"
        )


@pytest.mark.parametrize("rename", [False, True])
def test_failure_rolls_back_all_nodes_and_consumers(env, monkeypatch, tmp_path, rename):
    add(env)
    ids = [guests(d) for d in (env.node1, env.node2)]
    before = (tmp_path / "networks.json").read_text()
    monkeypatch.setattr(
        env.node2, "retag_network", Mock(side_effect=InvalidState("injected retag failure"))
    )
    r = env.client.put(
        "/api/v1/networks/service", json={"name": "renamed" if rename else "service", "vlan": 200}
    )
    assert r.status_code == 409, r.text
    assert (tmp_path / "networks.json").read_text() == before
    for d, uuid in zip((env.node1, env.node2), ids, strict=True):
        assert d.get_vm(uuid).spec.nics[0].network == "service"
        assert d.get_vm(uuid).state == VMState.RUNNING
        assert d.containers().get("ct").spec.network == "service"
        assert d.list_networks()[-1].bridge == "ibr101"


def test_rename_then_retag_with_consumers_and_tombstone(env, monkeypatch, tmp_path):
    add(env)
    ids = [guests(d) for d in (env.node1, env.node2)]
    calls = []
    for i, d in enumerate((env.node1, env.node2)):
        for method in ("rename_network", "retag_network"):
            original = getattr(d, method)

            def wrapped(*args, fn=original, method=method, i=i):
                calls.append((i, method))
                return fn(*args)

            monkeypatch.setattr(d, method, wrapped)
    r = env.client.put("/api/v1/networks/service", json={"name": "renamed", "vlan": 200})
    assert r.status_code == 200, r.text
    assert [m for _, m in calls] == [
        "rename_network",
        "rename_network",
        "retag_network",
        "retag_network",
    ]
    assert "service" in json.loads((tmp_path / "networks-deleted.json").read_text())
    for d, uuid in zip((env.node1, env.node2), ids, strict=True):
        assert d.get_vm(uuid).spec.nics[0].network == "renamed"
        assert d.containers().get("ct").spec.network == "renamed"
        assert d.containers().get("ct").state == "running"


def test_offline_rename_moves_consumers_on_return(env):
    add(env)
    uuid = guests(env.node2)
    member = offline(env)
    assert (
        env.client.put(
            "/api/v1/networks/service", json={"name": "renamed", "vlan": 200}
        ).status_code
        == 200
    )
    online(env, member)
    env.client.app.state.sync_networks()
    assert env.node2.get_vm(uuid).spec.nics[0].network == "renamed"
    assert env.node2.containers().get("ct").spec.network == "renamed"
    assert env.node2.list_networks()[-1].vlan == 200


def test_guards_duplicate_default_delete_and_firewall(env):
    add(env)
    assert (
        env.client.post("/api/v1/networks", json={"name": "other", "vlan": 102}).status_code == 201
    )
    assert (
        env.client.put(
            "/api/v1/networks/service", json={"name": "service", "vlan": 102}
        ).status_code
        == 409
    )
    assert (
        env.client.put(
            "/api/v1/networks/default", json={"name": "default", "vlan": 200}
        ).status_code
        == 409
    )
    assert env.client.delete("/api/v1/networks/default").status_code == 409
    guests(env.node1)
    assert env.client.delete("/api/v1/networks/service").status_code == 409
    r = env.client.put(
        "/api/v1/edge/rules", json=[{"name": "deny", "action": "deny", "src": "service"}]
    )
    assert r.status_code == 200, r.text
    r = env.client.put("/api/v1/networks/service", json={"name": "renamed", "vlan": 101})
    assert r.status_code == 409 and "firewall" in r.text


def test_scheduler_first_bootstrap_does_not_modify_nodes(env, monkeypatch):
    env.node1.create_network(NetworkSpec("service", 101))
    env.node2.create_network(NetworkSpec("service", 102))
    retag = Mock(side_effect=AssertionError("must not retag during bootstrap"))
    monkeypatch.setattr(env.node2, "retag_network", retag)
    assert env.client.app.state.sync_networks() == []
    retag.assert_not_called()
    assert net(env)["vlan"] == 101
    assert env.node2.list_networks()[-1].vlan == 102


def test_persistence_failure_restores_networks_and_tombstones(env, monkeypatch, tmp_path):
    from pathlib import Path

    add(env)
    before = (tmp_path / "networks.json").read_text()
    original = Path.replace
    failed = False

    def fail(path, target):
        nonlocal failed
        if Path(target) == tmp_path / "networks.json" and not failed:
            failed = True
            raise OSError("injected state persistence failure")
        return original(path, target)

    monkeypatch.setattr(Path, "replace", fail)
    client = TestClient(env.client.app, raise_server_exceptions=False)
    r = client.put("/api/v1/networks/service", json={"name": "renamed", "vlan": 200})
    assert r.status_code == 500
    assert (tmp_path / "networks.json").read_text() == before
    assert json.loads((tmp_path / "networks-deleted.json").read_text()) == []
    for d in (env.node1, env.node2):
        assert d.list_networks()[-1].name == "service"
        assert d.list_networks()[-1].bridge == "ibr101"
    assert not net(env)["drift"]


def test_rename_back_after_online_convergence(env):
    add(env)
    for name, target in [("service", "renamed"), ("renamed", "service")]:
        r = env.client.put(f"/api/v1/networks/{name}", json={"name": target, "vlan": 101})
        assert r.status_code == 200, r.text
    assert net(env)["vlan"] == 101
