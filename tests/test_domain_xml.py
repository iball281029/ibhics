import xml.etree.ElementTree as ET

import pytest

from ibhics.hypervisor import DiskSpec, Firmware, NicSpec, VMSpec
from ibhics.hypervisor.domain_xml import build_domain_xml, build_volume_xml, metadata_payload
from ibhics.hypervisor.libvirt_driver import _spec_from_xml


@pytest.mark.parametrize("registered", [False, True])
def test_metadata_payload_strips_all_namespaces_without_mutating(registered, monkeypatch):
    uri = "urn:ibhics:metadata-payload-test"
    monkeypatch.setattr(ET, "_namespace_map", dict(ET._namespace_map))
    if registered:
        ET.register_namespace("ibhics", uri)
    element = ET.fromstring(
        f'<vm xmlns="{uri}" xmlns:a="urn:attrs" a:owner="cluster">'
        '<disk a:dev="vda"><size>42 &amp; more</size></disk>tail</vm>'
    )
    before = ET.tostring(element)
    payload = metadata_payload(element)
    assert payload == (
        '<vm owner="cluster"><disk dev="vda"><size>42 &amp; more</size></disk>tail</vm>'
    )
    assert ET.tostring(element) == before


def spec(**kw):
    defaults = dict(
        name="db-01",
        vcpus=4,
        memory_mb=8192,
        disks=[DiskSpec(size_gb=100), DiskSpec(size_gb=500, backend="block", pool="san-lvm")],
        nics=[NicSpec(network="prod", mac="52:54:00:aa:bb:cc")],
    )
    defaults.update(kw)
    return VMSpec(**defaults)


def test_domain_basics():
    root = ET.fromstring(build_domain_xml(spec(), uuid="1234"))
    assert root.get("type") == "kvm"
    assert root.findtext("name") == "db-01"
    assert root.findtext("uuid") == "1234"
    assert root.find("vcpu").get("current") == "4" and root.findtext("vcpu") == "32"
    assert root.find("maxMemory").get("slots") == "16"  # room for hot-add
    assert root.find("cpu/numa/cell").get("memory") == "8192"
    assert root.find("memory").get("unit") == "MiB"
    assert root.findtext("memory") == "8192"
    assert root.find("cpu").get("mode") == "host-model"


def test_disks_map_to_volumes():
    disks = ET.fromstring(build_domain_xml(spec())).findall("./devices/disk[@device='disk']")
    assert [d.find("target").get("dev") for d in disks] == ["vda", "vdb"]
    for disk in disks:
        assert disk.find("driver").get("io") == "native"
        assert disk.find("driver").get("iothread") == "1"
        assert disk.find("target").get("bus") == "virtio"
    assert disks[0].find("driver").get("type") == "qcow2"
    assert disks[0].find("source").get("volume") == "db-01-disk0.qcow2"
    assert disks[1].find("driver").get("type") == "raw"
    # Block disks name the LV, so AppArmor's virt-aa-helper lets QEMU open it.
    assert disks[1].get("type") == "block"
    assert disks[1].find("source").attrib == {"dev": "/dev/ibhics_san_lvm/db-01-disk1"}


def test_block_disks_keep_their_pool_in_metadata():
    from ibhics.hypervisor import libvirt_driver as lv

    root = ET.fromstring(build_domain_xml(spec()))
    disks = root.findall("./devices/disk[@device='disk']")
    assert [lv.disk_source(root, d) for d in disks] == [
        ("default", "db-01-disk0.qcow2"),
        ("san-lvm", "db-01-disk1"),
    ]
    assert [d.pool for d in lv._spec_from_xml(ET.tostring(root, encoding="unicode")).disks] == [
        "default",
        "san-lvm",
    ]


def test_uefi_and_iso():
    root = ET.fromstring(build_domain_xml(spec(firmware=Firmware.UEFI, iso="/isos/win.iso")))
    assert root.find("os").get("firmware") == "efi"
    assert [b.get("dev") for b in root.findall("./os/boot")] == ["cdrom", "hd"]
    assert root.find("./devices/disk[@device='cdrom']/source").get("file") == "/isos/win.iso"


def test_vnc_listens_locally():
    graphics = ET.fromstring(build_domain_xml(spec())).find("./devices/graphics")
    assert graphics.get("listen") == "127.0.0.1"


def test_volume_xml():
    file_vol = ET.fromstring(build_volume_xml("vm", 0, DiskSpec(size_gb=20)))
    assert file_vol.findtext("capacity") == "20"
    assert file_vol.find("./target/format").get("type") == "qcow2"
    block_vol = ET.fromstring(build_volume_xml("vm", 1, DiskSpec(size_gb=20, backend="block")))
    assert block_vol.find("target") is None


def test_round_trip_through_libvirt_xml():
    original = spec(firmware=Firmware.UEFI, iso="/isos/x.iso", description="primary db")
    parsed = _spec_from_xml(build_domain_xml(original))
    assert parsed.name == original.name
    assert parsed.vcpus == 4
    assert parsed.memory_mb == 8192
    assert parsed.firmware == Firmware.UEFI
    assert [d.backend for d in parsed.disks] == ["file", "block"]
    assert parsed.nics[0].mac == "52:54:00:aa:bb:cc"
    assert parsed.iso == "/isos/x.iso"
    assert parsed.description == "primary db"


def test_invalid_name_rejected():
    with pytest.raises(ValueError):
        build_domain_xml(spec(name="no spaces"))


def test_hand_written_bridge_nic_is_counted():
    from ibhics.hypervisor import libvirt_driver as lv

    xml = (
        "<domain><name>z</name><memory unit='KiB'>1048576</memory><vcpu>1</vcpu><devices>"
        "<interface type='bridge'><source bridge='br0'/><mac address='00:50:56:01:02:03'/>"
        "</interface></devices></domain>"
    )
    (nic,) = lv._spec_from_xml(xml).nics
    assert (nic.network, nic.mac) == ("br0", "00:50:56:01:02:03")


def test_driver_cd_is_a_second_drive():
    xml = build_domain_xml(spec(driver_iso="/var/lib/ibhics/tools/guest-tools.iso"))
    drives = ET.fromstring(xml).findall("./devices/disk[@device='cdrom']")
    assert [d.find("target").get("dev") for d in drives] == ["sda", "sdb"]
    parsed = _spec_from_xml(xml)
    assert parsed.iso is None  # the first drive stays empty for the install disc
    assert parsed.driver_iso == "/var/lib/ibhics/tools/guest-tools.iso"
