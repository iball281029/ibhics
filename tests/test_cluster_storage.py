"""Cluster identities, additive API compatibility, and surviving node attachments."""

from dataclasses import asdict, replace

import pytest
from fastapi.testclient import TestClient
from test_cluster import TOKEN
from test_migration import Env

from ibhics.cluster import NodeUnavailable
from ibhics.hypervisor import PoolInfo, PoolType
from ibhics.hypervisor.fake import FakeDriver
from ibhics.manager import create_app
from ibhics.manager.cluster_storage import group_pools, same_storage, storage_identity
from ibhics.manager.migrations import _shared
from ibhics.manager.permissions import category
from ibhics.manager.usage import unique_storage_pools


def pool(kind="nfs", source="NAS:/export", **kwargs):
    return PoolInfo("data", PoolType(kind), True, 100, 20, 80, source, **kwargs)


@pytest.mark.parametrize(
    "kind,source,identity",
    [
        ("nfs", "NAS:/export//data///", "nfs:nas:/export/data"),
        ("nfs", " NAS:/ ", "nfs:nas:"),
        ("nfs", "[FE80::1]:/data", "nfs:[fe80::1]:/data"),
        ("iscsi", " iqn.2004-04.com.example:storage/1 ", "iscsi:iqn.2004-04.com.example:storage/1"),
        (
            "iscsi",
            "host:3260 iqn.2004-04.com.example:storage lun 1",
            "iscsi:host:3260 iqn.2004-04.com.example:storage lun 1",
        ),
        (
            "iscsi",
            "host:3260 eui.0123456789abcdef (/dev/disk/by-path/x)",
            "iscsi:host:3260 eui.0123456789abcdef (/dev/disk/by-path/x)",
        ),
        ("lvm", "/dev/mapper/mpatha", "lvm:/dev/mapper/mpatha"),
        ("lvm", "/dev/disk/by-id/wwn-123", "lvm:/dev/disk/by-id/wwn-123"),
        ("lvm", "/dev/disk/by-id/dm-uuid-mpath-123", "lvm:/dev/disk/by-id/dm-uuid-mpath-123"),
        ("lvm", "/dev/disk/by-id/scsi-3123", "lvm:/dev/disk/by-id/scsi-3123"),
    ],
)
def test_shared_identity(kind, source, identity):
    info = pool(kind, source)
    assert storage_identity("one", info) == (identity, "shared")
    assert storage_identity("two", info) == (identity, "shared")
    assert same_storage("one", info, "two", info)
    assert _shared(info, info)


@pytest.mark.parametrize(
    "kind,source",
    [(kind, "") for kind in PoolType]
    + [
        ("nfs", "NAS:export"),
        ("nfs", ":/export"),
        ("nfs", "bad host:/export"),
        ("iscsi", "bogus"),
        ("dir", "NAS:/export"),
        ("disk", "/dev/mapper/mpatha"),
        ("disk", "/dev/sdb"),
        ("lvm", "/dev/sdb"),
        ("lvm", "/dev/vg/data"),
        ("lvm", "/dev/mapper/"),
        ("lvm", "/dev/mapper/a, /dev/mapper/b"),
        ("lvm", "/dev/disk/by-id/ata-123"),
    ],
)
def test_local_or_unparseable_identity(kind, source):
    info = pool(kind, source)
    assert storage_identity("one", info) == ("local:one:data", "local")
    assert storage_identity("two", info) == ("local:two:data", "local")
    assert not same_storage("one", info, "two", info)
    assert not _shared(info, info)


def test_same_storage_normalizes_only_shared_origins():
    src = pool()
    assert same_storage("one", src, "two", pool(source="nas:/export/"))
    assert not same_storage("one", src, "two", pool(source="nas:/other"))
    assert not same_storage("one", src, "two", pool("dir", src.source))
    assert not same_storage("one", None, "two", src)
    assert not _shared(None, src)


def test_group_order_labels_active_capacity_and_local_hybrid():
    inactive = replace(pool(), active=False, capacity_gb=1, display_name="")
    active = replace(pool(source="nas:/export/"), display_name="Shared")
    local = pool("disk", "/dev/sdb", hybrid=True)
    rows = [
        ("one", inactive),
        ("one", local),
        ("two", active),
        ("two", replace(active, capacity_gb=999, display_name="Later")),
        ("two", local),
    ]
    before = [asdict(p) for _, p in rows]
    shared, local1, local2 = group_pools(rows)
    assert shared.id == "nfs:nas:/export" and shared.scope == "shared"
    assert shared.active and shared.display_name == "Shared"
    assert (shared.capacity_gb, shared.allocation_gb, shared.available_gb) == (100, 20, 80)
    assert shared.source == inactive.source and shared.name == inactive.name
    assert [a.node for a in shared.attachments] == ["one", "two", "two"]
    assert asdict(shared.attachments[0]) == dict(
        node="one", pool="data", active=False, capacity_gb=1, allocation_gb=20, available_gb=80
    )
    assert local1.scope == local2.scope == "local"
    assert local1.hybrid and local2.hybrid and local1.id != local2.id
    assert [asdict(p) for _, p in rows] == before
    [offline] = group_pools([("one", inactive), ("two", replace(inactive, capacity_gb=5))])
    assert not offline.active and offline.capacity_gb == 1
    assert group_pools([]) == []


