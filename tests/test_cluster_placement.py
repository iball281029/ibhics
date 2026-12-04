"""Placement uses shared identities while keeping local and single-node behavior."""

from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_migration import Env, Inline
from test_p2v import inventory

from ibhics.cluster import Cluster
from ibhics.hypervisor import CloneSpec, DiskSpec, VMNotFound, VMSpec, VMState
from ibhics.hypervisor.fake import FakeDriver
from ibhics.importer import SourceVM
from ibhics.importer.node import NodeImport
from ibhics.manager import create_app
from ibhics.manager.deploys import DeployManager
from ibhics.manager.imports import PHYSICAL, UPLOADS, ImportManager
from ibhics.manager.p2v import P2VSessions


@pytest.fixture
def env(tmp_path):
    env = Env(tmp_path)
    env.deploys = DeployManager(env.cluster, executor=Inline())
    env.client = TestClient(create_app(env.cluster, migrations=env.migrations, deploys=env.deploys))
    return env


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("power_on", [False, True])
def test_shared_deploy_auto_moves_without_copy(env, monkeypatch, linked, power_on):
    env.add_shared_pool()
    uuid = env.create_vm("template", pool="shared", start=False)
    env.node1.set_template(uuid, True)
    moves = []
    migrate = env.node1.migrate_vm

    def record(*args):
        moves.append(args)
        return migrate(*args)

    monkeypatch.setattr(env.node1, "migrate_vm", record)
    job = env.deploys.start(uuid, CloneSpec(name="new", linked=linked), power_on)
    assert job.state == "done", job.error
    assert (job.source_node, job.node, env.where(job.result)) == ("node1", "node2", "node2")
    assert moves[0][2] is False
    assert env.node2.get_vm(job.result).state == (VMState.RUNNING if power_on else VMState.STOPPED)
    with pytest.raises(VMNotFound):
        env.node1.get_vm(job.result)
    if linked:
        assert env.node2.get_vm(job.result).spec.linked_to == uuid
        assert env.client.delete(f"/api/v1/vms/{uuid}").status_code == 409


def test_local_deploy_and_invalid_explicit_node(env):
    uuid = env.create_vm("source", start=False)
    job = env.deploys.start(uuid, CloneSpec(name="local"))
    assert job.state == "done" and job.node == "node1"
    response = env.client.post(f"/api/v1/vms/{uuid}/clone", json={"name": "bad", "node": "node2"})
    assert response.status_code == 400
    assert "must run on node1" in response.json()["detail"]


def test_local_backing_prevents_linked_cross_node_even_with_shared_destination(env):
    env.add_shared_pool()
    uuid = env.create_vm("template", start=False)
    env.node1.set_template(uuid, True)
    with pytest.raises(ValueError, match="linked clone.*disks stay"):
        env.deploys.start(uuid, CloneSpec(name="bad", linked=True, pool="shared"), node="node2")
    with pytest.raises(ValueError, match="backing files"):
        env.deploys.start(uuid, CloneSpec(name="bad-backing", linked=True), node="node2")
    job = env.deploys.start(uuid, CloneSpec(name="full", pool="shared"), node="node2")
    assert job.state == "done" and env.where(job.result) == "node2"


def test_migration_failure_preserves_stopped_clone_on_source(env, monkeypatch):
    env.add_shared_pool()
    uuid = env.create_vm("source", pool="shared", start=False)

    def fail(*args):
        raise RuntimeError("transport unavailable")

    monkeypatch.setattr(env.node1, "migrate_vm", fail)
    job = env.deploys.start(uuid, CloneSpec(name="new"), power_on=True)
    assert job.state == "failed" and "remains stopped on node1" in job.error
    assert env.node1.get_vm(job.result).state == VMState.STOPPED
    with pytest.raises(VMNotFound):
        env.node2.get_vm(job.result)


