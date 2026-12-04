"""No host commands: exercise the real driver transaction against libvirt/sysfs mocks."""

import json
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ibhics.hypervisor import InvalidState
from ibhics.hypervisor import libvirt_driver as lv
from ibhics.hypervisor import network_changes as changes
from ibhics.hypervisor.containers import ContainerInfo, ContainerSpec


class LibvirtError(Exception):
    pass


class Network:
    def __init__(self, conn, xml):
        self.conn, self.xml, self.active, self.auto = conn, xml, False, 1
        self.key = ET.fromstring(xml).findtext("name")

    def XMLDesc(self, flag):  # noqa: N802
        return self.xml

    def isActive(self):  # noqa: N802
        return self.active

    def autostart(self):
        return self.auto

    def setAutostart(self, value):  # noqa: N802
        self.auto = value

    def create(self):
        self.active = True

    def destroy(self):
        self.active = False

    def undefine(self):
        self.conn.nets.pop(self.key, None)

    def name(self):
        return self.key


class Domain:
    def __init__(self):
        iface = (
            "<interface type='network'><mac address='52:54:00:01:02:03'/>"
            "<source network='service'/><target dev='vnet0'/><model type='virtio'/>"
            "<address type='pci' slot='0x01'/></interface>"
        )
        self.xml = {
            0: f"<domain><devices>{iface}</devices></domain>",
            2: f"<domain><devices>{iface}</devices></domain>",
        }
        self.sent = []
        self.active = True

    def XMLDesc(self, flags):  # noqa: N802
        return self.xml[flags]

    def isActive(self):  # noqa: N802
        return self.active

    def name(self):
        return "web"

    def updateDeviceFlags(self, xml, flag):  # noqa: N802
        self.sent.append((xml, flag))
        root = ET.fromstring(self.xml[0 if flag == 1 else 2])
        devices = root.find("devices")
        devices.remove(devices.find("interface"))
        devices.append(ET.fromstring(xml))
        self.xml[0 if flag == 1 else 2] = ET.tostring(root, encoding="unicode")


class Connection:
    def __init__(self):
        self.nets = {}
        self.dom = Domain()
        self.networkDefineXML(
            "<network><name>service</name><uuid>original-uuid</uuid>"
            "<forward mode='bridge'/><bridge name='ibr101'/></network>"
        ).create()

    def networkDefineXML(self, xml):  # noqa: N802
        n = Network(self, xml)
        self.nets[n.key] = n
        return n

    def networkLookupByName(self, name):  # noqa: N802
        if name not in self.nets:
            raise LibvirtError(name)
        return self.nets[name]

    def listAllNetworks(self):  # noqa: N802
        return list(self.nets.values())

    def listAllDomains(self):  # noqa: N802
        return [self.dom]


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setattr(
        lv,
        "libvirt",
        SimpleNamespace(
            VIR_DOMAIN_AFFECT_CONFIG=2,
            VIR_DOMAIN_AFFECT_LIVE=1,
            VIR_DOMAIN_XML_INACTIVE=2,
            libvirtError=LibvirtError,
        ),
    )
    driver = lv.LibvirtDriver.__new__(lv.LibvirtDriver)
    driver._conn = Connection()
    driver.refresh_network_firewall = Mock()
    masters = {"vnet0": "ibr101", "vethct": "ibr101"}
    monkeypatch.setattr(changes, "port_bridge", lambda p: masters[p])
    sys = tmp_path / "sys"
    ports = sys / "ibr101" / "brif"
    ports.mkdir(parents=True)
    (ports / "br0.101").touch()

    def mapped_path(path):
        return sys if path == "/sys/class/net" else Path(path)

    monkeypatch.setattr(changes, "Path", mapped_path)
    monkeypatch.setattr(changes, "vlan_iface_file", lambda vlan: str(tmp_path / f"vlan{vlan}"))
    (tmp_path / "vlan101").write_text("original iface")
    calls = []

    def run(cmd):
        calls.append(cmd)
        if cmd[:3] == ["ip", "link", "set"]:
            masters[cmd[3]] = cmd[5]

    driver.run = run

    def drop(vlan):
        assert all(b != f"ibr{vlan}" for b in masters.values()), "drop only after empty"
        calls.append(["ifdown", f"ibr{vlan}"])
        (tmp_path / f"vlan{vlan}").unlink(missing_ok=True)

    driver._drop_vlan = drop
    home = tmp_path / "ct"
    home.mkdir()
    (home / "config").write_text(
        "lxc.net.0.link = ibr101\nlxc.net.0.veth.pair = vethct\nlxc.rootfs.path = dir:/original\n"
    )
    (home / "ibhics.json").write_text(
        json.dumps({"name": "ct", "network": "service", "owner_node": "node1"})
    )
    ct = ContainerInfo(ContainerSpec("ct", network="service"), state="running")
    containers = SimpleNamespace(list=lambda: [ct], _find=lambda name: (tmp_path, ct.spec))
    driver.containers = lambda: containers
    return SimpleNamespace(
        driver=driver,
        masters=masters,
        calls=calls,
        home=home,
        tmp=tmp_path,
        ports=ports,
        containers=containers,
    )


