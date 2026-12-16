"""Distributed VM disk boundaries, with no real LINSTOR, DRBD or libvirt calls."""

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from xml.etree import ElementTree as ET

import pytest

from ibhics.hypervisor import DiskSpec, InvalidState, VMSpec
from ibhics.hypervisor import distributed as dd
from ibhics.hypervisor import libvirt_driver as lv
from ibhics.hypervisor.domain_xml import META_NS, build_domain_xml
from ibhics.hypervisor.serialize import spec_from_json, spec_to_json
from ibhics.manager.cluster_storage import disk_identity
from ibhics.manager.schemas import VMCreate, VMOut

CLUSTER = "1b3a67a4-6670-43ea-9292-e88f2f8cffdd"
RESOURCE = "ibvm-" + "a" * 32
CONFIG = dict(controller="http://127.0.0.1:3370", node="compute3", cluster_id=CLUSTER)


def spec():
    return VMSpec(
        name="test",
        disks=[
            DiskSpec(
                20, backend="block", pool="virtualstorage", resource=RESOURCE, cluster_id=CLUSTER
            )
        ],
    )


class Linstor:
    """Stateful controller replies: ownership, placements, volume sizes and DRBD state."""

    def __init__(self):
        self.calls = []
        self.groups = []
        self.definitions = []
        self.resources = []
        self.volumes = {}
        self.status = dict(
            name=RESOURCE,
            role="Secondary",
            devices=[dict(quorum=True, **{"disk-state": "Diskless"})],
            connections=[
                {
                    "peer-role": "Secondary",
                    "connection-state": "Connected",
                    "peer_devices": [{"peer-disk-state": "UpToDate"}],
                }
            ],
        )
        self.fail = None

    def __call__(self, args, **kwargs):
        self.calls.append(args)
        if args[0] == "drbdsetup":
            return SimpleNamespace(returncode=0, stdout=json.dumps([self.status]), stderr="")
        if args[0] == "udevadm":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        args = args[3:]
        machine = args[0] == "--machine-readable"
        if machine:
            args = args[1:]
        if self.fail and self.fail(args):
            return SimpleNamespace(returncode=1, stdout="", stderr="injected failure")
        kind, action, *rest = args
        data = []
        if (kind, action) == ("resource-group", "list"):
            data = self.groups
        elif (kind, action) == ("resource-definition", "list"):
            data = self.definitions
        elif (kind, action) == ("resource", "list"):
            data = self.resources
        elif (kind, action) == ("volume-definition", "list"):
            if rest and (len(rest) != 2 or rest[0] != "-r"):
                return SimpleNamespace(
                    returncode=2, stdout="", stderr="linstor: error: unrecognized arguments"
                )
            data = [
                {**row, "volume_definitions": self.volumes.get(row["name"], [])}
                for row in self.definitions
                if not rest or row["name"] == rest[1]
            ]
        elif (kind, action) == ("storage-pool", "list"):
            data = [
                dict(
                    storage_pool_name=dd.POOL,
                    node_name=n,
                    free_capacity=100 * 1024**2,
                    total_capacity=101 * 1024**2,
                )
                for n in ["one", "two", "three"]
            ]
        elif action == "create" and kind in ("resource-group", "resource-definition"):
            row = dict(name=rest[0], props={})
            if kind == "resource-group":
                row["select_filter"] = dict(place_count=int(rest[2]), storage_pool_list=[dd.POOL])
            else:
                row["resource_group_name"] = rest[2]
            (self.groups if kind == "resource-group" else self.definitions).append(row)
        elif action == "set-property":
            rows = self.groups if kind == "resource-group" else self.definitions
            next(r for r in rows if r["name"] == rest[0])["props"][rest[1]] = rest[2]
        elif (kind, action) == ("volume-definition", "create"):
            self.volumes[rest[0]] = [dict(volume_number=0, size_kib=int(rest[1][:-1]) * 1024**2)]
        elif (kind, action) == ("resource", "create"):
            self.resources.append(
                dict(name=rest[1], node_name=rest[0], flags=["DISKLESS"], state=dict(in_use=False))
            )
        return SimpleNamespace(
            returncode=0, stdout=json.dumps([data] if machine else data), stderr=""
        )


@pytest.fixture
def provider(monkeypatch):
    cli = Linstor()
    monkeypatch.setattr(Path, "exists", lambda path: True)
    p = dd.Provider(CONFIG, run=cli)
    return p, cli