def test_automatic_ignores_missing_inactive_unrelated_and_maintenance_mounts(env, monkeypatch):
    env.add_shared_pool()
    uuid = env.create_vm("source", pool="shared", start=False)
    member = env.cluster.member("node2")
    pools = member.driver.list_pools
    for changes in ({"active": False}, {"source": "other:/export"}):
        monkeypatch.setattr(
            member.driver, "list_pools", lambda c=changes: [replace(p, **c) for p in pools()]
        )
        job = env.deploys.start(uuid, CloneSpec(name=f"new{len(env.deploys.jobs())}"))
        assert job.node == "node1"
    monkeypatch.setattr(member.driver, "list_pools", pools)
    member.maintenance = True
    job = env.deploys.start(uuid, CloneSpec(name="maintenance"))
    assert job.node == "node1"


def test_single_node_clone():
    driver = FakeDriver(demo_console=False)
    cluster = Cluster.standalone("only", driver)
    vm = driver.create_vm(VMSpec(name="source", disks=[DiskSpec(size_gb=1)]))
    job = DeployManager(cluster, executor=Inline()).start(vm.uuid, CloneSpec(name="new"))
    assert job.state == "done" and job.node == job.source_node == "only"


@pytest.fixture
def staged(env, tmp_path):
    env.add_shared_pool()
    env.node1.files_root = str(tmp_path / "first")
    env.node2.files_root = str(tmp_path / "second")
    upload = Path(env.node1.pool_path("shared")) / "uploads"
    upload.mkdir()
    vm = SourceVM(ref=str(upload / "disk.raw"), name="uploaded", disks_gb=[1])
    imports = ImportManager(
        env.cluster, executor=Inline(), upload_dir=upload, discover=lambda source: [vm]
    )
    return env, imports, vm, tmp_path


@pytest.mark.parametrize("node", [None, "node2"])
@pytest.mark.parametrize("physical", [False, True])
def test_shared_staged_import_maps_paths_and_runs_on_target(staged, monkeypatch, node, physical):
    env, imports, vm, tmp_path = staged
    p2v = P2VSessions(tmp_path / "p2v.json")
    imports.p2v = p2v
    if physical:
        session, _ = p2v.open("shared", Path(env.node1.pool_path("shared")))
        p2v.inventory(session, inventory(size=1 << 20))
        p2v.disk_path(session, 0).write_bytes(b"x" * (1 << 20))
        p2v.finish(session)
        ref, source = session.id, PHYSICAL
    else:
        ref, source = vm.ref, UPLOADS
    calls = []
    original = NodeImport.run

    def record(self, source, vm, *args, **kwargs):
        calls.append((self._driver, source, vm))
        return original(self, source, vm, *args, **kwargs)

    monkeypatch.setattr(NodeImport, "run", record)
    job = imports.start(source, ref, node=node, pool="shared", start=True)
    assert job.state == "done", job.error
    assert job.node == "node2" and env.where(job.result) == "node2"
    assert calls[0][0] is env.node2
    target_root = env.node2.pool_path("shared")
    if physical:
        assert calls[0][2].disk_paths[0].startswith(target_root + "/")
        assert not p2v.ready()
    else:
        assert calls[0][1].path == target_root + "/uploads"
        assert calls[0][2].ref == target_root + "/uploads/disk.raw"
    assert env.node2.get_vm(job.result).state == VMState.RUNNING


def test_local_staging_keeps_legacy_owner_and_message(staged):
    env, imports, vm, _ = staged
    imports.upload_dir = Path(env.node1.pool_path("default")) / "uploads"
    imports._discover = lambda source: [replace(vm, ref=str(imports.upload_dir / "disk.raw"))]
    ref = str(imports.upload_dir / "disk.raw")
    job = imports.start(UPLOADS, ref, pool="shared")
    assert job.state == "done" and job.node == "node1"
    with pytest.raises(
        ValueError, match="uploaded files are imported on the node that runs the web console"
    ):
        imports.start(UPLOADS, ref, name="bad", node="node2", pool="shared")


