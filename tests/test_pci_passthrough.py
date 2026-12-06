"""Local synthetic sysfs and in-process agents: no real PCI device is touched."""

import copy
import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_balancer import env as balance_env  # noqa: F401
from test_balancer import warm
from test_ha import beat, fail_node2
from test_migration import Env

from ibhics.hypervisor import InvalidState, VMEdit, VMSpec, pci
from ibhics.hypervisor import libvirt_driver as lv
from ibhics.hypervisor.domain_xml import META_NS, build_domain_xml
from ibhics.hypervisor.fake import FakeDriver
from ibhics.hypervisor.serialize import spec_from_json, spec_to_json
from ibhics.manager import create_app
from ibhics.manager.auth import Auth, Role
from ibhics.manager.ha import HighAvailability
from ibhics.manager.pci_ha import remap_definition

GPU = "0000:01:00.0"
AUDIO = "0000:01:00.1"
BMC = "0000:02:00.0"
NIC = "0000:03:00.0"


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(value))


@pytest.fixture
def sysfs(tmp_path):
    def device(address, cls, group, driver="", vendor="10de", dev="1234"):
        path = tmp_path / "sys/bus/pci/devices" / address
        for key, value in {
            "class": "0x" + cls,
            "vendor": "0x" + vendor,
            "device": "0x" + dev,
            "numa_node": "1",
        }.items():
            write(path / key, value)
        group_path = tmp_path / "sys/kernel/iommu_groups" / str(group)
        (group_path / "devices").mkdir(parents=True, exist_ok=True)
        (path / "iommu_group").symlink_to(group_path, target_is_directory=True)
        (group_path / "devices" / address).symlink_to(path, target_is_directory=True)
        if driver:
            target = tmp_path / "sys/bus/pci/drivers" / driver
            target.mkdir(parents=True, exist_ok=True)
            (path / "driver").symlink_to(target, target_is_directory=True)
        return path

    gpu = device(GPU, "030000", 1, "nvidia")
    device(AUDIO, "040300", 1, "snd_hda_intel", dev="5678")
    device(BMC, "030000", 2, "ast", vendor="1a03", dev="2000")
    nic = device(NIC, "020000", 3, "ixgbe", vendor="8086")
    (nic / "net/eth0").mkdir(parents=True)
    device("0000:04:00.0", "010802", 4, "nvme")
    device("0000:05:00.0", "010700", 5, "mpt3sas")
    write(gpu / "sriov_totalvfs", 8)
    write(gpu / "sriov_numvfs", 2)
    profile = gpu / "mdev_supported_types/nvidia-1"
    for key, value in {
        "name": "GRID 1Q",
        "available_instances": "2",
        "description": "1 GB framebuffer",
        "create": "",
    }.items():
        write(profile / key, value)
    alt = tmp_path / "sys/class/mdev_bus" / GPU / "mdev_supported_types/amd-2"
    write(alt / "name", "AMD profile")
    write(alt / "available_instances", 1)
    write(tmp_path / "proc/cmdline", "intel_iommu=on iommu=pt")

    def run(command):
        if command[0] == "ip":
            return 0, "2: eth0    inet 10.0.0.1/24 scope global eth0\n"
        if command[0] == "lspci":
            return 0, f"{GPU} VGA compatible controller: NVIDIA [10de:1234]\n"
        return 0, ""

    return tmp_path, run, device


def catalog(sysfs):
    root, run, _ = sysfs
    return pci.inventory(root, run)


def hostdev(address=GPU, kind="pci", **extra):
    return {"address": address, "kind": kind, **extra}


def test_inventory(sysfs):
    data = catalog(sysfs)
    rows = {d["address"]: d for d in data["devices"]}
    assert data["iommu"]
    assert rows[GPU]["eligibility"] == "ready"
    assert rows[GPU]["group_members"] == [GPU, AUDIO]
    assert rows[GPU]["numa_node"] == 1
    assert rows[GPU]["sriov_totalvfs"] == 8 and rows[GPU]["sriov_numvfs"] == 2
    assert rows[GPU]["name"].startswith("VGA compatible controller")
    profiles = {p["id"]: p for p in rows[GPU]["mdev_types"]}
    assert profiles["nvidia-1"]["available_instances"] == 2
    assert profiles["amd-2"]["name"] == "AMD profile"
    assert rows[BMC]["eligibility"] == "host_console"
    assert rows[NIC]["eligibility"] == "in_use_by_host"
    assert rows["0000:04:00.0"]["kind"] == "nvme"
    assert rows["0000:05:00.0"]["eligibility"] == "in_use_by_host"
    with pytest.raises(InvalidState, match="shared_group"):
        pci.check([hostdev()], data)
    devices = pci.expanded([hostdev(multifunction=True)], data)
    assert [d["address"] for d in devices] == [GPU, AUDIO]
    pci.check(devices, data)


