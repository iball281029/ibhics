"""Manager-only runtime identities, reservations, propagation and takeover regressions."""

import json
import sqlite3
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from test_migration import Env

from ibhics.backup import BackupTarget, TargetType
from ibhics.cluster import NodeUnavailable
from ibhics.hypervisor import NetworkSpec, PoolInfo, PoolType
from ibhics.hypervisor.containers import ContainerSpec
from ibhics.hypervisor.edge import FirewallRule
from ibhics.hypervisor.fake import FakeDriver
from ibhics.importer import Source, SourceType, SourceVM
from ibhics.manager import create_app
from ibhics.manager.__main__ import _state_files
from ibhics.manager.backups import BackupManager
from ibhics.manager.edge import EdgeManager
from ibhics.manager.imports import ImportManager, NotEnoughSpace
from ibhics.manager.leader import replicate, restore


def storage(shared=True, name="virtualstorage", free=100):
    return PoolInfo(
        name,
        PoolType.NFS if shared else PoolType.DIR,
        True,
        free,
        0,
        free,
        "172.16.12.106:/srv/gateway-exports/virtualstorage" if shared else "/local",
    )


def cluster_with_pools(shared=True, count=2):
    members = []
    for i in range(count):
        info = storage(shared)
        driver = NS(list_pools=lambda p=info: [p], pool_path=lambda n: "/mnt/ibhics/virtualstorage")
        members.append(NS(name=f"node{i + 1}", driver=driver, backups=Mock(), imports=Mock()))
    cluster = NS(
        compute_members=lambda: members,
        member=lambda n: next(m for m in members if m.name == n),
        all_vms=lambda: [],
        require_quorum=lambda: None,
    )
    return cluster, members


@pytest.mark.parametrize("by_pool", [True, False])
@pytest.mark.parametrize("count", [1, 2])
def test_old_local_target_on_virtualstorage_runtime_only(tmp_path, by_pool, count):
    cluster, members = cluster_with_pools(count=count)
    path = tmp_path / "backup.json"
    original = {
        "targets": [
            {
                "name": "vStorage",
                "type": "local",
                "path": "/mnt/ibhics/virtualstorage/backup/vStorage",
            }
        ],
        "policies": [],
    }
    if by_pool:
        original["targets"][0]["pool"] = "virtualstorage"
    path.write_text(json.dumps(original))
    manager = BackupManager(cluster, state_path=path)
    manager.load()
    target = manager.target("vStorage")
    before = target.to_dict()
    point = NS(id="web/2026-01-01T000000")
    for member in members:
        member.backups.list.return_value = [point]
        member.backups.usage.return_value = {"free_bytes": 100, "capacity_scope": member.name}
    assert manager.effective_shared(target)
    assert manager.list_backups(target.name) == [(None, point)]
    usage = manager.usage(target.name)
    assert len(usage) == 1 and usage[0]["storage_id"].startswith("nfs:")
    assert usage[0]["repository_id"].endswith(":backup/vStorage")
    assert sum(m.backups.usage.call_count for m in members) == 1
    # Execute the restore closure against a fake backup client only.
    manager._submit = lambda job, work: work()
    members[-1].backups.restore.return_value = NS(uuid="restored")
    job = manager.start_restore(target.name, "web@20260101T000000Z", node=members[-1].name)
    assert job.node == members[-1].name
    members[-1].backups.restore.assert_called_once()
    assert target.to_dict() == before and not target.shared
    assert json.loads(path.read_text()) == original  # no runtime migration/write
    manager._save()
    saved = json.loads(path.read_text())["targets"][0]
    assert saved == before and "shared" not in saved and "storage_id" not in saved


@pytest.mark.parametrize("count", [1, 2])
def test_real_local_repository_keeps_each_node_and_restore_constraint(count):
    cluster, members = cluster_with_pools(shared=False, count=count)
    manager = BackupManager(cluster)
    target = manager.add_target(BackupTarget("local", TargetType.LOCAL, pool="virtualstorage"))
    point = NS(id="same-id")
    for member in members:
        member.backups.list.return_value = [point]
        member.backups.usage.return_value = {"free_bytes": 100}
    assert not manager.effective_shared(target)
    assert manager.list_backups("local") == [(m.name, point) for m in members]
    assert len(manager.usage("local")) == count
    with pytest.raises(ValueError, match="source_node"):
        manager.start_restore("local", "web@20260101T000000Z", node=members[-1].name)
    manager._submit = lambda job, work: None
    assert (
        manager.start_restore(
            "local", "web@20260101T000000Z", node=members[-1].name, source_node="node1"
        ).node
        == "node1"
    )