def test_retag_live_tap_veth_and_persistent_config_without_stop(local):
    d = local.driver
    info = d.retag_network("service", 200)
    assert info.bridge == "ibr200"
    assert local.masters == {"vnet0": "ibr200", "vethct": "ibr200"}
    assert ["ip", "link", "set", "vnet0", "master", "ibr200"] in local.calls
    assert ["ip", "link", "set", "vethct", "master", "ibr200"] in local.calls
    assert "lxc.net.0.link = ibr200" in (local.home / "config").read_text()
    assert "lxc.rootfs.path = dir:/original" in (local.home / "config").read_text()
    assert d._conn.dom.active
    assert not d._conn.dom.sent  # retag preserves the source name; move the Linux port.
    assert not (local.tmp / "vlan101").exists()
    assert local.calls[-1] == ["ifdown", "ibr101"]
    assert ET.fromstring(d._conn.nets["service"].xml).findtext("uuid") == "original-uuid"


def test_retag_keeps_iface_when_bridge_has_unmanaged_port(local):
    (local.ports / "unmanaged").touch()
    local.driver.retag_network("service", 200)
    assert (local.tmp / "vlan101").exists()


def test_retag_failure_mid_move_restores_ports_network_files(local):
    before = (local.home / "config").read_text()
    run = local.driver.run
    failed = False

    def fail(cmd):
        nonlocal failed
        run(cmd)
        if cmd == ["ip", "link", "set", "vethct", "master", "ibr200"] and not failed:
            failed = True
            raise InvalidState("injected after veth move")

    local.driver.run = fail
    with pytest.raises(InvalidState, match="injected"):
        local.driver.retag_network("service", 200)
    assert local.masters == {"vnet0": "ibr101", "vethct": "ibr101"}
    assert local.driver.list_networks()[0].bridge == "ibr101"
    assert (local.home / "config").read_text() == before
    assert (local.tmp / "vlan101").read_text() == "original iface"
    assert not (local.tmp / "vlan200").exists()


def test_rename_live_and_persistent_xml_and_container_spec(local):
    d = local.driver
    d.rename_network("service", "renamed")
    assert set(d._conn.nets) == {"renamed"}
    for flag in (0, 2):
        assert (
            ET.fromstring(d._conn.dom.XMLDesc(flag)).find("devices/interface/source").get("network")
            == "renamed"
        )
    sent = d._conn.dom.sent
    assert {flag for _, flag in sent} == {1, 2}
    live = ET.fromstring(next(xml for xml, flag in sent if flag == 1))
    assert live.find("source").attrib == {"network": "renamed"}
    assert live.find("mac").get("address") == "52:54:00:01:02:03"
    assert live.find("address") is None and live.find("target") is None
    cfg = ET.fromstring(next(xml for xml, flag in sent if flag == 2))
    assert cfg.find("address").get("slot") == "0x01"
    assert json.loads((local.home / "ibhics.json").read_text()) == {
        "name": "ct",
        "network": "renamed",
        "owner_node": "node1",
    }
    assert (local.tmp / "vlan101").exists()
    assert not local.calls


def test_rename_failure_restores_xml_and_old_name(local, monkeypatch):
    dom = local.driver._conn.dom
    original = dom.updateDeviceFlags
    failed = False

    def fail(xml, flag):
        nonlocal failed
        original(xml, flag)
        if flag == 1 and not failed:
            failed = True
            raise InvalidState("injected live rename failure")

    monkeypatch.setattr(dom, "updateDeviceFlags", fail)
    with pytest.raises(InvalidState, match="injected"):
        local.driver.rename_network("service", "renamed")
    assert set(local.driver._conn.nets) == {"service"}
    for flag in (0, 2):
        assert (
            ET.fromstring(dom.XMLDesc(flag)).find("devices/interface/source").get("network")
            == "service"
        )
    assert json.loads((local.home / "ibhics.json").read_text())["network"] == "service"