def provision(provider, rf=2):
    p, cli = provider
    vol = p.create(20, rf)
    cli.status["name"] = vol.resource
    return p, cli, vol


@pytest.mark.parametrize("rf", [2, 3])
def test_create_owned_resource_with_rf_and_only_diskless_compute(provider, rf):
    p, cli, vol = provision(provider, rf)
    assert cli.groups[0]["select_filter"]["place_count"] == rf
    assert cli.groups[0]["select_filter"]["storage_pool_list"] == [dd.POOL]
    assert p.lookup(vol.resource)["props"] == {dd.OWNER: CLUSTER, **dd.POLICY}
    assert cli.resources == [
        dict(name=vol.resource, node_name="compute3", flags=["DISKLESS"], state=dict(in_use=False))
    ]
    assert vol.path() == f"/dev/drbd/by-res/{vol.resource}/0"
    assert vol.info()[1] == 20 * 1024**3
    before = len(cli.resources)
    p.attach(vol.resource, CLUSTER)
    assert len(cli.resources) == before
    assert all("virtualstorage" != arg for cmd in cli.calls for arg in cmd)


def test_cluster_and_owner_mismatch_fail_before_attach_or_delete(provider):
    p, cli, vol = provision(provider)
    with pytest.raises(InvalidState, match="cluster identity"):
        p.attach(vol.resource, "other-cluster")
    cli.definitions[0]["props"][dd.OWNER] = "another-owner"
    for operation in [
        lambda: p.lookup(vol.resource),
        lambda: p.delete(vol.resource),
        lambda: p.resize(vol.resource, 30 * 1024**3),
    ]:
        with pytest.raises(InvalidState, match="owned by another"):
            operation()


def test_no_adoption_of_existing_unowned_group(provider):
    p, cli = provider
    cli.groups = [dict(name="ibhics-vmdisks-rf2", props={}, select_filter={})]
    with pytest.raises(InvalidState, match="ownership/placement"):
        p.create(20, 2)
    assert cli.definitions == []


def test_device_not_ready_is_not_success(provider, monkeypatch):
    p, cli, vol = provision(provider)
    monkeypatch.setattr(Path, "exists", lambda path: False)
    with pytest.raises(InvalidState, match="not ready"):
        p.attach(vol.resource, CLUSTER)


def test_delete_and_detach_fail_closed_on_unknown_or_active_usage(provider):
    p, cli, vol = provision(provider)
    row = cli.resources[0]
    for state in [{}, dict(in_use=True)]:
        row["state"] = state
        for operation in [p.detach, p.delete]:
            with pytest.raises(InvalidState, match="active or unknown"):
                operation(vol.resource)
    row["state"] = dict(in_use=False)
    row["flags"] = []
    with pytest.raises(InvalidState, match="storage replica"):
        p.detach(vol.resource)
    row["flags"] = ["DISKLESS"]
    p.detach(vol.resource)
    p.delete(vol.resource)
    assert any(c[-3:] == ["resource-definition", "delete", vol.resource] for c in cli.calls)


def test_resize_rejects_shrink(provider):
    p, cli, vol = provision(provider)
    with pytest.raises(InvalidState, match="cannot shrink"):
        vol.resize(19 * 1024**3)
    vol.resize(30 * 1024**3)
    assert cli.calls[-1][-5:] == ["volume-definition", "set-size", vol.resource, "0", "31457280K"]


def test_volume_list_requires_resource_filter(provider):
    p, cli, vol = provision(provider)
    with pytest.raises(InvalidState, match="unrecognized arguments"):
        p.command("volume-definition", "list", vol.resource, machine=True)
    assert p.volumes(vol.resource) == cli.volumes[vol.resource]
    assert cli.calls[-1][-5:] == [
        "--machine-readable",
        "volume-definition",
        "list",
        "-r",
        vol.resource,
    ]


@pytest.mark.parametrize(
    "rows", [[], [{"name": RESOURCE}], [{"name": RESOURCE, "volume_definitions": []}]]
)
def test_volumes_empty_response(provider, rows):
    p, _cli = provider
    p.command = Mock(return_value=rows)
    assert p.volumes(RESOURCE) == []