def test_shared_repository_falls_back_and_excludes_unmounted_restore_node():
    cluster, members = cluster_with_pools(count=3)
    members[-1].driver.list_pools = lambda: []
    manager = BackupManager(cluster)
    manager.add_target(BackupTarget("repo", TargetType.LOCAL, pool="virtualstorage"))
    members[0].backups.list.side_effect = NodeUnavailable("node1", "offline")
    members[0].backups.usage.side_effect = NodeUnavailable("node1", "offline")
    members[1].backups.list.return_value = [NS(id="one")]
    members[1].backups.usage.return_value = {"free_bytes": 100}
    assert manager.list_backups("repo")[0][1].id == "one"
    assert [r["node"] for r in manager.usage("repo")] == ["node2"]
    with pytest.raises(ValueError, match="cannot access"):
        manager.start_restore("repo", "web@20260101T000000Z", node="node3")


def test_nested_local_mount_and_path_boundary_stay_local():
    cluster, members = cluster_with_pools(count=1)
    local = storage(False, name="nested")
    members[0].driver.list_pools = lambda: [storage(), local]
    members[0].driver.pool_path = lambda name: (
        "/mnt/ibhics/virtualstorage" + ("/nested" if name == "nested" else "")
    )
    manager = BackupManager(cluster)
    for path in ["/mnt/ibhics/virtualstorage-other/repo", "/mnt/ibhics/virtualstorage/nested/repo"]:
        assert not manager.effective_shared(BackupTarget("repo", TargetType.LOCAL, path=path))


def test_target_api_reports_effective_shared_without_mutation(tmp_path):
    driver = FakeDriver(demo_console=False)
    driver.list_pools = lambda: [storage()]
    driver.pool_path = lambda name: "/mnt/ibhics/virtualstorage"
    app = create_app(driver)
    target = BackupTarget(
        "vStorage", TargetType.LOCAL, path="/mnt/ibhics/virtualstorage/backup/vStorage"
    )
    app.state.backups.add_target(target)
    row = TestClient(app).get("/api/v1/backup/targets").json()[0]
    assert row["shared"] is True and row["type"] == "local"
    assert not target.shared


class Queued:
    def submit(self, work):
        self.work = work


@pytest.mark.parametrize("shared", [True, False])
@pytest.mark.parametrize("overrides", [True, False])
def test_import_reserves_by_storage_identity(shared, overrides):
    cluster, members = cluster_with_pools(shared=shared)
    manager = ImportManager(
        cluster,
        discover=lambda s: [SourceVM(ref="vm", name="vm", disks_gb=[30 if overrides else 60])],
        executor=Queued(),
    )
    manager.add_source(Source("source", SourceType.OVA, path="/source"))
    kwargs = {"disks": [{"pool": "virtualstorage", "size_gb": 30}]} if overrides else {}
    first = manager.start(
        "source", "vm", name="first", node="node1", pool="virtualstorage", **kwargs
    )
    if shared:
        with pytest.raises(NotEnoughSpace, match="queued/running"):
            manager.start(
                "source", "vm", name="second", node="node2", pool="virtualstorage", **kwargs
            )
        first.state = "done"
    second = manager.start(
        "source", "vm", name="second", node="node2", pool="virtualstorage", **kwargs
    )
    assert second.state == "queued"
    assert len(manager.jobs()) == 2


def test_single_node_import_unchanged_and_cancel_releases_reservation():
    cluster, _ = cluster_with_pools(shared=False, count=1)
    manager = ImportManager(
        cluster,
        discover=lambda s: [SourceVM(ref="vm", name="vm", disks_gb=[60])],
        executor=Queued(),
    )
    manager.add_source(Source("source", SourceType.OVA, path="/source"))
    job = manager.start("source", "vm", name="one", node="node1", pool="virtualstorage")
    manager.cancel(job.id)
    assert (
        manager.start("source", "vm", name="two", node="node1", pool="virtualstorage").state
        == "queued"
    )


def test_firewall_retries_failed_node_unchanged_policy_and_network_union():
    cluster, members = cluster_with_pools()
    for index, member in enumerate(members):
        member.driver.list_networks = lambda i=index: [NS(name=f"net{i}")]
        member.driver.apply_edge = Mock()
    members[1].driver.apply_edge.side_effect = NodeUnavailable("node2", "offline")
    edge = EdgeManager(cluster, clock=lambda: 0)
    rules = [FirewallRule("allow", "allow", "net1", "any")]
    edge.set_rules(rules, safe=True)
    assert edge.view()["pending_confirm_seconds"] == 60
    assert edge._networks() == {"net0", "net1"}
    members[1].driver.apply_edge.side_effect = None
    assert edge.refresh()
    assert members[0].driver.apply_edge.call_count == 1
    assert members[1].driver.apply_edge.call_count == 2
    assert not edge.refresh()
    assert edge.config.rules == rules


