"""Scale-out boundaries: fractional placement, owned rollback, and legacy isolation."""

import copy
import itertools
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_storage_create import fixture
from test_storage_workflow import wait_done

from ibhics.cluster.topology import NodeRole
from ibhics.storage_cluster import StorageController
from ibhics.storage_scaleout import POOL, SatelliteIn, capacity, review_empty, satellite_disks


@pytest.mark.parametrize(
    "sizes,rf,expected",
    [
        ([], 2, 0),
        ([100], 2, 0),
        ([100, 100], 2, 100),
        ([300, 100, 100], 2, 200),
        ([100, 100, 100], 2, 150),
        ([900, 900, 10, 10], 3, 20),
        ([300, 100, 100], 3, 100),
        ([100, 100, 100, 100], 3, 400 / 3),
        ([0, 0, 0], 3, 0),
        ([7, 3, 2], 1, 12),
        ([5, 4, 3, 2], 4, 2),
    ],
)
def test_capacity_skew_and_rf(sizes, rf, expected):
    assert capacity(sizes, rf) == pytest.approx(expected)
    assert capacity(list(reversed(sizes)), rf) == pytest.approx(expected)


def test_capacity_matches_exhaustive_distinct_node_placement():
    # Exact integer packing with half-GiB units checks every skew for small nodes.
    # The placement constraint matrix is integral for integer total logical size.
    for sizes in itertools.product(range(4), repeat=4):
        for rf in (2, 3):
            groups = list(itertools.combinations(range(4), rf))
            reachable = {tuple(sizes)}
            maximum = 0
            while reachable:
                following = set()
                for left in reachable:
                    for group in groups:
                        if all(left[i] for i in group):
                            following.add(tuple(v - (i in group) for i, v in enumerate(left)))
                if following:
                    maximum += 1
                reachable = following
            assert int(capacity(list(sizes), rf) + 1e-9) == maximum


@pytest.mark.parametrize(
    "sizes,rf", [([float("nan")], 2), ([-1], 2), ([1], 0), ([1], 2.5), ([1], True)]
)
def test_invalid_capacity(sizes, rf):
    with pytest.raises(ValueError):
        capacity(sizes, rf)


@pytest.fixture
def empty():
    spec, disks = fixture()
    selection = spec.nodes[0].model_copy(update={"node": "node3"})
    current = copy.deepcopy(disks["node1"])
    for disk in current["disks"]:
        disk.update(contents="", mounts=[], reclaim_pools=[])
    body = SatelliteIn(selection=selection, operation="a" * 32, confirm_wipe=True)
    return body, current


class LVM:
    def __init__(self, fail=None):
        self.calls, self.pvs, self.vgs, self.lvs = [], [], [], []
        self.fail = fail
        self.signature = False
        self.children = False
        self.holders = False
        self.mounted = False
        self.boot = False
        self.stuck = False

    def __call__(self, args, **kwargs):
        self.calls.append(args)
        cmd = args[0]
        output = ""
        if cmd == "vgs":
            output = json.dumps({"report": [{"vg": self.vgs}]})
        elif cmd == "pvs":
            output = json.dumps({"report": [{"pv": self.pvs}]})
        elif cmd == "lvs":
            output = (
                json.dumps({"report": [{"lv": self.lvs}]})
                if "--reportformat" in args
                else "104857600"
            )
        elif cmd == "wipefs":
            if "--json" in args:
                output = json.dumps({"signatures": [{"type": "xfs"}] if self.signature else []})
            elif not self.stuck:
                self.signature = False
        elif cmd == "lsblk":
            output = json.dumps(
                {
                    "blockdevices": [
                        {
                            "name": args[-1],
                            "type": "disk",
                            "mountpoints": ["/"] if self.mounted else [],
                            "parttype": "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"
                            if self.boot
                            else None,
                            "children": [{"name": args[-1] + "1", "type": "part"}]
                            if self.children
                            else [],
                        }
                    ]
                }
            )
        elif cmd == "ls":
            output = "dm-0" if self.holders else ""
        elif cmd == "blockdev":
            if "--getsz" in args:
                output = "209715200"
            elif not self.stuck:
                self.children = False
        elif cmd == "pvcreate":
            raise AssertionError("PVs are initialized by vgcreate")
        elif cmd == "vgcreate":
            tag = args[args.index("--addtag") + 1]
            self.vgs = [{"vg_name": POOL, "vg_tags": tag}]
            self.pvs = [
                {"pv_name": p, "pv_tags": "", "vg_name": POOL}
                for p in args
                if p.startswith("/dev/")
            ]
        elif cmd == "pvchange":
            tag = args[args.index("--addtag") + 1]
            for pv in self.pvs:
                if pv["pv_name"] in args:
                    # Real LVM cannot tag an orphan PV.
                    assert pv["vg_name"], "orphan PV cannot be tagged"
                    pv["pv_tags"] = tag
        elif cmd == "lvcreate":
            self.lvs.append({"lv_name": args[args.index("-n") + 1]})
        elif cmd == "vgremove":
            assert args == ["vgremove", "-y", POOL]
            self.vgs, self.lvs = [], []
            for pv in self.pvs:
                pv["vg_name"] = ""
        elif cmd == "pvremove":
            self.pvs = [p for p in self.pvs if p["pv_name"] != args[-1]]
        if self.fail == cmd:
            self.fail = None
            return SimpleNamespace(returncode=1, stdout="", stderr="injected failure")
        return SimpleNamespace(returncode=0, stdout=output, stderr="")