def test_volumes_unwraps_one_section_and_filters_exact_resource(provider):
    p, _cli = provider
    volumes = [dict(volume_number=n, size_kib=(n + 1) * 1024) for n in range(2)]
    rows = [
        dict(name="ibvm-" + "b" * 32, volume_definitions=[dict(size_kib=999999)]),
        dict(
            name=RESOURCE,
            props={},
            resource_group_name="ibhics-vmdisks-rf2",
            volume_definitions=volumes,
        ),
    ]
    p.run = Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps([rows]), stderr=""))
    assert p.command("volume-definition", "list", "-r", RESOURCE, machine=True) == rows
    assert p.volumes(RESOURCE) == volumes


@pytest.mark.parametrize("operation", ["info", "resize", "capacity"])
def test_volume_consumers_use_filtered_list(provider, operation):
    p, cli, vol = provision(provider)
    cli.calls.clear()
    if operation == "info":
        assert vol.info() == (0, 20 * 1024**3, 20 * 1024**3)
    elif operation == "resize":
        vol.resize(30 * 1024**3)
    else:
        assert p.capacity(2)["allocated_gib"] == 20
    lists = [cmd for cmd in cli.calls if "volume-definition" in cmd and "list" in cmd]
    assert len(lists) == 1
    if operation == "capacity":
        assert lists[0][-2:] == ["volume-definition", "list"]
        assert len(cli.calls) == 2
    else:
        assert lists[0][-4:] == ["volume-definition", "list", "-r", vol.resource]


@pytest.mark.parametrize(
    "failure", ["no-quorum", "unknown-quorum", "peer-primary", "stale", "policy"]
)
def test_ha_guard_rejects_unsafe_restart(provider, failure):
    p, cli, vol = provision(provider)
    if failure == "no-quorum":
        cli.status["devices"][0]["quorum"] = False
    if failure == "unknown-quorum":
        del cli.status["devices"][0]["quorum"]
    if failure == "peer-primary":
        cli.status["connections"][0]["peer-role"] = "Primary"
    if failure == "stale":
        cli.status["connections"][0]["peer_devices"][0]["peer-disk-state"] = "Outdated"
    if failure == "policy":
        cli.definitions[0]["props"]["DrbdOptions/Resource/quorum"] = "off"
    with pytest.raises(InvalidState):
        p.guard(vol.resource, CLUSTER)


@pytest.mark.parametrize("fail_move", [True, False])
def test_dual_primary_restored_after_success_or_exception(provider, fail_move):
    p, cli, vol = provision(provider)
    p.guard(vol.resource, CLUSTER)
    try:
        with p.migration([(vol.resource, CLUSTER)]):
            assert cli.definitions[0]["props"]["DrbdOptions/Net/allow-two-primaries"] == "yes"
            if fail_move:
                raise RuntimeError("libvirt failed")
    except RuntimeError:
        assert fail_move
    assert cli.definitions[0]["props"]["DrbdOptions/Net/allow-two-primaries"] == "no"


def test_migration_refuses_unknown_policy_and_reports_failed_cleanup(provider):
    p, cli, vol = provision(provider)
    cli.fail = lambda args: args[-2:] == ["DrbdOptions/Net/allow-two-primaries", "no"]
    with pytest.raises(InvalidState, match="Restore single-primary"):
        with p.migration([(vol.resource, CLUSTER)]):
            pass


def test_capacity_uses_thin_total_less_reserves_rf_without_legacy_reservation(provider):
    p, cli, _vol = provision(provider)
    assert p.capacity(2) == dict(available_gib=130, allocated_gib=20, capacity_gib=150, replicas=2)
    assert p.capacity(3)["available_gib"] == 80


def test_identity_survives_xml_agent_roundtrip_and_rename():
    vm = spec()
    xml = build_domain_xml(vm)
    root = ET.fromstring(xml)
    disk = root.find("devices/disk[@device='disk']")
    assert disk.get("type") == "block"
    assert disk.find("driver").get("type") == "raw"
    assert disk.findtext("serial") == RESOURCE
    assert dd.disks_from_xml(xml) == [(RESOURCE, CLUSTER)]
    root.find("name").text = "renamed"
    parsed = lv._spec_from_xml(ET.tostring(root, encoding="unicode"))
    assert parsed.disks[0].resource == RESOURCE
    restored = spec_from_json(spec_to_json(parsed))
    out = VMOut.from_info(
        SimpleNamespace(
            uuid="test",
            spec=restored,
            state="stopped",
            restart_needed=False,
            pause_reason="",
            storage_error_protection="active",
        )
    )
    assert out.disks[0].resource == RESOURCE
    assert disk_identity(restored.disks[0]) == (f"linstor:{CLUSTER}:{RESOURCE}", "shared")
    assert (
        disk_identity(
            replace(restored.disks[0], cluster_id="2b3a67a4-6670-43ea-9292-e88f2f8cffdd")
        )[0]
        != disk_identity(restored.disks[0])[0]
    )


