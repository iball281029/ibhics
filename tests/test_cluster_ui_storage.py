"""Cluster datastore operations stay on one storage while preserving node-local pools."""

from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from test_migration import Env

from ibhics.cluster import NodeUnavailable
from ibhics.hypervisor import PoolInfo, PoolType
from ibhics.manager.notifications import Notifications
from ibhics.manager.permissions import category


@pytest.fixture
def storage_env(tmp_path):
    env = Env(tmp_path)
    env.node1.files_root = str(tmp_path / "files")
    env.add_shared_pool()
    return env


def storage_path(env):
    storage = next(s for s in env.client.get("/api/v1/storage").json() if s["name"] == "shared")
    return "/api/v1/storage/" + quote(storage["id"], safe="")


def test_shared_rename_all_attachments_and_local_isolation(storage_env):
    env = storage_env
    path = storage_path(env)
    response = env.client.patch(path, json={"display_name": "Central"})
    assert response.status_code == 200, response.text
    results = response.json()["results"]
    assert {r["node"] for r in results if r["ok"]} == {"node1", "node2"}
    mounts = [p for p in env.client.get("/api/v1/pools").json() if p["name"] == "shared"]
    assert [p["display_name"] for p in mounts] == ["Central", "Central"]
    assert env.client.patch(path, json={"display_name": ""}).status_code == 200
    assert env.client.patch(path, json={"display_name": "x" * 1000}).status_code == 422
    assert category(path) == "storage"
    assert (
        env.client.patch("/api/v1/storage/missing", json={"display_name": "X"}).status_code == 404
    )
    local = "/api/v1/storage/" + quote("local:node1:default", safe="")
    assert env.client.patch(local, json={"display_name": "X"}).status_code == 400
    assert (
        env.client.patch(
            "/api/v1/nodes/node1/pools/default", json={"display_name": "Local"}
        ).status_code
        == 200
    )
    defaults = [p for p in env.client.get("/api/v1/pools").json() if p["name"] == "default"]
    assert defaults[0]["display_name"] == "Local" and defaults[1]["display_name"] == ""


def test_shared_rename_partial_failure_and_unavailable(storage_env, monkeypatch):
    env = storage_env
    path = storage_path(env)
    remote = env.cluster.member("node2")
    original = remote.client.request

    def failed(method, route, **kwargs):
        if method == "PATCH":
            raise NodeUnavailable("node2 offline")
        return original(method, route, **kwargs)

    monkeypatch.setattr(remote.client, "request", failed)
    response = env.client.patch(path, json={"display_name": "Central"})
    assert response.status_code == 200
    assert {r["node"]: r["ok"] for r in response.json()["results"]} == {
        "node1": True,
        "node2": False,
    }
    env.agents.down.add("http://node2:8007")
    env.clock.now += 60
    env.cluster.refresh()
    response = env.client.patch(path, json={"display_name": "Survivor"})
    assert response.status_code == 200
    assert any(r["node"] == "node2" and not r["ok"] for r in response.json()["results"])


def test_remote_shared_files_and_folders_use_local_attachment(storage_env):
    env = storage_env
    remote = "/api/v1/nodes/node2/pools/shared"
    local = "/api/v1/nodes/node1/pools/shared"
    assert env.client.post(remote + "/folders", json={"path": "iso"}).status_code == 201
    response = env.client.put(remote + "/files", params={"path": "iso/test.iso"}, content=b"ISO")
    assert response.status_code == 200, response.text
    assert (
        env.client.get(local + "/files", params={"path": "iso"}).json()
        == env.client.get(remote + "/files", params={"path": "iso"}).json()
    )
    assert env.node1.files_root and env.client.get(remote + "/files").status_code == 200
    isos = env.client.get("/api/v1/isos").json()
    iso = next(i for i in isos if i["name"] == "test.iso")
    assert iso["node"] == "node1" and iso["storage_id"].startswith("nfs:")
    assert (
        env.client.put(remote + "/files", params={"path": "../escape"}, content=b"bad").status_code
        == 422
    )


