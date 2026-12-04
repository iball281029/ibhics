"""Local network transactions. Never stop domains or containers to move their ports."""

from __future__ import annotations

import copy
import json
import logging
import threading
import xml.etree.ElementTree as ET
from pathlib import Path

from .base import InvalidState, NetworkInfo, NetworkSpec
from .net_xml import render_vlan_iface, vlan_bridge, vlan_iface_file


def port_bridge(port: str) -> str:
    master = Path("/sys/class/net") / port / "master"
    if not master.exists():
        raise InvalidState(f"port {port!r} has no bridge master")
    return master.resolve().name


def move_port(driver, port, bridge):
    driver.run(["ip", "link", "set", port, "master", bridge])
    if port_bridge(port) != bridge:
        raise InvalidState(f"port {port!r} did not move to {bridge!r}")


def container_plan(containers, name, new_name, old_bridge, new_bridge):
    """Discover exact host peers before mutation; never guess from bridge membership."""
    files, ports = [], []
    for ct in containers.list():
        indices = [i for i, c in enumerate(ct.spec.interfaces()) if c["network"] == name]
        if not indices:
            continue
        base, spec = containers._find(ct.spec.name)
        home = base / spec.name
        cfg = home / "config"
        content = cfg.read_text()
        lines = content.splitlines()
        if ct.state == "running" and old_bridge != new_bridge:
            for i in indices:
                key = f"lxc.net.{i}.veth.pair"
                port = next(
                    (
                        s.split("=", 1)[1].strip()
                        for s in lines
                        if s.split("=", 1)[0].strip() == key
                    ),
                    "",
                )
                if not port:
                    pid = containers._lxc("info", base, spec.name, "-p", "-H").strip()
                    if not pid.isdigit():
                        raise InvalidState(f"cannot discover container PID: {spec.name}")
                    code, out = containers._run(
                        ["nsenter", "-t", pid, "-n", "ip", "-j", "link", "show", "dev", f"eth{i}"]
                    )
                    if code:
                        raise InvalidState(f"cannot discover container peer: {spec.name}/eth{i}")
                    peer = json.loads(out)[0]["link_index"]
                    code, out = containers._run(["ip", "-j", "link", "show"])
                    if code:
                        raise InvalidState("cannot list host veth peers")
                    port = next((p["ifname"] for p in json.loads(out) if p["ifindex"] == peer), "")
                if not port or port_bridge(port) != old_bridge:
                    raise InvalidState(f"cannot verify host peer: {spec.name}/eth{i}")
                ports.append(port)
        for i in indices:
            key = f"lxc.net.{i}.link"
            matches = [j for j, s in enumerate(lines) if s.split("=", 1)[0].strip() == key]
            if len(matches) != 1:
                raise InvalidState(f"missing/duplicate {key} in {cfg}")
            lines[matches[0]] = f"{key} = {new_bridge}"
        files.append((cfg, content, "\n".join(lines) + "\n"))
        if name != new_name:
            meta = home / "ibhics.json"
            raw = meta.read_text()
            # Preserve ownership and any fields not represented by ContainerSpec.
            data = json.loads(raw)
            if data.get("network", "default") == name:
                data["network"] = new_name
            for card in data.get("nics", []):
                if card.get("network") == name:
                    card["network"] = new_name
            files.append((meta, raw, json.dumps(data)))
    return files, ports


def change_network(driver, name, *, vlan=None, new_name=None):
    lock = driver.__dict__.setdefault("_network_change_lock", threading.RLock())
    with lock:
        return _change_network(driver, name, vlan=vlan, new_name=new_name)