@pytest.mark.parametrize("change", ["missing-meta", "changed-path", "traversal"])
def test_distributed_xml_never_falls_back_to_unowned_file_disk(change):
    root = ET.fromstring(build_domain_xml(spec()))
    entry = root.find(f"metadata/{{{META_NS}}}vm/{{{META_NS}}}disk")
    if change == "missing-meta":
        entry.set("resource", "")
    elif change == "changed-path":
        root.find("devices/disk/source").set("dev", "/dev/other")
    else:
        entry.set("resource", "../virtualstorage")
    with pytest.raises(InvalidState):
        dd.disks_from_xml(root)


def test_opt_in_default_and_json_transport():
    assert VMCreate(name="legacy").to_spec().distributed_disks is False
    request = VMCreate(
        name="new",
        distributed_disks=True,
        distributed_rf=3,
        disks=[dict(size_gb=20, pool="virtualstorage")],
    )
    restored = spec_from_json(spec_to_json(request.to_spec()))
    assert restored.distributed_disks and restored.distributed_rf == 3


@pytest.mark.parametrize("operation", ["snapshots", "backup", "cloning", "disk moves"])
def test_unsupported_operations_fail_before_libvirt_mutations(operation):
    d = object.__new__(lv.LibvirtDriver)
    dom = Mock()
    dom.XMLDesc.return_value = build_domain_xml(spec())
    d._lookup = lambda uuid: dom
    with pytest.raises(InvalidState, match="not supported yet"):
        d._distributed_unsupported("vm", operation)
    assert dom.method_calls == [("XMLDesc", (0,), {})]


def test_ui_opt_in_and_capability_messages():
    html = Path("ibhics/manager/static/index.html").read_text()
    assert 'name="distributed_disks"' in html
    assert 'name="distributed_disks" checked' not in html
    js = Path("ibhics/manager/static/app.js").read_text()
    assert "distributed_disks: form.elements.distributed_disks.checked" in js
    assert "Distributed disk backup: not supported yet" in js
    assert "Distributed disk snapshots: not supported yet" in js