def disk_call(monkeypatch, tmp_path, body, current, run):
    monkeypatch.setattr("ibhics.storage_scaleout.inventory", lambda *a, **k: current)
    return satellite_disks(None, body, node="node3", root=tmp_path, report=lambda _: None, run=run)


def test_satellite_layout_reuses_hybrid_and_is_idempotent(empty, tmp_path, monkeypatch):
    body, current = empty
    run = LVM()
    result = disk_call(monkeypatch, tmp_path, body, current, run)
    assert result["cache_mode"] == "writethrough"
    assert result["raw_data_gib"] == sum(
        d["size_gib"] for d in current["disks"] if d["path"] in body.selection.data
    )
    assert result["provider"] == POOL + "/thin"
    assert any("writethrough" in c for c in run.calls)
    for c in run.calls:
        assert c[0] not in {"drbdadm", "systemctl", "linstor", "mkfs.xfs"}
        assert "-ff" not in c and not (c[0] == "wipefs" and "-a" in c)
    before = len(run.calls)
    assert disk_call(monkeypatch, tmp_path, body, current, run) == result
    assert all(c[0] in {"vgs", "pvs", "lvs"} for c in run.calls[before:])


@pytest.mark.parametrize(
    "failure", ["pvchange", "vgcreate", "lvcreate", "lvconvert", "vgcfgbackup"]
)
def test_partial_lvm_failure_rolls_back_only_owned_objects(empty, tmp_path, monkeypatch, failure):
    body, current = empty
    run = LVM(failure)
    with pytest.raises(RuntimeError, match="injected failure"):
        disk_call(monkeypatch, tmp_path, body, current, run)
    assert run.pvs == run.vgs == run.lvs == []
    assert json.loads(next(tmp_path.glob("satellite-*.json")).read_text())["phase"] == "rolled-back"
    assert disk_call(monkeypatch, tmp_path, body, current, run)["provider"] == POOL + "/thin"


@pytest.mark.parametrize(
    "change",
    [
        "protected",
        "contents",
        "mounts",
        "cache_hdd",
        "fingerprint",
        "signature",
        "partition",
        "existing_vg",
        "existing_pv",
    ],
)
def test_unsafe_disks_never_mutate(empty, tmp_path, monkeypatch, change):
    body, current = empty
    run = LVM()
    if change == "protected":
        current["disks"][0].update(selectable=False, reasons=["OS"])
    elif change == "contents":
        current["disks"][0]["contents"] = "xfs"
    elif change == "mounts":
        current["disks"][0]["mounts"] = ["/"]
    elif change == "cache_hdd":
        current["disks"][1]["media"] = "hdd"
    elif change == "fingerprint":
        current["fingerprint"] = "b" * 64
    elif change == "signature":
        run.signature = True
    elif change == "partition":
        run.children = True
    elif change == "existing_vg":
        run.vgs = [{"vg_name": POOL, "vg_tags": "foreign"}]
    elif change == "existing_pv":
        run.pvs = [{"pv_name": body.selection.data[0], "vg_name": "other", "pv_tags": ""}]
        run.lvs = [{"vg_name": "other", "lv_active": "active"}]
    with pytest.raises(ValueError):
        disk_call(monkeypatch, tmp_path, body, current, run)
    assert all(c[0] in {"vgs", "pvs", "lvs", "wipefs", "lsblk", "ls"} for c in run.calls)


