"""Read-only physical disk inventory for the Virtual Storage creation review.

Unlike the ordinary pool picker, this also describes mounted, reclaimable pools.
Nothing in this module releases a mount or changes a block device.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

from .disks import GIB, LSBLK, OWN_VG, _describe, _rotational, _walk, lv_vg


def _under(path: str, directory: str) -> bool:
    directory = posixpath.normpath(directory)
    path = posixpath.normpath(path)
    return path == directory or path.startswith(directory.rstrip("/") + "/")


def parse_inventory(
    lsblk: dict, pools: list[dict], references: list[dict], pvs: dict | None = None
) -> dict:
    """Classify whole disks and record all disks sharing a RAID or LVM device.

    Pools contain name/target; references contain owner/path. Both active and
    persistent VM definitions, snapshots and backing stores must be supplied.
    An unreadable definition must fail the caller, never become an empty list.
    """
    tops = [
        d
        for d in lsblk.get("blockdevices", [])
        if d.get("type") == "disk" and int(d.get("size") or 0) >= GIB
    ]
    descendants = {d["path"]: list(_walk(d)) for d in tops}
    vg_pvs: dict[str, set[str]] = {}
    for report in (pvs or {}).get("report", []):
        for pv in report.get("pv", []):
            vg = pv.get("vg_name", "").strip()
            if vg:
                vg_pvs.setdefault(vg, set()).add(pv["pv_name"].strip())
    rows = []
    for disk in tops:
        path = disk["path"]
        children = descendants[path]
        paths = {d["path"] for d in children}
        mounts = sorted({m for d in children for m in d.get("mountpoints") or [] if m})
        pool_names = set()
        reasons = set()
        affected = set()
        if disk.get("ro"):
            reasons.add("Read-only disk")
        if disk.get("tran") in ("usb", "iscsi", "fc"):
            reasons.add("Virtual Storage requires local SATA, SAS or NVMe disks")
        if any(d.get("type") == "mpath" for d in children):
            reasons.add("Multipath storage is not a local data disk")
        for d in children:
            if str(d.get("parttype", "")).lower() in {
                "c12a7328-f81f-11d2-ba4b-00a0c93ec93b",
                "21686148-6449-6e6f-744e-656564454649",
                "0xef",
            }:
                reasons.add("OS boot partition")
            vg = lv_vg(d.get("name", ""))
            if d.get("type") == "lvm" and (OWN_VG.match(vg) or vg.startswith("ibhv-")):
                reasons.add("System or existing ibHiCS LVM volume")
        for mount in mounts:
            candidates = [p for p in pools if p.get("target") == mount]
            if (
                mount
                in ("/", "/boot", "/boot/efi", "/var", "/var/lib", "/var/lib/ibhics", "[SWAP]")
                or not candidates
            ):
                reasons.add(f"Protected mount: {mount}")
            else:
                pool_names.update(p["name"] for p in candidates)
        for ref in references:
            source = ref["path"]
            if source in paths or any(_under(source, m) for m in mounts if m != "[SWAP]"):
                affected.add(ref["owner"])
        if affected:
            reasons.add("In use by " + ", ".join(sorted(affected)))
        # Shared device-mapper descendants also catch VGs spanning several disks,
        # md RAID members and an SSD cache attached to a data LV.
        shared = {d["path"] for d in children if d.get("type") not in ("part", "disk")}
        required = {path}
        for other, subtree in descendants.items():
            if shared & {d["path"] for d in subtree}:
                required.add(other)
        for vg, physical in vg_pvs.items():
            if not paths & physical:
                continue
            represented = set()
            for other, subtree in descendants.items():
                found = physical & {d["path"] for d in subtree}
                if found:
                    required.add(other)
                    represented.update(found)
            if physical - represented:
                reasons.add(f"Volume group {vg} also uses undiscovered physical volumes")
        rows.append(
            {
                "path": path,
                "size_gib": round(int(disk["size"]) / GIB, 1),
                "model": (disk.get("model") or "").strip(),
                "serial": (disk.get("serial") or "").strip(),
                "media": "hdd" if _rotational(disk) else "ssd",
                "contents": _describe(disk)
                + (
                    "; labels: "
                    + ", ".join(sorted({d["label"] for d in children if d.get("label")}))
                    if any(d.get("label") for d in children)
                    else ""
                ),
                "mounts": mounts,
                "reclaim_pools": sorted(pool_names),
                "required_disks": sorted(required),
                "selectable": not reasons,
                "reasons": sorted(reasons),
            }
        )
    # A shared group is an indivisible selection. A protected member protects all.
    by_path = {d["path"]: d for d in rows}
    changed = True
    while changed:
        changed = False
        for row in rows:
            group = set(row["required_disks"])
            for path in list(group):
                group.update(by_path[path]["required_disks"])
            blocked = sorted(p for p in group if not by_path[p]["selectable"])
            if blocked and row["selectable"]:
                row["selectable"] = False
                row["reasons"].append("Shares storage with protected disk: " + ", ".join(blocked))
                changed = True
            row["required_disks"] = sorted(group)
    snapshot = json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
    return {"disks": rows, "fingerprint": hashlib.sha256(snapshot).hexdigest()}


def inventory(driver, run=subprocess.run) -> dict:
    """Read the live node; failures propagate so a broken probe cannot permit a wipe."""
    conn = getattr(driver, "_conn", None)
    if conn is None:
        raise ValueError("Physical disk inventory requires the libvirt driver")
    result = run(
        [*LSBLK[:-1], LSBLK[-1] + ",LABEL,PARTTYPE"],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    pools = []
    for pool in conn.listAllStoragePools():
        root = ET.fromstring(pool.XMLDesc(0))
        target = root.findtext("target/path")
        if target:
            pools.append({"name": pool.name(), "target": target, "type": root.get("type")})
    references = []
    pool_devices = []
    pool_vgs = {}
    for pool in conn.listAllStoragePools():
        root = ET.fromstring(pool.XMLDesc(0))
        if root.get("type") == "logical" and root.findtext("source/name"):
            pool_vgs[root.findtext("source/name")] = pool.name()
        for device in root.findall("source/device"):
            if device.get("path"):
                pool_devices.append((os.path.realpath(device.get("path")), pool.name()))
    images: set[tuple[str, str]] = set()
    for dom in conn.listAllDomains():
        xmls = [dom.XMLDesc(2)]  # VIR_DOMAIN_XML_INACTIVE: configured disks too
        if dom.isActive():
            xmls.append(dom.XMLDesc(0))
        xmls.extend(s.XMLDesc(0) for s in dom.listAllSnapshots(0))
        for text in xmls:
            root = ET.fromstring(text)
            for source in root.findall(".//source"):
                for attr in ("file", "dev"):
                    if source.get(attr):
                        references.append({"owner": dom.name(), "path": source.get(attr)})
                        references.append(
                            {"owner": dom.name(), "path": os.path.realpath(source.get(attr))}
                        )
                        if attr == "file":
                            images.add((dom.name(), source.get(attr)))
                if source.get("pool"):
                    matches = [p for p in pools if p["name"] == source.get("pool")]
                    if not matches:
                        raise ValueError(f"Cannot resolve storage pool for {dom.name()}")
                    references.extend({"owner": dom.name(), "path": p["target"]} for p in matches)
                    if source.get("volume"):
                        pool = conn.storagePoolLookupByName(source.get("pool"))
                        volume = pool.storageVolLookupByName(source.get("volume"))
                        filename = volume.path()
                        references.append({"owner": dom.name(), "path": os.path.realpath(filename)})
                        if Path(filename).is_file():
                            images.add((dom.name(), filename))
    # Container images and snapshots are data too, even while the container is stopped.
    # Read metadata rather than invoking lxc-info, which can wait on a frozen container.
    for pool in pools:
        if pool["type"] not in ("dir", "fs"):
            continue
        for home in (Path(pool["target"]) / "containers").glob("*"):
            if any((home / marker).exists() for marker in ("config", "ibhics.json", "rootfs.img")):
                references.append(
                    {"owner": "Container " + home.name, "path": os.path.realpath(home)}
                )
    # Inactive XML can omit the qcow2 backing chain; inspect image metadata too.
    for owner, image in sorted(images):
        info = run(
            ["qemu-img", "info", "--output=json", "--backing-chain", "-U", image],
            capture_output=True,
            text=True,
            check=True,
            timeout=20,
        )
        for layer in json.loads(info.stdout):
            filename = layer.get("full-backing-filename") or layer.get("filename")
            if filename:
                references.append({"owner": owner, "path": os.path.realpath(filename)})
    physical = run(
        ["pvs", "--reportformat", "json", "-o", "pv_name,vg_name"],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    block = json.loads(result.stdout)
    result = parse_inventory(block, pools, references, json.loads(physical.stdout))
    for group in json.loads(physical.stdout).get("report", []):
        for pv in group.get("pv", []):
            vg = pv.get("vg_name", "").strip()
            if vg in pool_vgs:
                pool_devices.append((os.path.realpath(pv["pv_name"].strip()), pool_vgs[vg]))
    by_path = {d["path"]: d for d in result["disks"]}
    for top in block.get("blockdevices", []):
        if top.get("path") not in by_path:
            continue
        paths = {os.path.realpath(d["path"]) for d in _walk(top)}
        owners = sorted({owner for source, owner in pool_devices if source in paths})
        if owners:
            # Scale-out never reclaims libvirt pools. Legacy creation retains its
            # existing explicit reclaim flow and does not use this extra field.
            by_path[top["path"]]["referenced_pools"] = owners
        found = []
        for dev in _walk(top):
            if dev.get("type") not in ("disk", "part"):
                continue
            probe = run(
                ["wipefs", "--json", dev["path"]],
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            )
            for signature in json.loads(probe.stdout).get("signatures", []):
                found.append(
                    dev["path"]
                    + ": "
                    + str(signature.get("type", "unknown"))
                    + (" label=" + str(signature["label"]) if signature.get("label") else "")
                )
        if found:
            row = by_path[top["path"]]
            row["contents"] = "; ".join(filter(None, [row["contents"], *found]))
    snapshot = json.dumps(result["disks"], sort_keys=True, separators=(",", ":")).encode()
    result["fingerprint"] = hashlib.sha256(snapshot).hexdigest()
    interfaces = run(
        ["ip", "-j", "-4", "address", "show"],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    result["addresses"] = [
        {
            "interface": interface["ifname"],
            "address": address["local"],
            "prefix": address["prefixlen"],
        }
        for interface in json.loads(interfaces.stdout)
        for address in interface.get("addr_info", [])
        if address.get("scope") == "global"
    ]
    result["previous_operations"] = sorted(
        {
            p.name.removesuffix("-disks.json")
            for p in Path("/var/lib/ibhics").glob("virtual-storage*/*-disks.json")
        }
    )
    return result