def test_remote_prepare_reaches_agent_and_propagates_cluster_refusal():
    import httpx

    from ibhics.cluster.remote import AgentClient, RemoteDriver

    seen = []

    def handler(request):
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(409, json={"detail": "LINSTOR cluster identity mismatch"})

    client = AgentClient(
        "http://node2",
        "test",
        http=httpx.Client(base_url="http://node2", transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(InvalidState, match="cluster identity"):
        RemoteDriver(client).prepare_distributed(build_domain_xml(spec()))
    assert seen[0][0] == "/agent/v1/vms/prepare-distributed"
    assert dd.disks_from_xml(seen[0][1]["definition"]) == [(RESOURCE, CLUSTER)]


@pytest.mark.parametrize("error", [False, True])
def test_libvirt_migration_calls_dual_primary_hook_and_restores_policy(
    provider, monkeypatch, error
):
    from test_libvirt_migration import FLAGS, LibvirtError

    p, cli, vol = provision(provider)
    vm = spec()
    vm.disks[0].resource = vol.resource
    dom = Mock()
    dom.XMLDesc.return_value = build_domain_xml(vm)
    dom.isActive.return_value = True

    def move(*args):
        assert cli.definitions[0]["props"]["DrbdOptions/Net/allow-two-primaries"] == "yes"
        if error:
            raise LibvirtError("migration refused")

    dom.migrateToURI3.side_effect = move
    d = object.__new__(lv.LibvirtDriver)
    d._lookup = lambda uuid: dom
    monkeypatch.setattr(dd, "Provider", lambda: p)
    monkeypatch.setattr(lv, "libvirt", SimpleNamespace(libvirtError=LibvirtError, **FLAGS))
    if error:
        with pytest.raises(lv.MigrationFailed, match="migration refused"):
            d.migrate_vm("vm", "qemu+ssh://node2/system")
    else:
        d.migrate_vm("vm", "qemu+ssh://node2/system")
    assert cli.definitions[0]["props"]["DrbdOptions/Net/allow-two-primaries"] == "no"
    assert dom.migrateToURI3.call_count == 1


@pytest.mark.parametrize("paused", [False, True])
def test_start_guard_blocks_before_domain_create_or_resume(provider, monkeypatch, paused):
    p, cli, vol = provision(provider)
    cli.status["devices"][0]["quorum"] = False
    monkeypatch.setattr(lv, "libvirt", SimpleNamespace(VIR_DOMAIN_PAUSED=3))
    vm = spec()
    vm.disks[0].resource = vol.resource
    dom = Mock()
    dom.XMLDesc.return_value = build_domain_xml(vm)
    dom.isActive.return_value = paused
    dom.state.return_value = (3, 5)
    d = object.__new__(lv.LibvirtDriver)
    d._lookup = lambda uuid: dom
    monkeypatch.setattr(dd, "Provider", lambda: p)
    with pytest.raises(InvalidState, match="majority quorum"):
        d.start_vm("vm")
    dom.create.assert_not_called()
    dom.resume.assert_not_called()


def test_manager_uses_catalog_rf_not_client_rf(tmp_path, monkeypatch):
    from test_migration import Env

    from ibhics.storage_cluster import StorageController

    env = Env(tmp_path)
    received = []
    original = env.node1.create_vm

    def create(request):
        received.append(request)
        return original(request)

    monkeypatch.setattr(StorageController, "_catalog", lambda self: {"replicas": 3, "nodes": {}})
    monkeypatch.setattr(env.node1, "create_vm", create)
    response = env.client.post(
        "/api/v1/vms",
        json=dict(name="optin", node="node1", distributed_disks=True, distributed_rf=2),
    )
    assert response.status_code == 201, response.text
    assert received[0].distributed_disks and received[0].distributed_rf == 3


def test_manager_migration_prepares_target_before_moving_and_aborts_on_refusal(
    tmp_path, monkeypatch
):
    from test_migration import Env

    env = Env(tmp_path)
    uuid = env.create_vm("distributed")
    env.node1._vms[uuid].spec.disks[0].resource = RESOURCE
    env.node1._vms[uuid].spec.disks[0].cluster_id = CLUSTER
    called = []

    def refuse(definition):
        called.append(definition)
        raise InvalidState("LINSTOR cluster identity mismatch")

    monkeypatch.setattr(env.node2, "prepare_distributed", refuse)
    migrate = Mock()
    monkeypatch.setattr(env.node1, "migrate_vm", migrate)
    response = env.migrate(uuid, node="node2")
    assert response.status_code == 202, response.text
    assert response.json()["state"] == "failed"
    assert "cluster identity mismatch" in response.json()["error"]
    assert called
    migrate.assert_not_called()
    assert env.where(uuid) == "node1"


def test_ha_restart_uses_destination_prepare_and_preserves_source_on_refusal(tmp_path, monkeypatch):
    from test_ha import beat, fail_node2
    from test_migration import Env

    from ibhics.manager.ha import HighAvailability

    env = Env(tmp_path)
    env.add_shared_pool()
    env.ha = HighAvailability(env.cluster, state_path=tmp_path / "ha.json", grace_s=90)
    uuid = env.create_vm("distributed-ha", pool="shared", node="node2")
    vm = env.node2._vms[uuid]
    vm.spec.disks[0].resource = RESOURCE
    vm.spec.disks[0].cluster_id = CLUSTER
    env.ha.set_enabled(uuid, True)
    beat(env)
    assert env.ha.records[uuid]["distributed"] is True
    called = []

    def refuse(definition):
        called.append(definition)
        raise InvalidState("DRBD has no verified majority quorum")

    monkeypatch.setattr(env.node1, "prepare_distributed", refuse)
    fail_node2(env)
    assert called
    assert env.node1.list_vms() == []
    assert uuid in env.node2._vms
    assert "majority quorum" in env.ha.status()["events"][-1]["error"]


def test_backup_rejected_before_scheduling_job(tmp_path):
    from test_migration import Env

    from ibhics.manager.backups import BackupManager

    env = Env(tmp_path)
    uuid = env.create_vm("distributed-backup")
    env.node1._vms[uuid].spec.disks[0].resource = RESOURCE
    backups = BackupManager(env.cluster)
    backups.target = lambda name: object()
    backups._backup_job = Mock()
    with pytest.raises(ValueError, match="not supported yet"):
        backups.start_backup(uuid, "repo")
    backups._backup_job.assert_not_called()


def test_libvirt_create_selects_provider_only_for_opt_in_virtualstorage(provider, monkeypatch):
    from test_libvirt_migration import LibvirtError

    p, _cli = provider
    made = []
    provider_factory = Mock(return_value=p)
    monkeypatch.setattr(dd, "Provider", provider_factory)
    monkeypatch.setattr(lv, "libvirt", SimpleNamespace(libvirtError=LibvirtError))
    d = object.__new__(lv.LibvirtDriver)
    dom = Mock()

    def absent(name):
        raise LibvirtError("not found")

    def define(xml):
        made.append(xml)
        return dom

    d._conn = SimpleNamespace(lookupByName=absent, defineXML=define)
    d.validate_hardware = Mock()
    d._prepare_hostdevs = Mock()
    d._info = lambda domain: made[-1]
    legacy_vol = Mock()
    pool = Mock()
    pool.XMLDesc.return_value = '<pool type="netfs"/>'
    pool.createXML.return_value = legacy_vol
    d._pool = Mock(return_value=pool)
    for name, opt_in, pool_name in [
        ("legacy", False, "virtualstorage"),
        ("other", True, "default"),
        ("new", True, "virtualstorage"),
    ]:
        request = VMSpec(
            name=name,
            distributed_disks=opt_in,
            distributed_rf=3,
            disks=[DiskSpec(20, pool=pool_name)],
        )
        d.create_vm(request)
        if name == "new":
            assert dd.disks_from_xml(made[-1]) == [(request.disks[0].resource, CLUSTER)]
        else:
            assert dd.disks_from_xml(made[-1]) == []
    assert provider_factory.call_count == 1
    assert pool.createXML.call_count == 2


def test_capacity_api_groups_once_and_uses_catalog_rf(tmp_path, monkeypatch):
    from test_migration import NFS, Env

    from ibhics.storage_cluster import StorageController

    env = Env(tmp_path)
    for node in ["node1", "node2"]:
        response = env.client.post(
            f"/api/v1/nodes/{node}/pools", json={**NFS, "name": "virtualstorage"}
        )
        assert response.status_code == 201, response.text
    before = next(
        p for p in env.client.get("/api/v1/storage").json() if p["name"] == "virtualstorage"
    )
    called = []

    def capacity(rf):
        called.append(rf)
        return dict(capacity_gib=170, allocated_gib=20, available_gib=150)

    monkeypatch.setattr(dd, "CONFIG", SimpleNamespace(exists=lambda: True))
    monkeypatch.setattr(dd, "Provider", lambda: SimpleNamespace(capacity=capacity))
    monkeypatch.setattr(StorageController, "_catalog", lambda self: {"replicas": 3, "nodes": {}})
    result = [p for p in env.client.get("/api/v1/storage").json() if p["name"] == "virtualstorage"]
    assert len(result) == 1 and len(result[0]["attachments"]) == 2
    assert result[0]["capacity_gb"] == 170
    assert result[0]["available_gb"] == 170 - before["allocation_gb"] - 20
    assert called == [3]


def test_failed_create_reports_resource_id_without_deleting_uncertain_state(provider):
    p, cli = provider
    cli.fail = lambda args: args[:2] == ["resource-definition", "auto-place"]
    with pytest.raises(InvalidState, match=r"create incomplete \(ibvm-[0-9a-f]{32}\)"):
        p.create(20, 2)
    assert len(cli.definitions) == 1
    assert not any("delete" in call for call in cli.calls)


def test_uncertain_libvirt_define_retains_disks_for_inspection(provider, monkeypatch):
    from test_libvirt_migration import LibvirtError

    p, cli = provider
    monkeypatch.setattr(dd, "Provider", lambda: p)
    monkeypatch.setattr(lv, "libvirt", SimpleNamespace(libvirtError=LibvirtError))
    d = object.__new__(lv.LibvirtDriver)
    d.validate_hardware = Mock()
    d._prepare_hostdevs = Mock()
    conn = Mock()
    conn.lookupByName.side_effect = LibvirtError("not found")
    conn.defineXML.side_effect = RuntimeError("ambiguous define timeout")
    d._conn = conn
    vm = VMSpec(
        name="uncertain", distributed_disks=True, disks=[DiskSpec(20, pool="virtualstorage")]
    )
    with pytest.raises(InvalidState, match="definition uncertain; retained distributed disks"):
        d.create_vm(vm)
    assert len(cli.definitions) == 1
    assert not any("delete" in args for args in cli.calls)


def test_detach_unused_compute_does_not_require_stopping_remote_vm(provider):
    p, cli, vol = provision(provider)
    cli.resources.append(
        dict(name=vol.resource, node_name="other-compute", flags=[], state=dict(in_use=True))
    )
    p.detach(vol.resource)
    assert cli.calls[-1][-4:] == ["resource", "delete", "compute3", vol.resource]
    with pytest.raises(InvalidState, match="active or unknown"):
        p.delete(vol.resource)


def test_missing_config_rejects_opt_in_without_running_commands(tmp_path, monkeypatch):
    monkeypatch.setattr(dd, "CONFIG", tmp_path / "missing.json")
    run = Mock()
    with pytest.raises(InvalidState, match="not configured on this compute"):
        dd.Provider(run=run)
    run.assert_not_called()


def test_detach_recognizes_drbd_diskless_but_preserves_tiebreaker(provider):
    p, cli, vol = provision(provider)
    cli.resources[0]["flags"] = ["DRBD_DISKLESS", "TIE_BREAKER"]
    with pytest.raises(InvalidState, match="quorum tiebreaker"):
        p.detach(vol.resource)
    cli.resources[0]["flags"] = ["DRBD_DISKLESS"]
    p.detach(vol.resource)
    assert cli.calls[-1][-4:] == ["resource", "delete", "compute3", vol.resource]


def test_new_disks_in_vm_edit_select_distributed_without_touching_existing_files(
    provider, monkeypatch
):
    from ibhics.hypervisor import DiskEdit, VMEdit

    p, cli = provider
    monkeypatch.setattr(dd, "Provider", lambda: p)
    old = VMSpec(name="mixed", disks=[DiskSpec(20, pool="virtualstorage")])
    root = ET.fromstring(build_domain_xml(old))
    before = ET.tostring(root.find("devices/disk"))
    meta = root.find(f"metadata/{{{META_NS}}}vm")
    d = object.__new__(lv.LibvirtDriver)
    d._pool = Mock(side_effect=AssertionError("Distributed disk must not use NFS"))
    created, attached = [], []
    d._edit_disks(
        root,
        meta,
        "mixed",
        SimpleNamespace(spec=old),
        VMEdit(
            disks=[
                DiskEdit(20, index=0),
                DiskEdit(30, pool="virtualstorage", distributed=True, distributed_rf=3),
            ]
        ),
        attached,
        [],
        [],
        created,
    )
    assert ET.tostring(root.find("devices/disk")) == before
    assert len(created) == len(attached) == 1
    assert isinstance(created[0], dd.Volume)
    assert dd.disks_from_xml(root) == [(created[0].resource, CLUSTER)]
    assert cli.groups[0]["select_filter"]["place_count"] == 3


def test_remote_linstor_rest_url_is_rejected_before_running_commands():
    run = Mock()
    with pytest.raises(InvalidState, match="loopback"):
        dd.Provider({**CONFIG, "controller": "http://172.16.12.104:3370"}, run=run)
    run.assert_not_called()


def test_ambiguous_vm_edit_retains_new_distributed_disk(provider, monkeypatch):
    from ibhics.hypervisor import DiskEdit, VMEdit, VMInfo, VMState

    p, cli = provider
    monkeypatch.setattr(dd, "Provider", lambda: p)
    monkeypatch.setattr(lv, "libvirt", SimpleNamespace(VIR_DOMAIN_XML_INACTIVE=2))
    old = VMSpec(name="mixed", disks=[DiskSpec(20, pool="virtualstorage")])
    xml = build_domain_xml(old)
    domain = SimpleNamespace(isActive=lambda: False, XMLDesc=lambda flags: xml)
    d = object.__new__(lv.LibvirtDriver)
    d._lookup = lambda uuid: domain
    d._info = lambda domain: VMInfo("vm", old, VMState.STOPPED)
    d.validate_hardware = Mock()
    d._conn = Mock()
    d._conn.defineXML.side_effect = RuntimeError("ambiguous define timeout")
    with pytest.raises(InvalidState, match="retained distributed disks"):
        d.update_vm(
            "vm",
            VMEdit(
                disks=[DiskEdit(20, index=0), DiskEdit(30, pool="virtualstorage", distributed=True)]
            ),
        )
    assert len(cli.definitions) == 1
    assert not any("delete" in args for args in cli.calls)


def test_new_distributed_disks_have_no_slice(provider):
    p, _cli, vol = provision(provider)
    vm = spec()
    vm.disks[0].resource = vol.resource
    root = ET.fromstring(build_domain_xml(vm))
    assert root.find("devices/disk/source/slices") is None
    assert root.find(f"metadata/{{{META_NS}}}vm/{{{META_NS}}}disk").get("virtual_size") is None
    assert dd.disks_from_xml(root) == [(vol.resource, CLUSTER)]


def test_resize_sliced_disk_rejected_before_volume_resize(provider, monkeypatch):
    from ibhics.hypervisor import DiskEdit, VMEdit

    p, _cli, vol = provision(provider)
    monkeypatch.setattr(dd, "Provider", lambda: p)
    old = spec()
    old.disks[0].resource = vol.resource
    old.disks[0].virtual_size = 20 * 1024**3
    root = ET.fromstring(build_domain_xml(old))
    d = object.__new__(lv.LibvirtDriver)
    d._volume = Mock()
    resize = []
    with pytest.raises(InvalidState, match="storage slice.*not supported"):
        d._edit_disks(
            root,
            root.find(f"metadata/{{{META_NS}}}vm"),
            "vm",
            SimpleNamespace(spec=old),
            VMEdit(disks=[DiskEdit(30, index=0)]),
            [],
            [],
            resize,
            [],
        )
    assert resize == []
    d._volume.assert_not_called()


@pytest.mark.parametrize("failure", [None, "command", "owner", "cluster"])
def test_list_and_get_vm_use_one_request_scoped_size_snapshot(provider, monkeypatch, failure):
    p, cli, vol = provision(provider)
    monkeypatch.setattr(
        lv,
        "libvirt",
        SimpleNamespace(
            VIR_DOMAIN_RUNNING=1,
            VIR_DOMAIN_PAUSED=3,
            VIR_DOMAIN_SHUTOFF=5,
            VIR_DOMAIN_SHUTDOWN=4,
            VIR_DOMAIN_CRASHED=6,
            libvirtError=type("LibvirtError", (Exception,), {}),
        ),
    )
    monkeypatch.setattr(dd, "Provider", lambda: p)
    driver = object.__new__(lv.LibvirtDriver)
    vm_spec = spec()
    vm_spec.disks[0].resource = vol.resource
    vm_spec.disks.append(replace(vm_spec.disks[0]))
    if failure == "cluster":
        vm_spec.disks[0].cluster_id = "2b3a67a4-6670-43ea-9292-e88f2f8cffdd"
    if failure == "owner":
        cli.definitions[0]["props"][dd.OWNER] = "foreign"
    xml = build_domain_xml(vm_spec)
    domain = SimpleNamespace(
        state=lambda: (lv.libvirt.VIR_DOMAIN_SHUTOFF, 0),
        XMLDesc=lambda flags: xml,
        UUIDString=lambda: "vm",
        autostart=lambda: False,
        blockInfo=Mock(return_value=(7 * 1024**3, 2 * 1024**3, 7 * 1024**3)),
    )
    driver._conn = SimpleNamespace(listAllDomains=lambda: [domain, domain])
    driver._lookup = lambda uuid: domain
    if failure == "command":
        p.command = Mock(side_effect=InvalidState("timeout"))
    for read in (driver.list_vms, lambda: [driver.get_vm("vm")]):
        cli.calls.clear()
        if failure == "command":
            p.command.reset_mock()
        rows = read()
        expected = 7 if failure else 20
        assert rows[0].spec.disks[0].size_gb == expected
        if failure == "command":
            assert p.command.call_count == 1
        else:
            assert len(cli.calls) == 1
            assert cli.calls[0][-2:] == ["volume-definition", "list"]
    # Ordinary disks never initialize the distributed provider.
    ordinary = build_domain_xml(VMSpec(name="local", disks=[]))
    domain.XMLDesc = lambda flags: ordinary
    cli.calls.clear()
    driver.list_vms()
    assert cli.calls == []