def test_rollback_refuses_provider_with_volumes_or_lost_ownership(empty, tmp_path, monkeypatch):
    body, current = empty
    run = LVM()
    disk_call(monkeypatch, tmp_path, body, current, run)
    run.lvs.append({"lv_name": "vm-disk"})
    rollback = body.model_copy(update={"action": "rollback"})
    before = len(run.calls)
    with pytest.raises(ValueError, match="contains volumes"):
        disk_call(monkeypatch, tmp_path, rollback, current, run)
    assert all(c[0] in {"vgs", "pvs", "lvs"} for c in run.calls[before:])
    run.vgs[0]["vg_tags"] = "foreign"
    with pytest.raises(ValueError, match="unowned"):
        disk_call(monkeypatch, tmp_path, rollback, current, run)


@pytest.fixture
def manager(empty, tmp_path, monkeypatch):
    body, current = empty
    member = SimpleNamespace(
        name="node3", role=NodeRole.COMPUTE, local=False, address="http://10.0.0.3:8007"
    )
    owner = SimpleNamespace(name="node1", local=True)
    second = SimpleNamespace(name="node2", local=False)
    cluster = SimpleNamespace(
        require_quorum=lambda: None,
        compute_members=lambda: [],
        is_healthy=lambda _: True,
        member=lambda n: {"node1": owner, "node2": second, "node3": member}[n],
    )
    controller = StorageController(cluster, tmp_path)
    created = {
        "spec": {
            "name": "virtualstorage",
            "nodes": [{"node": "node1"}, {"node": "node2"}],
            "size_gib": 50,
        },
        "capacity_nodes": [
            {"node": n, "raw_data_gib": 100, "usable_gib": 80} for n in ("node1", "node2")
        ],
    }
    monkeypatch.setattr(
        controller, "status", lambda: {"created": created, "controller_node": "node1"}
    )
    monkeypatch.setattr("ibhics.storage_cluster.inventories", lambda _: {"node3": current})
    nodes, pools, resources, calls = [], [], [], []

    def listed(kind):
        return {"node": nodes, "storage-pool": pools, "resource": resources}[kind]

    monkeypatch.setattr(controller, "_linstor_list", listed)

    def command(args, **kw):
        calls.append(args)
        if args[1:3] == ["node", "create"]:
            nodes.append(
                {"name": "node3", "type": "SATELLITE", "net_interfaces": [{"address": "10.0.0.3"}]}
            )
        elif args[1:3] == ["node", "delete"]:
            nodes.clear()
        elif args[1:3] == ["storage-pool", "create"]:
            pools.append({"node_name": "node3", "storage_pool_name": args[-2], "uuid": "pool-uuid"})
        elif args[1:3] == ["storage-pool", "delete"]:
            pools.clear()
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", command)

    def agent(member, request, report):
        calls.append(["agent", request.action])
        return {"node": "node3", "provider": POOL + "/thin", "raw_data_gib": 200, "usable_gib": 180}

    monkeypatch.setattr(controller, "_satellite", agent)
    return controller, body, created, calls, nodes, pools, resources


def test_manager_command_order_retry_capacity_and_legacy_isolation(manager):
    controller, body, created, calls, _, _, _ = manager
    legacy = copy.deepcopy(created)
    job = controller.add_storage_node(
        "node3",
        body.selection.data,
        body.selection.cache,
        fingerprint=body.selection.fingerprint,
        confirm_wipe=True,
    )
    assert job["kind"] == "add-storage-node"
    assert wait_done(controller.jobs)["state"] == "done"
    assert calls == [
        ["agent", "software"],
        ["linstor", "node", "create", "node3", "10.0.0.3", "--node-type", "satellite"],
        ["agent", "provision"],
        ["linstor", "storage-pool", "create", "lvmthin", "node3", POOL, POOL + "/thin"],
    ]
    previous = list(calls)
    controller._add_storage_node(body.selection, lambda _: None)
    assert calls == previous
    assert created == legacy
    c = controller.capacity_status(created)
    assert c["raw_data_gib"] == 400
    assert c["usable_by_rf"] == {"2": 160, "3": 80}
    assert c["replicas"] == 2 and c["legacy_replicas"] == 2
    controller.set_replication(3)
    assert wait_done(controller.jobs)["state"] == "done"
    assert controller.capacity_status(created)["replicas"] == 3
    assert created == legacy
    assert len(controller.jobs.history()) == 2