def test_shared_staging_rejects_target_without_same_storage(staged, monkeypatch):
    env, imports, vm, _ = staged
    driver = env.cluster.member("node2").driver
    pools = driver.list_pools
    monkeypatch.setattr(
        driver, "list_pools", lambda: [replace(p, source="wrong:/share") for p in pools()]
    )
    with pytest.raises(ValueError, match="cannot access the shared staged files"):
        imports.start(UPLOADS, vm.ref, node="node2", pool="shared")
    job = imports.start(UPLOADS, vm.ref, pool="shared")
    assert job.state == "done" and job.node == "node1"


@pytest.mark.parametrize("node", [None, "node2"])
def test_old_agent_falls_back_to_manager(staged, monkeypatch, node):
    import httpx

    env, imports, vm, _ = staged
    member = env.cluster.member("node2")
    request = member.client.request

    def old_agent(method, path, **kwargs):
        if path.endswith("/path"):
            return httpx.Response(404, json={"detail": "Not Found"})
        return request(method, path, **kwargs)

    monkeypatch.setattr(member.client, "request", old_agent)
    assert imports.staged_nodes(UPLOADS, vm) == ["node1"]
    job = imports.start(UPLOADS, vm.ref, node=node, pool="shared")
    assert job.state == "done" and job.node == "node1"


def test_shared_upload_can_convert_onto_target_local_storage(staged):
    env, imports, vm, _ = staged
    job = imports.start(UPLOADS, vm.ref, node="node2", pool="default")
    assert job.state == "done" and env.where(job.result) == "node2"
    assert env.node2.get_vm(job.result).spec.disks[0].pool == "default"


def test_staged_node_choices_are_manager_metadata(staged):
    env, imports, _, _ = staged
    client = TestClient(create_app(env.cluster, imports=imports))
    response = client.get("/api/v1/migrate/sources/uploads/vms")
    assert response.status_code == 200
    assert response.json()[0]["staged_nodes"] == ["node1", "node2"]


def test_mixed_disks_force_source(env):
    env.add_shared_pool()
    vm = env.node1.create_vm(
        VMSpec(name="mixed", disks=[DiskSpec(pool="shared", size_gb=1), DiskSpec(size_gb=1)])
    )
    job = env.deploys.start(vm.uuid, CloneSpec(name="new"))
    assert job.state == "done" and job.node == "node1"
    with pytest.raises(ValueError, match="must run on node1"):
        env.deploys.start(vm.uuid, CloneSpec(name="bad"), node="node2")


def test_offline_target_does_not_take_deploy(env):
    env.add_shared_pool()
    uuid = env.create_vm("source", pool="shared", start=False)
    env.agents.down.add("http://node2:8007")
    env.clock.now += 60
    env.cluster.refresh()
    job = env.deploys.start(uuid, CloneSpec(name="new"))
    assert job.state == "done" and job.node == "node1"


def test_no_automatic_candidate_falls_back_to_source(env, monkeypatch):
    from ibhics.cluster import NodeUnavailable

    env.add_shared_pool()
    uuid = env.create_vm("source", pool="shared", start=False)

    def unavailable(*args, **kwargs):
        raise NodeUnavailable("placement unavailable")

    monkeypatch.setattr(env.cluster, "pick_node", unavailable)
    job = env.deploys.start(uuid, CloneSpec(name="new"))
    assert job.state == "done" and job.node == "node1"


def test_local_physical_staging_keeps_owner_and_legacy_message(staged):
    env, imports, _, tmp_path = staged
    p2v = P2VSessions(tmp_path / "p2v.json")
    imports.p2v = p2v
    session, _ = p2v.open("default", Path(env.node1.pool_path("default")))
    p2v.inventory(session, inventory(size=1 << 20))
    p2v.disk_path(session, 0).write_bytes(b"x" * (1 << 20))
    p2v.finish(session)
    with pytest.raises(
        ValueError, match="uploaded files are imported on the node that runs the web console"
    ):
        imports.start(PHYSICAL, session.id, node="node2", pool="shared")
    job = imports.start(PHYSICAL, session.id, pool="shared")
    assert job.state == "done" and job.node == "node1"