def _change_network(driver, name, *, vlan=None, new_name=None):
    from . import libvirt_driver as lv

    nets = {n.name: n for n in driver.list_networks()}
    if name == "default" or name not in nets:
        raise InvalidState("default or unknown network cannot be changed")
    old = nets[name]
    new_name = new_name or name
    vlan = old.vlan if vlan is None else vlan
    NetworkSpec(new_name, vlan).validate()
    if any(n.name != name and (n.name == new_name or n.vlan == vlan) for n in nets.values()):
        raise InvalidState("network name or VLAN is already in use")
    bridge = vlan_bridge(vlan)
    if new_name == name and old.vlan == vlan:
        return old
    net = driver._conn.networkLookupByName(name)
    original = net.XMLDesc(0)
    active = bool(net.isActive())
    autostart = net.autostart()
    root = ET.fromstring(original)
    forward = root.find("forward")
    if forward is None or forward.get("mode") != "bridge":
        raise InvalidState("only bridge-forward networks can be changed live")
    root.find("name").text = new_name
    root.find("bridge").set("name", bridge)
    if new_name != name:
        uuid = root.find("uuid")
        if uuid is not None:
            root.remove(uuid)
    replacement = ET.tostring(root, encoding="unicode")
    files, ct_ports = container_plan(driver.containers(), name, new_name, old.bridge, bridge)
    vm_ports, devices = [], []
    for dom in driver._conn.listAllDomains():
        configs = [
            (lv.libvirt.VIR_DOMAIN_AFFECT_CONFIG, dom.XMLDesc(lv.libvirt.VIR_DOMAIN_XML_INACTIVE))
        ]
        if dom.isActive():
            configs.append((lv.libvirt.VIR_DOMAIN_AFFECT_LIVE, dom.XMLDesc(0)))
        for flag, xml in configs:
            for iface in ET.fromstring(xml).findall("./devices/interface"):
                source = iface.find("source")
                if source is None or source.get("network") != name:
                    continue
                if new_name != name:
                    new = copy.deepcopy(iface)
                    new.find("source").set("network", new_name)
                    new.find("source").attrib.pop("bridge", None)
                    devices.append((dom, flag, iface, new))
                if flag == lv.libvirt.VIR_DOMAIN_AFFECT_LIVE and old.bridge != bridge:
                    target = iface.find("target")
                    port = target.get("dev") if target is not None else None
                    if not port or port_bridge(port) != old.bridge:
                        raise InvalidState(f"cannot verify VM port: {dom.name()}")
                    vm_ports.append(port)
    undo = []
    if bridge != old.bridge:
        # Rules refer to bridge names. Restore them last, after rollback has restored
        # the network definition, and re-apply before declaring the retag successful.
        undo.append(driver.refresh_network_firewall)

    def define(xml, start, auto):
        n = driver._conn.networkDefineXML(xml)
        n.setAutostart(auto)
        if start and not n.isActive():
            n.create()
        return n

    def remove(n):
        if n.isActive():
            n.destroy()
        n.undefine()

    def restore_original():
        try:
            current = driver._conn.networkLookupByName(new_name)
        except lv.libvirt.libvirtError:
            current = None
        if current is not None:
            remove(current)
        define(original, active, autostart)

    try:
        if bridge != old.bridge:
            path = Path(vlan_iface_file(vlan))
            previous = path.read_text() if path.exists() else None

            def restore_iface():
                # Only drop our newly-created bridge after its ports have been restored.
                if previous is None:
                    ports = Path("/sys/class/net") / bridge / "brif"
                    if ports.is_dir() and any(p.name != f"br0.{vlan}" for p in ports.iterdir()):
                        raise InvalidState(f"cannot remove {bridge}: ports remain after rollback")
                    driver._drop_vlan(vlan)
                else:
                    path.write_text(previous)

            undo.append(restore_iface)
            path.parent.mkdir(parents=True, exist_ok=True)
            if previous is None:
                path.write_text(render_vlan_iface(vlan))
            driver.run(["ifup", bridge])
        # Bridge-mode networks do not own tap devices; destroying the definition leaves
        # guests running and their taps attached until we move them explicitly.
        if new_name == name:
            undo.append(restore_original)
            remove(net)
            define(replacement, active, autostart)
        else:
            # Keep the old name available until all consumers refer to the new one.
            def remove_new():
                try:
                    current = driver._conn.networkLookupByName(new_name)
                except lv.libvirt.libvirtError:
                    return
                remove(current)

            undo.append(remove_new)
            define(replacement, active, autostart)
        for dom, flag, old_iface, new_iface in devices:

            def update(d, iface, f):
                if f == lv.libvirt.VIR_DOMAIN_AFFECT_LIVE:
                    lv._move_live_nic(d, iface, f)
                else:
                    d.updateDeviceFlags(ET.tostring(iface, encoding="unicode"), f)
                flag = (
                    lv.libvirt.VIR_DOMAIN_XML_INACTIVE
                    if f == lv.libvirt.VIR_DOMAIN_AFFECT_CONFIG
                    else 0
                )
                mac = iface.find("mac").get("address")
                expected = iface.find("source").get("network")
                actual = ET.fromstring(d.XMLDesc(flag)).findall("./devices/interface")
                if not any(
                    el.find("mac") is not None
                    and el.find("mac").get("address") == mac
                    and el.find("source") is not None
                    and el.find("source").get("network") == expected
                    for el in actual
                ):
                    raise InvalidState(f"VM NIC {mac} did not change to {expected}")

            undo.append(lambda d=dom, f=flag, el=old_iface: update(d, el, f))
            update(dom, new_iface, flag)
        for port in [*vm_ports, *ct_ports]:
            undo.append(lambda p=port: move_port(driver, p, old.bridge))
            move_port(driver, port, bridge)
        for path, before, after in files:
            undo.append(lambda p=path, text=before: p.write_text(text))
            path.write_text(after)
        if new_name != name:
            # Record restoration before destruction in case undefine fails halfway.
            undo.append(lambda: define(original, active, autostart))
            remove(net)
        if bridge != old.bridge:
            driver.refresh_network_firewall()
    except Exception as exc:
        errors = []
        for action in reversed(undo):
            try:
                action()
            except Exception as err:
                errors.append(str(err))
        if errors:
            raise InvalidState(f"{exc}; rollback incomplete: {'; '.join(errors)}") from exc
        raise
    # Cleanup is deliberately outside the rollback region: a failed cleanup must not
    # put a consumer back onto a bridge that ifdown has already removed.
    if bridge != old.bridge and old.vlan is not None:
        try:
            ports = Path("/sys/class/net") / old.bridge / "brif"
            if ports.is_dir() and all(p.name == f"br0.{old.vlan}" for p in ports.iterdir()):
                if not any(n.bridge == old.bridge for n in driver.list_networks()):
                    driver._drop_vlan(old.vlan)
        except Exception:
            logging.getLogger(__name__).exception("unused VLAN cleanup failed: %s", old.vlan)
    return NetworkInfo(new_name, bridge, vlan, active)