def test_rf3_requires_three_storage_nodes(manager):
    controller, _, _, calls, _, _, _ = manager
    controller.set_replication(3)
    assert wait_done(controller.jobs)["state"] == "failed"
    assert controller._catalog()["replicas"] == 2 and not calls


def test_manager_failure_rolls_back_owned_objects_and_retries(manager, monkeypatch):
    controller, body, _, calls, nodes, pools, _ = manager
    original = controller._save_catalog
    monkeypatch.setattr(
        controller,
        "_save_catalog",
        lambda _: (_ for _ in ()).throw(RuntimeError("catalog failure")),
    )
    with pytest.raises(RuntimeError, match="catalog failure"):
        controller._add_storage_node(body.selection, lambda _: None)
    assert calls[-3:] == [
        ["linstor", "storage-pool", "delete", "node3", POOL],
        ["agent", "rollback"],
        ["linstor", "node", "delete", "node3"],
    ]
    assert not nodes and not pools
    monkeypatch.setattr(controller, "_save_catalog", original)
    assert controller._add_storage_node(body.selection, lambda _: None)["node"] == "node3"


def test_preexisting_satellite_is_never_deleted(manager, monkeypatch):
    controller, body, _, calls, nodes, _, _ = manager
    nodes.append(
        {"name": "node3", "type": "SATELLITE", "net_interfaces": [{"address": "10.0.0.3"}]}
    )
    original = controller._satellite

    def fail(member, request, report):
        if request.action == "provision":
            raise RuntimeError("agent failed")
        return original(member, request, report)

    monkeypatch.setattr(controller, "_satellite", fail)
    with pytest.raises(RuntimeError, match="agent failed"):
        controller._add_storage_node(body.selection, lambda _: None)
    assert len(nodes) == 1
    assert not any(c[:3] == ["linstor", "node", "delete"] for c in calls)


def test_unowned_pool_and_resource_prevent_rollback(manager, monkeypatch):
    controller, body, _, calls, _, pools, resources = manager
    pools.append({"node_name": "node3", "storage_pool_name": POOL})
    with pytest.raises(RuntimeError, match="Unowned storage pool"):
        controller._add_storage_node(body.selection, lambda _: None)
    assert not calls
    pools.clear()
    resources.append({"node_name": "node3", "name": "foreign"})
    monkeypatch.setattr(
        controller, "_save_catalog", lambda _: (_ for _ in ()).throw(RuntimeError("fail"))
    )
    with pytest.raises(RuntimeError, match="resource assignments"):
        controller._add_storage_node(body.selection, lambda _: None)
    assert not any("delete" in c or "rollback" in c for c in calls)


def test_software_satellite_has_no_promoter_or_reactor():
    source = Path("ibhics/storage_assets/prepare.sh").read_text()
    assert "if [[ $role == compute ]]; then systemctl enable --now drbd-reactor; fi" in source
    assert "$role != satellite && ! -f /etc/linstor/linstor_satellite.toml" in source
    assert "if [[ $role == satellite ]]; then packages+=(lvm2 mdadm); fi" in source
    assert "resource create" not in source and "reload drbd-reactor" not in source


def test_review_empty_reuses_inventory_safety(empty):
    body, current = empty
    assert review_empty(body.selection, current)["cache"]
    current["disks"][0]["reclaim_pools"] = ["old-data"]
    with pytest.raises(ValueError, match="mounted or pool"):
        review_empty(body.selection, current)