@pytest.mark.parametrize("node", ["node1", "node2"])
@pytest.mark.parametrize("extra_nic", [False, True])
def test_container_network_prevents_delete_but_allows_vlan_change(tmp_path, node, extra_nic):
    env = Env(tmp_path)
    assert (
        env.client.post("/api/v1/networks", json={"name": "ctnet", "vlan": 18}).status_code == 201
    )
    driver = env.node1 if node == "node1" else env.node2
    driver.containers().create(
        ContainerSpec(
            "ct",
            network="default" if extra_nic else "ctnet",
            nics=[{"network": "ctnet", "ip": "dhcp", "gateway": "", "mac": ""}]
            if extra_nic
            else [],
        )
    )
    response = env.client.delete("/api/v1/networks/ctnet")
    assert response.status_code == 409 and "Container" in response.text
    response = env.client.put("/api/v1/networks/ctnet", json={"name": "ctnet", "vlan": 19})
    assert response.status_code == 200, response.text
    for d in [env.node1, env.node2]:
        assert next(n for n in d.list_networks() if n.name == "ctnet").vlan == 19


def test_takeover_paths_and_optional_missing_files(tmp_path, monkeypatch):
    args = Namespace(
        **{
            key: tmp_path / key
            for key in [
                "state_file",
                "backup_state_file",
                "users_file",
                "groups_file",
                "migrate_state_file",
            ]
        }
    )
    monkeypatch.setenv("IBHICS_USAGE_FILE", str(tmp_path / "custom.sqlite3"))
    files = _state_files(args)
    assert Path("/var/lib/ibhics/edge.json") in files
    assert Path("/var/lib/ibhics/networks-deleted.json") in files
    assert Path("/var/lib/ibhics/networks.json") in files
    assert tmp_path / "custom.sqlite3" in files
    assert "pool-labels.json" not in {p.name for p in files}
    shared = tmp_path / "shared"
    assert replicate([tmp_path / "missing.json"], shared, {}) == 0
    assert restore([tmp_path / "missing.json"], shared, tmp_path) == []
    monkeypatch.delenv("IBHICS_USAGE_FILE")
    assert Path("/var/lib/ibhics/usage.sqlite3") in _state_files(args)


def test_takeover_sqlite_wal_updates_and_existing_destination(tmp_path):
    path = tmp_path / "usage.sqlite3"
    shared = tmp_path / "shared"
    seen = {}
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("CREATE TABLE usage (value INTEGER)")
        db.commit()
        assert replicate([path], shared, seen) == 1
        before = path.stat()
        db.execute("INSERT INTO usage VALUES (42)")
        db.commit()
        assert path.stat().st_mtime_ns == before.st_mtime_ns
        assert replicate([path], shared, seen) == 1
        assert replicate([path], shared, seen) == 0
        destination = tmp_path / "standby" / path.name
        destination.parent.mkdir()
        with sqlite3.connect(destination) as old:
            old.execute("PRAGMA journal_mode=WAL")
            old.execute("CREATE TABLE stale (value INTEGER)")
            old.commit()
            assert restore([destination], shared, tmp_path) == [path.name]
            assert old.execute("SELECT value FROM usage").fetchall() == [(42,)]
        fresh = tmp_path / "new" / path.name
        assert restore([fresh], shared, tmp_path) == [path.name]
        with sqlite3.connect(fresh) as copied:
            assert copied.execute("SELECT value FROM usage").fetchall() == [(42,)]


@pytest.mark.parametrize("state", ["queued", "running"])
def test_import_reserves_shared_pool_aliases(state):
    cluster, members = cluster_with_pools()
    # Two names are attachments of the same export, including scratch space.
    for member in members:
        member.driver.list_pools = lambda: [storage(name="a"), storage(name="b")]
    manager = ImportManager(
        cluster,
        discover=lambda source: [SourceVM(ref="vm", name="vm", disks_gb=[30])],
        executor=Queued(),
    )
    manager.add_source(Source("source", SourceType.OVA, path="/source"))
    first = manager.start("source", "vm", name="one", node="node1", pool="a")
    first.state = state
    with pytest.raises(NotEnoughSpace, match="queued/running"):
        manager.start(
            "source",
            "vm",
            name="two",
            node="node2",
            pool="a",
            disks=[{"pool": "b", "size_gb": 40}],
        )


def test_firewall_retry_errors_and_safe_rollback():
    cluster, members = cluster_with_pools()
    for member in members:
        member.driver.list_networks = lambda: [NS(name="default")]
        member.driver.apply_edge = Mock()
    now = [0]
    edge = EdgeManager(cluster, clock=lambda: now[0])
    edge.push()
    members[1].driver.apply_edge.side_effect = RuntimeError("temporary agent failure")
    edge.config.rules = [FirewallRule("deny", "deny", "any", "any")]
    assert edge.refresh()
    assert "node2" not in edge._applied
    members[1].driver.apply_edge.side_effect = None
    assert edge.refresh()
    assert members[0].driver.apply_edge.call_args.args[1] is False
    assert members[1].driver.apply_edge.call_args.args[1] is False
    previous = edge.config.to_dict()
    edge.set_rules([], safe=True)
    now[0] = 59
    edge.refresh()
    assert edge.config.rules == []
    now[0] = 60
    edge.refresh()
    assert edge.config.to_dict() == previous
    assert all(value[0] == previous for value in edge._applied.values())