def test_remote_local_pool_still_fails_and_inactive_shared_mount_not_used(storage_env, monkeypatch):
    env = storage_env
    response = env.client.get("/api/v1/nodes/node2/pools/default/files")
    assert response.status_code == 422
    assert (
        response.json()["detail"] == "files of this pool can be browsed only on the node holding it"
    )
    original = env.node1.list_pools
    monkeypatch.setattr(
        env.node1, "list_pools", lambda: [replace(p, active=False) for p in original()]
    )
    response = env.client.get("/api/v1/nodes/node2/pools/shared/files")
    assert response.status_code == 422
    assert "only on the node holding it" in response.json()["detail"]


def test_alert_and_summary_shared_dedupe_local_owners_and_unavailable():
    shared = PoolInfo("shared", PoolType.NFS, True, 100, 95, 5, "nas:/data")
    local = PoolInfo("default", PoolType.DISK, True, 100, 95, 5, "/dev/sdb", hybrid=True)
    nodes = [
        SimpleNamespace(name=name, driver=SimpleNamespace(list_pools=lambda: [shared, local]))
        for name in ("one", "two")
    ]
    cluster = SimpleNamespace(
        has_quorum=lambda: True, members=lambda: [], compute_members=lambda: nodes
    )
    backups = SimpleNamespace(
        check_rpo=lambda: None,
        targets=lambda: [SimpleNamespace(name="repo"), SimpleNamespace(name="alias")],
        effective_shared=lambda t: True,
        usage=lambda _: [
            {
                "node": "one",
                "free_bytes": 5,
                "used_bytes": 95,
                "repository_id": "nfs:nas:/data:backup",
            }
        ],
    )
    alerts = Notifications()
    summaries = []
    alerts.summary = lambda b, r, capacity: summaries.append(capacity)
    settings = SimpleNamespace(subscription=lambda: {})
    alerts.monitor(cluster, backups, None, settings)
    events = alerts.view()["events"]
    assert len(events) == 4  # one shared pool, two local pools, one effective shared repository
    assert len(summaries[0]) == 4
    assert sum(e["message"].startswith("Storage shared:") for e in events) == 1
    shared_key = next(e["key"] for e in events if e["message"].startswith("Storage shared:"))
    assert shared_key == "capacity:storage:nfs:nas:/data"
    # A manager move does not create another repository alert just because its node changes.
    backups.usage = lambda _: [
        {"node": "two", "free_bytes": 5, "used_bytes": 95, "repository_id": "nfs:nas:/data:backup"}
    ]
    alerts.monitor(cluster, backups, None, settings)
    assert len(alerts.view()["events"]) == 4
    nodes[0].driver.list_pools = lambda: [replace(shared, active=False, capacity_gb=1), local]
    alerts.monitor(cluster, backups, None, settings)
    assert summaries[-1].count("Storage shared: 5 GiB free") == 1

    def unavailable():
        raise NodeUnavailable("offline")

    nodes[0].driver.list_pools = unavailable
    alerts.monitor(cluster, backups, None, settings)
    assert summaries[-1].count("Storage shared: 5 GiB free") == 1


def test_shared_file_fallback_matches_identity_instead_of_pool_name(storage_env, monkeypatch):
    env = storage_env
    original_pools = env.node1.list_pools
    original_path = env.node1.pool_path
    root = original_path("shared")
    monkeypatch.setattr(
        env.node1,
        "list_pools",
        lambda: [
            replace(p, name="local-alias") if p.name == "shared" else p for p in original_pools()
        ],
    )
    monkeypatch.setattr(
        env.node1, "pool_path", lambda name: root if name == "local-alias" else original_path(name)
    )
    assert (
        env.client.post(
            "/api/v1/nodes/node2/pools/shared/folders", json={"path": "same-origin"}
        ).status_code
        == 201
    )
    assert (
        env.client.get("/api/v1/nodes/node2/pools/shared/files").json()[0]["name"] == "same-origin"
    )
    # Matching names with a different export must never grant access to another storage.
    monkeypatch.setattr(
        env.node1,
        "list_pools",
        lambda: [
            replace(p, source="nas:/unrelated") if p.name == "shared" else p
            for p in original_pools()
        ],
    )
    assert env.client.get("/api/v1/nodes/node2/pools/shared/files").status_code == 422