def test_restart_cleans_interrupted_owned_pool_before_retry(empty, tmp_path, monkeypatch):
    body, current = empty
    run = LVM()
    disk_call(monkeypatch, tmp_path, body, current, run)
    path = next(tmp_path.glob("satellite-*.json"))
    state = json.loads(path.read_text())
    state["phase"] = "building"  # simulate power loss before completion receipt
    path.write_text(json.dumps(state))
    previous = len(run.calls)
    assert disk_call(monkeypatch, tmp_path, body, current, run)["provider"] == POOL + "/thin"
    commands = [c[0] for c in run.calls[previous:]]
    assert commands.index("vgremove") < commands.index("vgcreate")


def test_rollback_refuses_unowned_pv_in_owned_vg(empty, tmp_path, monkeypatch):
    body, current = empty
    run = LVM()
    disk_call(monkeypatch, tmp_path, body, current, run)
    run.pvs.append({"pv_name": "/dev/sdz", "pv_tags": "foreign", "vg_name": POOL})
    previous = len(run.calls)
    with pytest.raises(ValueError, match="unowned PVs"):
        disk_call(
            monkeypatch, tmp_path, body.model_copy(update={"action": "rollback"}), current, run
        )
    assert not any(c[0] in {"vgremove", "pvremove"} for c in run.calls[previous:])


def test_manager_rejects_unsafe_disks_before_any_mutation(manager, monkeypatch):
    controller, body, _, calls, _, _, _ = manager
    monkeypatch.setattr(
        "ibhics.storage_cluster.inventories", lambda _: {"node3": {"error": "offline"}}
    )
    with pytest.raises(ValueError, match="Cannot read disks"):
        controller._add_storage_node(body.selection, lambda _: None)
    assert calls == []


def test_completed_node_is_idempotent_across_manager_restart(manager, monkeypatch):
    controller, body, _, calls, _, _, _ = manager
    expected = controller._add_storage_node(body.selection, lambda _: None)
    other = StorageController(controller.cluster, controller.root)
    monkeypatch.setattr(other, "status", controller.status)
    previous = list(calls)
    assert other._add_storage_node(body.selection, lambda _: None) == expected
    assert previous == calls
    with pytest.raises(ValueError, match="cannot be removed"):
        other.detach_storage_client(controller.cluster.member("node3"))


def test_gateway_acl_peers_exclude_added_satellite(manager):
    controller, body, created, _, _, _, _ = manager
    controller._add_storage_node(body.selection, lambda _: None)
    (controller.root / "created.json").write_text(json.dumps(created))
    assert [n.name for n in controller._acl_nodes("virtualstorage")] == ["node1", "node2"]


def test_remote_satellite_agent_payload_and_wait(manager, monkeypatch):
    controller, body, _, calls, _, _, _ = manager
    member = controller.cluster.member("node3")
    request = {"id": "agent-job"}

    def remote(m, method, path, **kwargs):
        assert m is member and method == "POST" and path == "/virtual-storage/satellite"
        assert kwargs["json"]["action"] == "software"
        assert kwargs["json"]["selection"] == body.selection.model_dump()
        assert kwargs["json"]["confirm_wipe"] is True
        return request

    monkeypatch.setattr("ibhics.storage_cluster.remote", remote)
    monkeypatch.setattr(controller, "_wait", lambda m, j, report: {"software_ready": j is request})
    assert StorageController._satellite(
        controller, member, body.model_copy(update={"action": "software"}), lambda _: None
    ) == {"software_ready": True}
    assert calls == []


def test_add_node_api_validation_and_explicit_confirmation(tmp_path, monkeypatch, empty):
    from fastapi.testclient import TestClient
    from test_migration import Env

    from ibhics.manager import create_app
    from ibhics.manager.app import ADMIN_ROUTES, API

    body, _ = empty
    calls = []

    def add(self, node, data_disks, cache_disks, **kwargs):
        calls.append((node, data_disks, cache_disks, kwargs))
        return {"id": "queued", "state": "queued"}

    monkeypatch.setattr(StorageController, "add_storage_node", add)
    env = Env(tmp_path)
    client = TestClient(create_app(env.cluster, virtual_storage_path=tmp_path / "vs.json"))
    request = {"selection": body.selection.model_dump(), "confirm_wipe": True}
    assert client.post(API + "/virtual-storage/nodes", json=request).status_code == 202
    assert calls == [
        (
            "node3",
            body.selection.data,
            body.selection.cache,
            {
                "fingerprint": body.selection.fingerprint,
                "confirm_wipe": True,
                "wipe_confirm_text": "",
            },
        )
    ]
    request["selection"]["data"] = ["/dev/sda1"]
    assert client.post(API + "/virtual-storage/nodes", json=request).status_code == 422
    assert ("POST", API + "/virtual-storage/nodes") in ADMIN_ROUTES
    assert ("PUT", API + "/virtual-storage/replication") in ADMIN_ROUTES
    assert client.put(API + "/virtual-storage/replication", json={"replicas": 4}).status_code == 422