def test_console_boot_flag_and_sole_vga(sysfs):
    root, run, _ = sysfs
    write(root / "sys/bus/pci/devices" / GPU / "boot_vga", 1)
    assert catalog(sysfs)["devices"][0]["eligibility"] == "host_console"
    write(root / "sys/bus/pci/devices" / GPU / "boot_vga", 0)
    write(root / "sys/bus/pci/devices" / BMC / "class", "0x030200")
    assert catalog(sysfs)["devices"][0]["eligibility"] == "host_console"
    assert pci.inventory(root, run)["devices"][2]["eligibility"] == "host_console"


def test_shared_group_and_bridge_guard(sysfs):
    root, _, device = sysfs
    device("0000:01:01.0", "020000", 1, "ixgbe")
    assert catalog(sysfs)["devices"][0]["eligibility"] == "shared_group"
    net = root / "sys/bus/pci/devices" / NIC / "net/eth0"
    (net / "master").symlink_to(net, target_is_directory=True)
    data = pci.inventory(root, lambda command: (0, ""))
    assert (
        next(d for d in data["devices"] if d["address"] == NIC)["eligibility"] == "in_use_by_host"
    )


@pytest.mark.parametrize(
    "cmdline,logs,enabled",
    [("", "", False), ("", "DMAR: IOMMU enabled", True), ("amd_iommu=on iommu=pt", "", True)],
)
def test_iommu_evidence(sysfs, cmdline, logs, enabled):
    root, _, _ = sysfs
    write(root / "proc/cmdline", cmdline)
    data = pci.inventory(root, lambda command: (0, logs if command == ["dmesg"] else ""))
    assert data["iommu"] is enabled
    assert data["devices"][0]["eligibility"] == ("ready" if enabled else "needs_iommu")
    assert "update-grub" in data["guidance"] and "ACS" not in data["guidance"]


def test_missing_iommu_groups(tmp_path):
    assert not pci.inventory(tmp_path, lambda command: (127, ""))["iommu"]


def test_pci_xml_roundtrip(sysfs):
    spec = VMSpec(
        name="gpu",
        hostdevs=pci.expanded([hostdev(multifunction=True, rom_bar=False)], catalog(sysfs)),
        kvm_hidden=True,
    )
    xml = build_domain_xml(spec)
    root = ET.fromstring(xml)
    assert len(root.findall("devices/hostdev[@managed='yes']")) == 2
    assert root.find("devices/hostdev/source/address").get("bus") == "0x01"
    assert root.find("devices/hostdev/rom").get("bar") == "off"
    assert root.find("devices/memballoon").get("model") == "none"
    assert root.find("memoryBacking/locked") is not None
    assert root.find("features/kvm/hidden").get("state") == "on"
    assert len(root.find("features/hyperv/vendor_id").get("value")) == 12
    parsed = lv._spec_from_xml(xml)
    assert parsed.hostdevs == spec.hostdevs and parsed.kvm_hidden
    assert spec_from_json(spec_to_json(spec)).hostdevs == spec.hostdevs


def test_mdev_xml_and_validation():
    spec = VMSpec(name="vgpu", hostdevs=[hostdev(kind="mdev", mdev_type="nvidia-1")])
    root = ET.fromstring(build_domain_xml(spec))
    assert root.find("devices/hostdev[@type='mdev']").get("model") == "vfio-pci"
    assert root.find("devices/hostdev/source/address").get("uuid") == spec.hostdevs[0]["mdev_uuid"]
    assert lv._spec_from_xml(ET.tostring(root, encoding="unicode")).hostdevs == spec.hostdevs
    for d in [
        hostdev("../../bad"),
        hostdev(kind="mdev", mdev_type="../bad"),
        hostdev(kind="other"),
        hostdev(rom_bar="yes"),
    ]:
        with pytest.raises(ValueError):
            VMSpec(name="bad", hostdevs=[d]).validate()


def test_legacy_xml_byte_for_byte():
    # Generated from HEAD's pre-feature domain_xml.py, not from the implementation under test.
    for fixture in json.loads((Path(__file__).parent / "fixtures/pci_legacy_xml.json").read_text()):
        assert build_domain_xml(spec_from_json(fixture["spec"])) == fixture["xml"]