def test_container_peer_discovery_uses_namespace_index(local):
    (local.home / "config").write_text("lxc.net.0.link = ibr101\n")
    local.containers._lxc = Mock(return_value="123\n")
    local.containers._run = Mock(
        side_effect=[(0, '[{"link_index": 77}]'), (0, '[{"ifindex":77,"ifname":"vethct"}]')]
    )
    local.driver.retag_network("service", 200)
    assert local.containers._run.call_args_list[0].args[0] == [
        "nsenter",
        "-t",
        "123",
        "-n",
        "ip",
        "-j",
        "link",
        "show",
        "dev",
        "eth0",
    ]
    assert local.masters["vethct"] == "ibr200"


def test_port_verification_failure_rolls_back(local, monkeypatch):
    def bridge(port):
        if local.masters[port] == "ibr200":
            return "wrong-bridge"
        return local.masters[port]

    monkeypatch.setattr(changes, "port_bridge", bridge)
    with pytest.raises(InvalidState, match="did not move"):
        local.driver.retag_network("service", 200)
    assert local.masters["vnet0"] == "ibr101"
    assert local.driver.list_networks()[0].bridge == "ibr101"


def test_retag_firewall_failure_rolls_back_bridge_and_reapplies_rules(local):
    seen = []

    def apply():
        bridge = local.driver.list_networks()[0].bridge
        seen.append(bridge)
        if bridge == "ibr200":
            raise InvalidState("injected firewall failure")

    local.driver.refresh_network_firewall = apply
    with pytest.raises(InvalidState, match="firewall failure"):
        local.driver.retag_network("service", 200)
    assert seen == ["ibr200", "ibr101"]
    assert local.masters == {"vnet0": "ibr101", "vethct": "ibr101"}
    assert "link = ibr101" in (local.home / "config").read_text()


@pytest.mark.parametrize("operation", ["retag", "rename"])
def test_network_definition_failure_rolls_back(local, monkeypatch, operation):
    original = local.driver._conn.networkDefineXML
    failed = False

    def fail(xml):
        nonlocal failed
        result = original(xml)
        if not failed:
            failed = True
            raise InvalidState("injected after define")
        return result

    monkeypatch.setattr(local.driver._conn, "networkDefineXML", fail)
    with pytest.raises(InvalidState, match="after define"):
        if operation == "retag":
            local.driver.retag_network("service", 200)
        else:
            local.driver.rename_network("service", "renamed")
    assert set(local.driver._conn.nets) == {"service"}
    assert local.driver.list_networks()[0].bridge == "ibr101"
    assert local.masters == {"vnet0": "ibr101", "vethct": "ibr101"}


def test_stopped_domain_rename_only_updates_config(local):
    local.driver._conn.dom.active = False
    local.driver.rename_network("service", "renamed")
    assert [f for _, f in local.driver._conn.dom.sent] == [2]


def test_running_rename_rejects_unapplied_persistent_xml(local, monkeypatch):
    original = local.driver._conn.dom.updateDeviceFlags

    def ignored(xml, flag):
        if flag == 1:
            original(xml, flag)

    monkeypatch.setattr(local.driver._conn.dom, "updateDeviceFlags", ignored)
    with pytest.raises(InvalidState, match="did not change"):
        local.driver.rename_network("service", "renamed")
    assert set(local.driver._conn.nets) == {"service"}


def test_tombstone_delete_does_not_drop_shared_rename_bridge(local):
    d = local.driver
    d._conn.listAllDomains = lambda: []
    d._conn.networkDefineXML(
        "<network><name>renamed</name><forward mode='bridge'/><bridge name='ibr101'/></network>"
    ).create()
    d.delete_network("service")
    assert set(d._conn.nets) == {"renamed"}
    assert (local.tmp / "vlan101").exists()
    assert not local.calls


def test_firewall_rebind_does_not_flush_other_network_addresses(local, monkeypatch):
    state = local.tmp / "edge.json"
    state.write_text(
        json.dumps(
            {
                "config": {"rules": [{"name": "deny-service", "action": "deny", "src": "service"}]},
                "router": False,
            }
        )
    )
    rules = local.tmp / "edge.nft"
    monkeypatch.setattr(lv.edge, "EDGE_STATE", str(state))
    monkeypatch.setattr(lv, "Path", lambda p: rules if p == "/etc/ibhics/edge.nft" else Path(p))
    original = state.read_text()
    lv.LibvirtDriver.refresh_network_firewall(local.driver)
    assert "ibr101" in rules.read_text()
    assert local.calls == [["nft", "-f", str(rules)]]
    assert state.read_text() == original