def test_arbitrary_legacy_name_uses_same_pool_name(manager):
    controller, body, created, calls, _, _, _ = manager
    created["spec"]["name"] = "hybrid01"
    # Node and pool registrations use the legacy pool's actual name.
    controller._add_storage_node(body.selection, lambda _: None)
    assert [
        "linstor",
        "storage-pool",
        "create",
        "lvmthin",
        "node3",
        "ibhv-hybrid01",
        "ibhv-hybrid01/thin",
    ] in calls


def test_replaced_linstor_pool_is_not_deleted_on_rollback(manager, monkeypatch):
    controller, body, _, calls, _, pools, _ = manager

    def replace_pool(_):
        pools[0]["uuid"] = "replacement-pool"
        raise RuntimeError("save failed")

    monkeypatch.setattr(controller, "_save_catalog", replace_pool)
    with pytest.raises(RuntimeError, match="pool identity changed"):
        controller._add_storage_node(body.selection, lambda _: None)
    assert not any("delete" in c or "rollback" in c for c in calls)
    assert pools[0]["uuid"] == "replacement-pool"


def test_manager_follows_peer_catalog_for_capacity(tmp_path, monkeypatch):
    local = SimpleNamespace(name="one", local=True)
    peer = SimpleNamespace(name="two", local=False)
    cluster = SimpleNamespace(
        members=lambda: [local, peer],
        member=lambda name: local if name == "one" else peer,
        compute_members=lambda: [local, peer],
        is_healthy=lambda _: True,
    )
    controller = StorageController(cluster, tmp_path)
    created = {
        "spec": {
            "name": "virtualstorage",
            "size_gib": 50,
            "nodes": [{"node": "one"}, {"node": "two"}],
        },
        "capacity_nodes": [
            {"node": n, "raw_data_gib": 100, "usable_gib": 80} for n in ("one", "two")
        ],
    }
    catalog = {
        "replicas": 3,
        "nodes": {"three": {"node": "three", "raw_data_gib": 200, "usable_gib": 180}},
    }
    monkeypatch.setattr(
        "ibhics.storage_cluster.remote", lambda *a, **k: {"created": created, "scaleout": catalog}
    )
    runtime = controller.status()
    assert runtime["controller_node"] == "two" and runtime["scaleout"] == catalog
    c = controller.capacity_status(runtime["created"], runtime["scaleout"])
    assert c["replicas"] == 3 and c["raw_data_gib"] == 400
    assert c["usable_by_rf"]["3"] == 80
    assert not (tmp_path / "scaleout.json").exists()


@pytest.mark.parametrize("confirmation", ["", "wrong", "node3 "])
@pytest.mark.parametrize("source", ["inventory", "signature", "partition"])
def test_old_data_requires_exact_node(empty, tmp_path, monkeypatch, confirmation, source):
    body, current = empty
    body.wipe_confirm_text = confirmation
    run = LVM()
    if source == "inventory":
        current["disks"][0]["contents"] = "2 partitions (LVM2_member); labels: Sangfor"
    elif source == "signature":
        run.signature = True
    else:
        run.children = True
    with pytest.raises(ValueError, match="exact node name"):
        disk_call(monkeypatch, tmp_path, body, current, run)
    assert not any(
        c[0] in {"dd", "pvcreate", "vgcreate"} or (c[0] == "wipefs" and "-a" in c)
        for c in run.calls
    )