def test_network_guard_single_node_container():
    driver = FakeDriver(demo_console=False)
    driver.create_network(NetworkSpec("ctnet", 18))
    driver.containers().create(ContainerSpec("ct", network="ctnet"))
    client = TestClient(create_app(driver))
    assert client.delete("/api/v1/networks/ctnet").status_code == 409
    assert (
        client.put("/api/v1/networks/ctnet", json={"name": "ctnet", "vlan": 19}).status_code == 200
    )


def test_real_repository_api_legacy_file_and_cross_node_restore(tmp_path):
    from test_migration import Inline

    env = Env(tmp_path)
    env.add_shared_pool()
    path = tmp_path / "backup.json"
    path.write_text(
        json.dumps(
            {
                "targets": [
                    {
                        "name": "vStorage",
                        "type": "local",
                        "pool": "shared",
                        "path": str(tmp_path / "repository"),
                    }
                ],
                "policies": [],
            }
        )
    )
    manager = BackupManager(env.cluster, state_path=path, executor=Inline())
    manager.guard_path = tmp_path / "upgrade.guard"
    manager.load()
    env.client = TestClient(create_app(env.cluster, backups=manager))
    uuid = env.create_vm("original", start=False)
    env.node1.write_disk(uuid, 0, 0, b"cluster repository data")
    response = env.client.post(f"/api/v1/vms/{uuid}/backup", json={"target": "vStorage"})
    assert response.status_code == 202, response.text
    assert response.json()["state"] == "done", response.text
    points = env.client.get("/api/v1/backup/targets/vStorage/backups").json()
    assert len(points) == 1 and points[0]["node"] is None
    usage = env.client.get("/api/v1/backup/targets/vStorage/usage").json()
    assert len(usage) == 1 and usage[0]["storage_id"].startswith("nfs:")
    response = env.client.post(
        f"/api/v1/backup/targets/vStorage/backups/{points[0]['id']}/restore",
        json={"name": "recovered", "node": "node2"},
    )
    assert response.status_code == 202, response.text
    restored = response.json()
    assert restored["state"] == "done" and restored["node"] == "node2", response.text
    assert env.node2.read_disk(restored["result"], 0).startswith(b"cluster repository data")
    assert json.loads(path.read_text())["targets"][0]["type"] == "local"


def test_local_pending_import_admission_keeps_legacy_behavior():
    cluster, _ = cluster_with_pools(shared=False, count=1)
    manager = ImportManager(
        cluster,
        discover=lambda source: [SourceVM(ref="vm", name="vm", disks_gb=[60])],
        executor=Queued(),
    )
    manager.add_source(Source("source", SourceType.OVA, path="/source"))
    for name in ["one", "two"]:
        assert (
            manager.start("source", "vm", name=name, node="node1", pool="virtualstorage").state
            == "queued"
        )


@pytest.mark.parametrize("shared", [True, False])
def test_container_restore_runtime_shared_and_repository_operations(shared):
    cluster, members = cluster_with_pools(shared=shared, count=3)
    cluster.require_in_service = Mock()
    members[-1].driver.list_pools = lambda: []
    manager = BackupManager(cluster)
    target = manager.add_target(BackupTarget("repo", TargetType.LOCAL, pool="virtualstorage"))
    manager._submit = lambda job, work: work()
    members[1].backups.restore_container.return_value = NS(spec=NS(name="restored"))
    if shared:
        job = manager.start_container_restore(
            "repo", "ct@20260101T000000Z", "restored", node="node2"
        )
        assert job.node == "node2" and job.entity_type == "container"
        members[1].backups.restore_container.assert_called_once()
        with pytest.raises(ValueError, match="cannot access"):
            manager.start_container_restore("repo", "ct@20260101T000000Z", "bad", node="node3")
        manager.evidence("repo", "ct@20260101T000000Z")
        manager.delete_backup("repo", "ct@20260101T000000Z")
        members[0].backups.evidence.assert_called_once()
        members[0].backups.delete.assert_called_once()
    else:
        with pytest.raises(ValueError, match="source node"):
            manager.start_container_restore(
                "repo", "ct@20260101T000000Z", "bad", node="node2", source_node="node1"
            )
        assert (
            manager.start_container_restore(
                "repo", "ct@20260101T000000Z", "restored", node="node2", source_node="node2"
            ).node
            == "node2"
        )
    assert not target.shared
