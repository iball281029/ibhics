"""Scale-out capacity and isolated, owned satellite disk transactions.

This module never creates resources, exports, promoters or changes legacy replicas.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import subprocess
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .hypervisor.storage_inventory import inventory
from .storage_create import NAME, NodeDisks, review_node
from .storage_node import create_thin

POOL = "ibhv-virtualstorage"


def capacity(sizes: list[float], rf: int = 2) -> float:
    """Maximum divisible logical GiB with k copies on distinct nodes.

    After excluding the j largest nodes, every byte still needs k-j copies.
    Taking all these bounds is the fractional greedy placement optimum. It also
    handles RF>2 skew (sum/k alone and removing just one largest are insufficient).
    Individual volume placement and already allocated bytes remain separate.
    """
    if isinstance(rf, bool) or not isinstance(rf, int) or rf < 1:
        raise ValueError("RF must be a positive integer")
    if any(not math.isfinite(s) or s < 0 for s in sizes):
        raise ValueError("Capacities must be finite and nonnegative")
    if len(sizes) < rf:
        return 0.0
    ordered = sorted(sizes, reverse=True)
    return min(sum(ordered[j:]) / (rf - j) for j in range(rf))


def save(path: Path, value: dict):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w") as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(value, stream)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def review_empty(selection: NodeDisks, current: dict, wipe_confirm_text: str = "") -> dict:
    reviewed = review_node(selection, current, 1)
    for disk in reviewed["data"] + reviewed["cache"]:
        if disk.get("mounts") or disk.get("reclaim_pools") or disk.get("referenced_pools"):
            raise ValueError(
                f"{selection.node} {disk['path']}: mounted or pool disks are protected"
            )
        if disk.get("contents") and wipe_confirm_text != selection.node:
            raise ValueError(
                "Existing data: type the exact node name to confirm irreversible erasure"
            )
    return reviewed


class AddNodeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    selection: NodeDisks
    confirm_wipe: bool = False
    wipe_confirm_text: str = ""


class RFIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    replicas: Literal[2, 3] = 2


class SatelliteIn(AddNodeIn):
    operation: str = Field(pattern=r"^[0-9a-f]{32}$")
    action: Literal["software", "provision", "rollback"] = "provision"
    name: str = Field(default="virtualstorage", pattern=NAME)


def satellite_disks(driver, body: SatelliteIn, *, node: str, root: Path, report, run=None):
    """Retry completed work, or clean only PV/VG objects carrying this operation's tag.

    A crash midway through an LVM command is recoverable by its on-disk tags.
    We never adopt an existing untagged provider or replay a partially built pool.
    """
    if not body.confirm_wipe or body.selection.node != node:
        raise ValueError("Explicit confirmation and matching compute node required")
    run = subprocess.run if run is None else run
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / "provision.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _satellite_disks(driver, body, root, report, run)


def _satellite_disks(driver, body, root, report, run):
    path = root / ("satellite-" + body.operation + ".json")
    identity = body.model_dump(exclude={"action"})
    state = json.loads(path.read_text()) if path.exists() else None
    if state and state["identity"] != identity:
        raise ValueError("Operation identity changed; inspect the saved selection")
    pool = "ibhv-" + body.name
    tag = "ibhics_" + body.operation
    paths = body.selection.data + body.selection.cache

    def command(args, timeout=180):
        done = run(args, capture_output=True, text=True, check=False, timeout=timeout)
        if done.returncode:
            raise RuntimeError(f"{args[0]} failed: {(done.stderr or done.stdout)[-2000:]}")
        return done.stdout

    def objects():
        vgs = json.loads(command(["vgs", "--reportformat", "json", "-o", "vg_name,vg_tags"]))
        pvs = json.loads(
            command(["pvs", "--reportformat", "json", "-o", "pv_name,vg_name,pv_tags"])
        )
        return (
            [v for r in vgs["report"] for v in r.get("vg", [])],
            [p for r in pvs["report"] for p in r.get("pv", [])],
        )

    def tagged(row, key):
        return tag in row.get(key, "").strip().split(",")

    def rollback():
        vgs, pvs = objects()
        vg = next((v for v in vgs if v["vg_name"].strip() == pool), None)
        if vg:
            if not tagged(vg, "vg_tags"):
                raise ValueError("Refusing to remove an unowned volume group")
            # A crash between vgcreate and pvchange leaves untagged PVs inside the
            # owned VG; those selected disks are still this operation's PVs.
            if any(p["vg_name"].strip() == pool and p["pv_name"].strip() not in paths for p in pvs):
                raise ValueError("Volume group includes unowned PVs; inspect before rollback")
            # Never remove a provider which has acquired any DRBD/VM volumes.
            lvs = json.loads(command(["lvs", "--reportformat", "json", "-o", "lv_name", pool]))
            allowed = {"thin", "thin_meta", "cache"}
            if any(
                v["lv_name"].strip() not in allowed for r in lvs["report"] for v in r.get("lv", [])
            ):
                raise ValueError("Provider contains volumes; rollback requires inspection")
            report("Rolling back the new thin provider")
            command(["vgremove", "-y", pool])
        for pv in pvs:
            if tagged(pv, "pv_tags") or (vg and pv["vg_name"].strip() == pool):
                name = pv["pv_name"].strip()
                if name not in paths or pv["vg_name"].strip() not in ("", pool):
                    raise ValueError("Owned PV moved; inspect before rollback")
                command(["pvremove", "-y", name])
        state["phase"] = "rolled-back"
        save(path, state)

    if body.action == "rollback":
        if state:
            rollback()
        return {"rolled_back": True}
    if state and state["phase"] == "done":
        vgs, _ = objects()
        if not any(v["vg_name"].strip() == pool and tagged(v, "vg_tags") for v in vgs):
            raise ValueError("Completed provider is missing or ownership changed")
        lvs = json.loads(command(["lvs", "--reportformat", "json", "-o", "lv_name", pool]))
        if not any(v["lv_name"].strip() == "thin" for r in lvs["report"] for v in r.get("lv", [])):
            raise ValueError("Completed thin pool is missing; inspect before retrying")
        return state["result"]
    if state and state["phase"] != "rolled-back":
        rollback()
    current = inventory(driver, run=run)
    reviewed = review_empty(body.selection, current, body.wipe_confirm_text)
    vgs, pvs = objects()
    if any(v["vg_name"].strip() == pool for v in vgs):
        raise ValueError("A provider already exists; refusing to adopt it")
    # Probe every selected disk before *any* destructive command. Do not
    # deactivate VGs or remove holders to make an unsafe disk appear available.
    active = json.loads(command(["lvs", "-a", "--reportformat", "json", "-o", "vg_name,lv_active"]))
    active_vgs = {
        lv["vg_name"].strip()
        for group in active["report"]
        for lv in group.get("lv", [])
        if lv.get("lv_active", "").strip() == "active"
    }
    probes = []
    boot_types = {
        "c12a7328-f81f-11d2-ba4b-00a0c93ec93b",  # EFI
        "21686148-6449-6e6f-744e-656564454649",
        "0xef",
    }  # BIOS / MBR EFI

    def probe(disk):
        block = json.loads(
            command(
                ["lsblk", "-J", "-p", "-o", "NAME,TYPE,FSTYPE,LABEL,PARTTYPE,MOUNTPOINTS,RO", disk]
            )
        )
        rows = block.get("blockdevices", [])
        if len(rows) != 1 or rows[0].get("name") != disk or rows[0].get("type") != "disk":
            raise ValueError(f"{disk}: cannot verify whole disk identity")
        devices = [rows[0], *(rows[0].get("children") or [])]
        for dev in devices:
            name = dev["name"]
            if (
                dev.get("type") not in ("disk", "part")
                or (dev is not rows[0] and dev.get("children"))
                or dev.get("ro")
                or any(dev.get("mountpoints") or [])
                or str(dev.get("parttype", "")).lower() in boot_types
            ):
                raise ValueError(f"{disk}: OS, mounted or active devices are protected")
            if command(["ls", "-A", "/sys/class/block/" + Path(name).name + "/holders"]).strip():
                raise ValueError(f"{disk}: active holders are protected")
            if any(
                p["pv_name"].strip() == name and p["vg_name"].strip() in active_vgs for p in pvs
            ):
                raise ValueError(f"{disk}: PV belongs to an active volume group")
        signatures = [
            json.loads(command(["wipefs", "--json", d["name"]])).get("signatures", [])
            for d in devices
        ]
        return devices, bool(any(signatures) or len(devices) > 1)

    for disk in paths:
        devices, dirty = probe(disk)
        if dirty and body.wipe_confirm_text != body.selection.node:
            raise ValueError(
                "Existing data: type the exact node name to confirm irreversible erasure"
            )
        probes.append((disk, devices, dirty))
    state = {
        "identity": identity,
        "phase": "building",
        "erased_disks": list(state.get("erased_disks", [])) if state else [],
    }
    save(path, state)
    try:
        for disk, devices, dirty in probes:
            if not dirty:
                continue
            # Record intent before erasure: rollback removes owned LVM objects,
            # but can never restore the old signatures or data.
            if disk not in state["erased_disks"]:
                state["erased_disks"].append(disk)
            save(path, state)
            report(f"Irreversibly erasing old data on {disk}; rollback cannot restore it")
            for dev in devices[1:]:
                command(["wipefs", "-a", dev["name"]])
            command(["wipefs", "-a", disk])
            sectors = int(command(["blockdev", "--getsz", disk]).strip())
            if sectors < 4096:
                raise ValueError("Disk too small for safe metadata erasure")
            command(
                ["dd", "if=/dev/zero", "of=" + disk, "bs=512", "count=2048", "conv=notrunc,fsync"]
            )
            command(
                [
                    "dd",
                    "if=/dev/zero",
                    "of=" + disk,
                    "bs=512",
                    "count=2048",
                    "seek=" + str(sectors - 2048),
                    "conv=notrunc,fsync",
                ]
            )
            command(["blockdev", "--rereadpt", disk])
            command(["udevadm", "settle"])
        for disk in paths:
            if probe(disk)[1]:
                raise ValueError(f"{disk}: disk is not empty after erasure")
        report("Creating owned PVs and thin pool; SSD cache defaults to writethrough")
        # pvcreate has no --addtag and LVM cannot tag orphan PVs: vgcreate
        # initializes the PVs, then they are tagged inside the owned VG.
        command(["vgcreate", "-y", "--addtag", tag, pool, *paths])
        command(["pvchange", "--addtag", tag, *paths])
        create_thin(body, reviewed, command, report)
        result = {
            "node": body.selection.node,
            "provider": pool + "/thin",
            "raw_data_gib": reviewed["raw_data_gib"],
            "usable_gib": reviewed["usable_gib"],
            "cache_mode": "writethrough" if body.selection.cache else None,
        }
        state.update(phase="done", result=result)
        save(path, state)
        return result
    except Exception as exc:
        try:
            rollback()
        except Exception as cleanup:
            raise RuntimeError(f"{exc}; rollback pending: {cleanup}") from exc
        raise