@pytest.mark.parametrize(
    "protection", ["os", "mounted", "holders", "active_pv", "vm", "pool", "boot", "pool_source"]
)
def test_confirmation_never_overrides_protection(empty, tmp_path, monkeypatch, protection):
    body, current = empty
    body.wipe_confirm_text = "node3"
    run = LVM()
    run.signature = True
    if protection in {"os", "vm"}:
        current["disks"][0].update(selectable=False, reasons=[protection])
    elif protection == "pool_source":
        current["disks"][0]["referenced_pools"] = ["inactive-pool"]
    elif protection == "pool":
        current["disks"][0]["reclaim_pools"] = ["data"]
    elif protection == "active_pv":
        run.pvs = [{"pv_name": body.selection.data[0] + "1", "vg_name": "sangfor", "pv_tags": ""}]
        run.lvs = [{"vg_name": "sangfor", "lv_active": "active"}]
        run.children = True
    else:
        setattr(run, protection, True)
    with pytest.raises(ValueError):
        disk_call(monkeypatch, tmp_path, body, current, run)
    assert not any(
        c[0] in {"dd", "pvcreate", "vgcreate"} or (c[0] == "wipefs" and "-a" in c)
        for c in run.calls
    )


def test_confirmed_old_data_is_erased_before_creating_pool(empty, tmp_path, monkeypatch):
    body, current = empty
    body.wipe_confirm_text = "node3"
    current["disks"][0]["contents"] = "1 partition (LVM2_member); labels: Sangfor"
    run = LVM()
    run.signature = run.children = True
    run.pvs = [{"pv_name": "/dev/sda1", "vg_name": "sangfor", "pv_tags": ""}]
    result = disk_call(monkeypatch, tmp_path, body, current, run)
    assert result["provider"] == POOL + "/thin"
    start = run.calls.index(["wipefs", "-a", "/dev/sda1"])
    assert run.calls[start : start + 8] == [
        ["wipefs", "-a", "/dev/sda1"],
        ["wipefs", "-a", "/dev/sda"],
        ["blockdev", "--getsz", "/dev/sda"],
        ["dd", "if=/dev/zero", "of=/dev/sda", "bs=512", "count=2048", "conv=notrunc,fsync"],
        [
            "dd",
            "if=/dev/zero",
            "of=/dev/sda",
            "bs=512",
            "count=2048",
            "seek=209713152",
            "conv=notrunc,fsync",
        ],
        ["blockdev", "--rereadpt", "/dev/sda"],
        ["udevadm", "settle"],
        ["wipefs", "-a", "/dev/sdb1"],
    ]
    pv = next(i for i, c in enumerate(run.calls) if c[0] == "vgcreate")
    assert any(c[0] == "wipefs" and "--json" in c for c in run.calls[start + 8 : pv])
    state = json.loads(next(tmp_path.glob("satellite-*.json")).read_text())
    assert state["erased_disks"] == body.selection.data + body.selection.cache


@pytest.mark.parametrize("failure", ["wipefs", "dd", "blockdev", "udevadm", "stuck"])
def test_failed_erasure_never_creates_pool(empty, tmp_path, monkeypatch, failure):
    body, current = empty
    body.wipe_confirm_text = "node3"
    run = LVM(None if failure == "stuck" else failure)
    run.signature = run.children = True
    run.stuck = failure == "stuck"
    with pytest.raises((ValueError, RuntimeError)):
        disk_call(monkeypatch, tmp_path, body, current, run)
    assert not any(c[0] == "vgcreate" for c in run.calls)


def test_manager_accepts_fresh_review_only_after_rollback(manager, monkeypatch):
    controller, body, _, _, _, _, _ = manager
    original = controller._save_catalog
    monkeypatch.setattr(
        controller, "_save_catalog", lambda _: (_ for _ in ()).throw(RuntimeError("fail"))
    )
    with pytest.raises(RuntimeError, match="fail"):
        controller._add_storage_node(body.selection, lambda _: None)
    path = controller.root / "onboarding/node3.json"
    old = json.loads(path.read_text())
    assert old["rolled_back"]
    selection = body.selection.model_copy(update={"fingerprint": "b" * 64})
    _, current = fixture()
    current = copy.deepcopy(current["node1"])
    current.update(fingerprint="b" * 64)
    for disk in current["disks"]:
        disk.update(contents="", mounts=[], reclaim_pools=[])
    monkeypatch.setattr("ibhics.storage_cluster.inventories", lambda _: {"node3": current})
    monkeypatch.setattr(controller, "_save_catalog", original)
    assert controller._add_storage_node(selection, lambda _: None)["node"] == "node3"
    assert json.loads(path.read_text())["operation"] != old["operation"]