def test_api_remote_inventory_settings_conflicts(sysfs, tmp_path):
    env = Env(tmp_path)
    env.node2.pci_catalog = catalog(sysfs)
    client = env.client
    assert client.get("/api/v1/nodes/node2/pci").json()["iommu"]
    assert client.get("/api/v1/gpu-overview").json()["nodes"][1]["devices"][0]["address"] == GPU
    payload = {"name": "gpu", "node": "node2", "hostdevs": [hostdev(multifunction=True)]}
    response = client.post("/api/v1/vms", json=payload)
    assert response.status_code == 201, response.text
    vm = response.json()
    assert len(vm["hostdevs"]) == 2 and vm["node"] == "node2"
    uuid = vm["uuid"]
    assert client.post("/api/v1/vms", json={**payload, "name": "conflict"}).status_code == 409
    path = f"/api/v1/vms/{uuid}"
    assert client.post(path + "/start").status_code == 200
    assert client.patch(path, json={"hostdevs": []}).status_code == 409
    assert client.post(path + "/stop", json={"force": True}).status_code == 200
    assert client.patch(path, json={"hostdevs": []}).json()["hostdevs"] == []
    assert (
        client.post("/api/v1/vms", json={**payload, "name": "no-node", "node": None}).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/vms", json={**payload, "name": "console", "hostdevs": [hostdev(BMC)]}
        ).status_code
        == 409
    )


def test_start_rechecks_and_mdev_capacity(sysfs):
    driver = FakeDriver()
    driver.pci_catalog = catalog(sysfs)
    vm = driver.create_vm(
        VMSpec(name="vgpu", hostdevs=[hostdev(kind="mdev", mdev_type="nvidia-1")])
    )
    driver.pci_catalog["devices"][0]["mdev_types"][0]["available_instances"] = 0
    # Locate profile without relying on filesystem order.
    for p in driver.pci_catalog["devices"][0]["mdev_types"]:
        p["available_instances"] = 0
    with pytest.raises(InvalidState, match="profile unavailable"):
        driver.start_vm(vm.uuid)
    driver.update_vm(vm.uuid, VMEdit(hostdevs=[]))
    driver.start_vm(vm.uuid)


def test_migration_and_balance_guards(balance_env, sysfs):  # noqa: F811
    env = balance_env
    env.node1.pci_catalog = catalog(sysfs)
    env.node1.stop_vm(env.uuid, force=True)
    env.node1.update_vm(env.uuid, VMEdit(hostdevs=[hostdev(multifunction=True)]))
    env.node1.start_vm(env.uuid)
    with pytest.raises(InvalidState, match="VM uses a passthrough device on node1"):
        env.migrations.plan(env.uuid, "node2", copy_storage=False)
    env.b.configure("auto")
    warm(env, tick=True)
    assert env.migrations.jobs() == []
    assert env.b.status()["recommendation"] is None


@pytest.mark.parametrize("matching", [False, True])
def test_ha_uses_cached_identity_and_ready_match(sysfs, tmp_path, matching):
    env = Env(tmp_path)
    env.add_shared_pool()
    env.node2.pci_catalog = catalog(sysfs)
    if matching:
        env.node1.pci_catalog = copy.deepcopy(catalog(sysfs))
        for d in env.node1.pci_catalog["devices"]:
            if d["address"] in (GPU, AUDIO):
                d["address"] = d["address"].replace(":01:", ":09:")
                d["group_members"] = [a.replace(":01:", ":09:") for a in d["group_members"]]
    uuid = env.create_vm("protected", pool="shared", node="node2", start=False)
    env.node2.update_vm(uuid, VMEdit(hostdevs=[hostdev(multifunction=True)]))
    env.node2.start_vm(uuid)
    env.ha = HighAvailability(env.cluster, grace_s=90)
    env.ha.set_enabled(uuid, True)
    beat(env)
    assert env.ha.records[uuid]["hostdevs"][0]["vendor"] == "10de"
    fail_node2(env)
    if matching:
        vm = env.node1.get_vm(uuid)
        assert vm.state == "running" and vm.spec.hostdevs[0]["address"] == "0000:09:00.0"
    else:
        assert not env.node1.list_vms()
        assert "no matching ready passthrough" in env.ha.events[-1]["error"]


def test_ha_vgpu_xml_remap(sysfs):
    spec = VMSpec(name="vgpu", hostdevs=[hostdev(kind="mdev", mdev_type="nvidia-1")])
    xml = build_domain_xml(spec)
    requirements = [{"config": spec.hostdevs[0], "vendor": "10de", "device": "1234"}]
    result = lv._spec_from_xml(remap_definition(xml, requirements, catalog(sysfs)))
    assert result.hostdevs[0]["mdev_uuid"] != spec.hostdevs[0]["mdev_uuid"]
    requirements[0]["config"] = {**spec.hostdevs[0], "mdev_type": "missing"}
    with pytest.raises(InvalidState, match="no matching"):
        remap_definition(xml, requirements, catalog(sysfs))