def test_usage_uses_shared_identity_and_keeps_local_mounts():
    for kind, source in [
        ("nfs", "NAS:/export"),
        ("iscsi", "iqn.2004-04.com.example:x/0"),
        ("lvm", "/dev/mapper/mpatha"),
    ]:
        inactive = replace(pool(kind, source), active=False)
        active = pool(kind, source)
        assert unique_storage_pools([inactive, active]) == [active]
    local = pool("disk", "/dev/sdb")
    assert unique_storage_pools([local, local]) == [local, local]
    assert len(unique_storage_pools([pool(), pool(source="nas:/export/")])) == 1


def test_single_node_old_pool_fields_and_hybrid_are_unchanged():
    driver = FakeDriver()
    infos = [
        pool("dir", "/local"),
        replace(pool("disk", "/dev/sdb", hybrid=True, cache={"mode": "writeback"}), name="hybrid"),
    ]
    driver.list_pools = lambda: infos
    client = TestClient(create_app(driver))
    response = client.get("/api/v1/pools")
    assert response.status_code == 200
    rows = response.json()
    assert len(rows) == 2
    for row, info in zip(rows, infos, strict=True):
        node = row["node"]
        assert {k: v for k, v in row.items() if k not in {"storage_id", "scope"}} == {
            **asdict(info),
            "node": node,
        }
        assert row["scope"] == "local"
        assert row["storage_id"] == f"local:{node}:{info.name}"
    storage = client.get("/api/v1/storage")
    assert storage.status_code == 200
    assert len(storage.json()) == 2
    assert [s["hybrid"] for s in storage.json()] == [False, True]
    assert all(s["scope"] == "local" and len(s["attachments"]) == 1 for s in storage.json())
    # Pool creation still leaves additive fields at their optional defaults.
    created = client.post(
        f"/api/v1/nodes/{rows[0]['node']}/pools", json={"name": "extra", "type": "dir"}
    ).json()
    assert created["storage_id"] is None and created["scope"] is None
    assert category("/api/v1/storage") == category("/api/v1/pools")


def test_cluster_storage_virtualstorage_and_unavailable_node(tmp_path, monkeypatch):
    env = Env(tmp_path)
    body = {
        "name": "virtualstorage",
        "type": "nfs",
        "host": "172.16.12.106",
        "export": "/srv/gateway-exports/virtualstorage",
    }
    for node in ("node1", "node2"):
        assert env.client.post(f"/api/v1/nodes/{node}/pools", json=body).status_code == 201
    assert (
        env.client.patch(
            "/api/v1/nodes/node1/pools/virtualstorage", json={"display_name": "Central"}
        ).status_code
        == 200
    )
    pools = env.client.get("/api/v1/pools").json()
    mounts = [p for p in pools if p["name"] == "virtualstorage"]
    assert len(mounts) == 2 and mounts[0]["storage_id"] == mounts[1]["storage_id"]
    response = env.client.get("/api/v1/storage")
    assert response.status_code == 200
    storage = next(s for s in response.json() if s["name"] == "virtualstorage")
    assert storage["scope"] == "shared" and storage["display_name"] == "Central"
    assert [a["node"] for a in storage["attachments"]] == ["node1", "node2"]
    assert storage["capacity_gb"] == mounts[0]["capacity_gb"]
    remote = env.cluster.member("node2")

    def unavailable():
        raise NodeUnavailable("node2", "offline")

    monkeypatch.setattr(remote.driver, "list_pools", unavailable)
    response = env.client.get("/api/v1/storage")
    assert response.status_code == 200
    remaining = next(s for s in response.json() if s["name"] == "virtualstorage")
    assert remaining["id"] == storage["id"]
    assert [a["node"] for a in remaining["attachments"]] == ["node1"]
    assert remaining["capacity_gb"] == storage["capacity_gb"]
    assert remote.last_error
    # A heartbeat-detected failure also preserves the remaining storage.
    env.agents.down.add("http://node2:8007")
    env.clock.now += 60
    env.cluster.refresh()
    assert (
        len(
            next(
                s for s in env.client.get("/api/v1/storage").json() if s["name"] == "virtualstorage"
            )["attachments"]
        )
        == 1
    )


def test_agent_pool_payload_keeps_original_fields(tmp_path):
    env = Env(tmp_path)
    agent = env.agents.client("http://node2:8007", TOKEN)
    old_fields = set(asdict(env.node2.list_pools()[0])) | {"node"}
    response = agent.request("GET", "/pools")
    assert response.status_code == 200
    assert set(response.json()[0]) == old_fields
    response = agent.request("POST", "/pools", json={"name": "extra", "type": "dir"})
    assert response.status_code == 201
    assert set(response.json()) == old_fields
    response = agent.request("PATCH", "/pools/extra", json={"display_name": "Extra"})
    assert response.status_code == 200
    assert set(response.json()) == old_fields
    schema = TestClient(env.agents.apps["http://node2:8007"]).get("/openapi.json").json()
    assert set(schema["components"]["schemas"]["PoolOut"]["properties"]) == old_fields