def test_old_data_requires_checkbox_even_with_correct_name(empty, tmp_path, monkeypatch):
    body, current = empty
    body.confirm_wipe = False
    body.wipe_confirm_text = "node3"
    current["disks"][0]["contents"] = "xfs"
    run = LVM()
    with pytest.raises(ValueError, match="Explicit confirmation"):
        disk_call(monkeypatch, tmp_path, body, current, run)
    assert run.calls == []


def test_all_disks_are_checked_before_any_erasure(empty, tmp_path, monkeypatch):
    body, current = empty
    body.wipe_confirm_text = "node3"

    class BusyCache(LVM):
        def __call__(self, args, **kwargs):
            done = super().__call__(args, **kwargs)
            if args == ["ls", "-A", "/sys/class/block/sdb/holders"]:
                done.stdout = "dm-0"
            return done

    run = BusyCache()
    run.signature = True
    with pytest.raises(ValueError, match="holders"):
        disk_call(monkeypatch, tmp_path, body, current, run)
    assert not any(
        c[0] in {"dd", "vgcreate"} or (c[0] == "wipefs" and "-a" in c) for c in run.calls
    )


def test_manager_checks_and_forwards_old_data_confirmation(manager, empty, monkeypatch):
    controller, body, _, calls, _, _, _ = manager
    _, current = empty
    current["disks"][0]["contents"] = "xfs; label=Sangfor"
    monkeypatch.setattr("ibhics.storage_cluster.inventories", lambda _: {"node3": current})
    with pytest.raises(ValueError, match="exact node name"):
        controller._add_storage_node(body.selection, lambda _: None, "wrong")
    assert calls == []
    original = controller._satellite

    def agent(member, request, report):
        assert request.wipe_confirm_text == "node3"
        return original(member, request, report)

    monkeypatch.setattr(controller, "_satellite", agent)
    assert controller._add_storage_node(body.selection, lambda _: None, "node3")["node"] == "node3"


@pytest.mark.parametrize("unavailable", [False, True])
def test_old_created_capacity_uses_agents_and_retains_all_nodes(tmp_path, monkeypatch, unavailable):
    members = {n: SimpleNamespace(name=n, local=n == "two") for n in ("one", "two", "three")}
    cluster = SimpleNamespace(
        member=members.__getitem__, is_healthy=lambda _: True, compute_members=lambda: []
    )
    controller = StorageController(cluster, tmp_path)
    created = {
        "spec": {
            "name": "virtualstorage",
            "size_gib": 50,
            "nodes": [
                {"node": n, "data": ["/dev/sdb"], "cache": ["/dev/sdc"]} for n in ("one", "two")
            ],
        }
    }
    catalog = {
        "replicas": 3,
        "nodes": {
            "three": {
                "node": "three",
                "raw_data_gib": 200,
                "usable_gib": 180,
            }
        },
    }
    calls = []

    def probe(member, method, path):
        calls.append((member.name, method, path))
        if unavailable:
            raise RuntimeError("agent unavailable")
        return {
            "pvs_gib": {"/dev/sdb": 100, "/dev/sdc": 20},
            "data_gib": 100,
            "thin_mib": 81 * 1024,
        }

    monkeypatch.setattr("ibhics.storage_cluster.remote", probe)
    monkeypatch.setattr(
        "ibhics.storage_capacity.node_capacity",
        lambda _: {
            "pvs_gib": {"/dev/sdb": 100, "/dev/sdc": 20},
            "data_gib": 100,
            "thin_mib": 81 * 1024,
        },
    )
    monkeypatch.setattr(
        "ibhics.storage_cluster.inventories", lambda _: pytest.fail("used disk inventory")
    )
    result = controller.capacity_status(created, catalog)
    assert calls == [("one", "GET", "/virtual-storage/capacity/virtualstorage")]
    assert {r["node"] for r in result["nodes"]} == set(members)
    assert result["complete"] is not unavailable
    assert result["usable_by_rf"] == (
        {"2": None, "3": None} if unavailable else {"2": 160, "3": 80}
    )
    assert result["raw_data_gib"] == (None if unavailable else 400)
    assert "capacity_nodes" not in created