def test_mdev_create_reuse_ownership_and_cleanup(sysfs):
    root, _, _ = sysfs
    d = hostdev(kind="mdev", mdev_type="nvidia-1")
    pci.validate_hostdevs([d], "vgpu")
    paths = pci.create_mdevs([d], root)
    assert (
        root / "sys/bus/pci/devices" / GPU / "mdev_supported_types/nvidia-1/create"
    ).read_text() == d["mdev_uuid"]
    instance = paths[0]
    instance.mkdir(parents=True)
    (instance / "mdev_type").symlink_to(
        root / "sys/bus/pci/devices" / GPU / "mdev_supported_types/nvidia-1",
        target_is_directory=True,
    )
    with pytest.raises(InvalidState, match="not owned"):
        pci.create_mdevs([d], root)
    assert pci.create_mdevs([d], root, owned=[d["mdev_uuid"]]) == []
    pci.remove_mdevs(paths)
    assert (instance / "remove").read_text() == "1"


def test_permission_requires_vm_edit_plus_cluster(sysfs, tmp_path):
    driver = FakeDriver()
    driver.pci_catalog = catalog(sysfs)
    auth = Auth(state_path=tmp_path / "auth.json")
    auth.bootstrap("Admin-pass-123")
    auth.add_user("ops", Role.OPERATOR, "Ops-pass-123")
    auth._users["ops"].must_change_password = False
    client = TestClient(create_app(driver, auth=auth))
    assert (
        client.post(
            "/api/v1/auth/login", json={"username": "ops", "password": "Ops-pass-123"}
        ).status_code
        == 200
    )
    node = client.get("/api/v1/cluster").json()["members"][0]["name"]
    response = client.post(
        "/api/v1/vms",
        json={"name": "denied", "node": node, "hostdevs": [hostdev(multifunction=True)]},
    )
    assert response.status_code == 403
    # Unrelated VM editing remains available to the operator.
    assert client.post("/api/v1/vms", json={"name": "plain"}).status_code == 201


def test_domain_metadata_cannot_hide_attached_devices():
    spec = VMSpec(name="gpu", hostdevs=[hostdev()])
    root = ET.fromstring(build_domain_xml(spec))
    root.find(f"metadata/{{{META_NS}}}vm/{{{META_NS}}}hostdevs").text = "[]"
    with pytest.raises(InvalidState, match="does not match"):
        lv._spec_from_xml(ET.tostring(root, encoding="unicode"))


def test_ha_refuses_legacy_record_without_identity(sysfs, tmp_path):
    env = Env(tmp_path)
    env.node2.pci_catalog = catalog(sysfs)
    env.node1.pci_catalog = catalog(sysfs)
    vm = env.node2.create_vm(VMSpec(name="old-record", hostdevs=[hostdev(multifunction=True)]))
    ha = HighAvailability(env.cluster)
    ha._restart_one(
        vm.uuid,
        {"name": vm.spec.name, "definition": env.node2.vm_definition(vm.uuid)},
        env.cluster.member("node2"),
    )
    assert not env.node1.list_vms()
    assert "identity cached" in ha.events[-1]["error"]


@pytest.mark.parametrize("failure", [False, True])
def test_libvirt_mdev_start_persists_ownership_and_cleans_failure(sysfs, monkeypatch, failure):
    import types

    root, _, _ = sysfs
    spec = VMSpec(name="vgpu", hostdevs=[hostdev(kind="mdev", mdev_type="nvidia-1")])
    xml = build_domain_xml(spec)
    calls = []

    class Domain:
        def XMLDesc(self, flags):
            return xml

        def isActive(self):
            return False

        def create(self):
            calls.append("start")
            if failure:
                raise InvalidState("test start failed")

    dom = Domain()
    driver = object.__new__(lv.LibvirtDriver)
    driver._lookup = lambda uuid: dom
    driver._info = lambda domain: "started"
    driver.pci_inventory = lambda: catalog(sysfs)
    driver._nvram_qcow2 = lambda domain: None
    driver._add_tablet = lambda domain: None
    driver._enforce_disk_error_policy = lambda domain: None
    driver._normalize_disk_io = lambda domain: None

    def define(value):
        nonlocal xml
        xml = value
        return dom

    driver._conn = types.SimpleNamespace(defineXML=define)
    monkeypatch.setattr(lv, "libvirt", types.SimpleNamespace(libvirtError=OSError))
    real_create = pci.create_mdevs

    def create(devices, owned):
        paths = real_create(devices, root, owned)
        for path in paths:
            path.mkdir(parents=True)
        return paths

    monkeypatch.setattr(pci, "create_mdevs", create)
    if failure:
        with pytest.raises(InvalidState, match="start failed"):
            driver.start_vm("uuid")
        assert (
            root / "sys/bus/mdev/devices" / spec.hostdevs[0]["mdev_uuid"] / "remove"
        ).read_text() == "1"
    else:
        assert driver.start_vm("uuid") == "started"
    assert calls == ["start"]
    assert (
        ET.fromstring(xml).find(f"metadata/{{{META_NS}}}vm/{{{META_NS}}}mdev-owned").get("uuid")
        == spec.hostdevs[0]["mdev_uuid"]
    )
