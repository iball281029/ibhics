"""PCI discovery and fail-closed passthrough checks. Never unbind host drivers."""

from __future__ import annotations

import re
import threading
import uuid
from functools import wraps
from pathlib import Path

from .base import InvalidState
from .hardware import read

ADDRESS = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-1][0-9a-f]\.[0-7]$")
TYPE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
IOMMU_HELP = (
    "Enable VT-d/AMD-Vi in firmware. Add intel_iommu=on iommu=pt "
    "(AMD: amd_iommu=on iommu=pt) to GRUB_CMDLINE_LINUX_DEFAULT in /etc/default/grub, "
    "run update-grub and reboot during maintenance; verify IOMMU groups afterwards."
)
REASONS = {
    "ready": "พร้อมใช้งาน ตรวจอุปกรณ์ร่วมกลุ่มก่อนเลือก",
    "needs_iommu": "ยังยืนยัน IOMMU ไม่ได้ ต้องเปิดใน BIOS และตรวจ kernel หลัง reboot",
    "host_console": "เป็นจอ console ของ host ห้ามส่งให้ VM",
    "in_use_by_host": "host กำลังใช้อุปกรณ์นี้ หรือยังยืนยันว่าปลอดภัยไม่ได้",
    "shared_group": "กลุ่ม IOMMU มีอุปกรณ์อื่นที่ host ใช้อยู่",
    "attached": "มี VM จองอุปกรณ์นี้แล้ว",
}


def text(path: Path, default="") -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return default


def number(path: Path, default=0) -> int:
    try:
        return int(text(path), 0)
    except ValueError:
        return default


def validate_hostdevs(devices: list[dict], name="") -> None:
    if not isinstance(devices, list) or len(devices) > 64:
        raise ValueError("at most 64 hostdevs are supported")
    seen = set()
    for d in devices:
        if not isinstance(d, dict) or not ADDRESS.fullmatch(d.get("address", "")):
            raise ValueError("PCI address must be canonical domain:bus:slot.function")
        if set(d) - {"address", "kind", "mdev_type", "mdev_uuid", "multifunction", "rom_bar"}:
            raise ValueError("unsupported hostdev field")
        if d.get("kind") not in ("pci", "mdev"):
            raise ValueError("hostdev kind is pci or mdev")
        if not isinstance(d.get("multifunction", False), bool) or (
            d.get("rom_bar") is not None and not isinstance(d["rom_bar"], bool)
        ):
            raise ValueError("hostdev multifunction and rom_bar must be booleans")
        if d["kind"] == "mdev":
            if not TYPE.fullmatch(d.get("mdev_type") or "") or d.get("multifunction"):
                raise ValueError("mdev needs a valid profile and cannot use multifunction")
            if not d.get("mdev_uuid"):
                d["mdev_uuid"] = str(
                    uuid.uuid5(uuid.NAMESPACE_URL, f"ibhics:{name}:{d['address']}:{d['mdev_type']}")
                )
            if str(uuid.UUID(d["mdev_uuid"])) != d["mdev_uuid"]:
                raise ValueError("mdev UUID must be canonical")
        key = (d["kind"], d.get("mdev_uuid") if d["kind"] == "mdev" else d["address"])
        if key in seen:
            raise ValueError("the same host device is listed twice")
        seen.add(key)
    parents = {d["address"] for d in devices if d["kind"] == "pci"}
    if any(d["address"] in parents for d in devices if d["kind"] == "mdev"):
        raise ValueError("a PCI device and its vGPU cannot be attached together")


def inventory(root=Path("/"), run=read, vms=()) -> dict:
    base = root / "sys/bus/pci/devices"
    paths = sorted(p for p in base.glob("*") if ADDRESS.fullmatch(p.name))
    groups = root / "sys/kernel/iommu_groups"
    cmdline = text(root / "proc/cmdline")
    _, logs = run(["dmesg"])
    enabled = bool(re.search(r"(?:intel_iommu|amd_iommu)=on\b", cmdline)) or bool(
        re.search(r"IOMMU enabled|DMAR:.*enabled|AMD-Vi:.*(?:enabled|initialized)", logs, re.I)
    )
    iommu = groups.is_dir() and any(groups.iterdir()) and enabled
    _, names = run(["lspci", "-D", "-nn"])
    labels = {
        line.split(" ", 1)[0]: line.split(" ", 1)[1] for line in names.splitlines() if " " in line
    }
    # Failure to inspect IP state blocks bound NICs; a bridge/bond slave also stays on host.
    code, ip_output = run(["ip", "-o", "addr", "show"])
    vga = [p.name for p in paths if text(p / "class").lower().startswith("0x0300")]
    devices = []
    for path in paths:
        cls = text(path / "class").removeprefix("0x").zfill(6)
        kind = (
            "gpu"
            if cls[:4] in ("0300", "0302", "0380")
            else "audio"
            if cls[:4] == "0403"
            else "nic"
            if cls[:2] == "02"
            else "nvme"
            if cls[:4] == "0108"
            else "hba"
            if cls[:2] == "01"
            else "other"
        )
        driver = (path / "driver").resolve().name if (path / "driver").is_symlink() else ""
        net = list((path / "net").glob("*"))
        host_net = any(
            (n / "master").exists()
            or re.search(rf"^\d+:\s+{re.escape(n.name)}(?:@[^ :]+)?\s+inet6?\b", ip_output, re.M)
            for n in net
        )
        # Storage drivers may own root, mounted pools, swap, MD or dm descendants.
        # Conservatively refuse a bound controller, including unused LUNs.
        host_used = driver not in ("", "vfio-pci") and (
            kind in ("hba", "nvme", "other")
            or (kind == "nic" and (code != 0 or not net or host_net))
        )
        console = (
            number(path / "boot_vga") == 1
            or (path.name in vga and len(vga) == 1)
            or (text(path / "vendor") == "0x1a03" and kind == "gpu")
        )
        group = (
            (path / "iommu_group").resolve().name if (path / "iommu_group").is_symlink() else None
        )
        members = sorted(p.name for p in (groups / str(group) / "devices").glob("*"))
        profiles = {}
        for location in (path, root / "sys/class/mdev_bus" / path.name):
            for t in (location / "mdev_supported_types").glob("*"):
                if TYPE.fullmatch(t.name):
                    profiles[t.name] = dict(
                        id=t.name,
                        name=text(t / "name", t.name),
                        available_instances=number(t / "available_instances"),
                        description=text(t / "description"),
                    )
        status = (
            "host_console"
            if console
            else "in_use_by_host"
            if host_used
            else "needs_iommu"
            if not iommu or not group
            else "ready"
        )
        devices.append(
            dict(
                address=path.name,
                vendor=text(path / "vendor").removeprefix("0x"),
                device=text(path / "device").removeprefix("0x"),
                name=labels.get(path.name, path.name),
                class_code=cls,
                kind=kind,
                driver=driver,
                numa_node=number(path / "numa_node", -1),
                iommu_group=group,
                group_members=members,
                sriov_totalvfs=number(path / "sriov_totalvfs"),
                sriov_numvfs=number(path / "sriov_numvfs"),
                mdev_types=list(profiles.values()),
                eligibility=status,
                attached=[],
            )
        )
    by_address = {d["address"]: d for d in devices}
    for d in devices:
        if d["eligibility"] == "ready" and any(
            by_address.get(a, {}).get("eligibility") in ("host_console", "in_use_by_host")
            for a in d["group_members"]
        ):
            d["eligibility"] = "shared_group"
        for vm in vms:
            for h in vm.spec.hostdevs:
                if h["address"] == d["address"]:
                    d["attached"].append(
                        dict(
                            uuid=vm.uuid,
                            name=vm.spec.name,
                            state=str(vm.state),
                            kind=h["kind"],
                            mdev_uuid=h.get("mdev_uuid"),
                            mdev_type=h.get("mdev_type"),
                            exists=bool(
                                h.get("mdev_uuid")
                                and (root / "sys/bus/mdev/devices" / h["mdev_uuid"]).exists()
                            ),
                        )
                    )
        if d["attached"] and d["eligibility"] == "ready":
            d["eligibility"] = "attached"
        d["reason"] = REASONS[d["eligibility"]]
    return dict(devices=devices, iommu=bool(iommu), guidance=IOMMU_HELP)


def expanded(devices: list[dict], catalog: dict) -> list[dict]:
    result = {d["address"]: dict(d) for d in devices if d["kind"] == "pci"}
    for d in devices:
        if d["kind"] == "pci" and d.get("multifunction"):
            for row in catalog["devices"]:
                if row["address"].rsplit(".", 1)[0] == d["address"].rsplit(".", 1)[0]:
                    result.setdefault(row["address"], {**d, "address": row["address"]})
    return list(result.values()) + [dict(d) for d in devices if d["kind"] == "mdev"]


def check(devices: list[dict], catalog: dict, own_uuid="") -> None:
    validate_hostdevs(devices)
    rows = {d["address"]: d for d in catalog["devices"]}
    selected = {d["address"] for d in devices if d["kind"] == "pci"}
    profiles = {}
    for d in devices:
        row = rows.get(d["address"])
        if not row or row["eligibility"] not in ("ready", "attached"):
            reason = row["eligibility"] if row else "missing"
            help_text = (
                IOMMU_HELP
                if reason == "needs_iommu"
                else (
                    "Remove the device or select a safe ready device; "
                    "never detach the host console or host storage/network."
                )
            )
            raise InvalidState(f"PCI passthrough {d['address']}: {reason}. {help_text}")
        conflicts = [
            a
            for a in row.get("attached", [])
            if a["uuid"] != own_uuid
            and (
                d["kind"] == "pci" or a["kind"] == "pci" or a.get("mdev_uuid") == d.get("mdev_uuid")
            )
        ]
        if conflicts:
            raise InvalidState(
                f"PCI passthrough {d['address']}: attached to {conflicts[0]['name']}; "
                "remove it there first"
            )
        if d["kind"] == "pci":
            missing = {
                a
                for a in row["group_members"]
                if rows.get(a, {}).get("driver") not in ("", "vfio-pci")
            } - selected
            if missing:
                raise InvalidState(
                    f"PCI passthrough {d['address']}: shared_group; "
                    f"attach all safe functions together: {', '.join(sorted(missing))}"
                )
            for a in row["group_members"]:
                if any(x["uuid"] != own_uuid for x in rows.get(a, {}).get("attached", [])):
                    raise InvalidState(
                        f"PCI passthrough {d['address']}: shared_group attached to another VM"
                    )
        else:
            if any(
                a["uuid"] != own_uuid and a.get("mdev_uuid") == d["mdev_uuid"]
                for r in rows.values()
                for a in r.get("attached", [])
            ):
                raise InvalidState("PCI passthrough mdev UUID is attached to another VM")
            profile = next((p for p in row["mdev_types"] if p["id"] == d.get("mdev_type")), None)
            key = (d["address"], d.get("mdev_type"))
            existing = any(
                a.get("exists", False)
                and a["uuid"] == own_uuid
                and a.get("mdev_uuid") == d.get("mdev_uuid")
                for a in row.get("attached", [])
            )
            profiles[key] = profiles.get(key, 0) + (0 if existing else 1)
            reserved = sum(
                1
                for a in row.get("attached", [])
                if a["uuid"] != own_uuid
                and a.get("mdev_type") == d.get("mdev_type")
                and not a.get("exists", False)
            )
            if not profile or profile["available_instances"] - reserved < profiles[key]:
                raise InvalidState(
                    f"PCI passthrough {d['address']}: vGPU profile unavailable; "
                    "free an instance or choose another profile"
                )


def create_mdevs(devices: list[dict], root=Path("/"), owned=()) -> list[Path]:
    validate_hostdevs(devices)
    created = []
    try:
        for d in devices:
            if d["kind"] != "mdev":
                continue
            instance = root / "sys/bus/mdev/devices" / d["mdev_uuid"]
            if instance.exists():
                if d["mdev_uuid"] not in owned:
                    raise InvalidState("PCI passthrough mdev UUID is not owned by this VM")
                actual = (instance / "mdev_type").resolve()
                if actual.name != d["mdev_type"] or actual.parent.parent.name != d["address"]:
                    raise InvalidState(
                        "PCI passthrough mdev UUID belongs to another parent or profile"
                    )
                continue
            parent = (
                root
                / "sys/bus/pci/devices"
                / d["address"]
                / "mdev_supported_types"
                / d["mdev_type"]
            )
            if not parent.exists():
                parent = (
                    root
                    / "sys/class/mdev_bus"
                    / d["address"]
                    / "mdev_supported_types"
                    / d["mdev_type"]
                )
            (parent / "create").write_text(d["mdev_uuid"])
            created.append(instance)
        return created
    except Exception:
        remove_mdevs(created)
        raise


def remove_mdevs(instances: list[Path]) -> None:
    for path in instances:
        if path.exists():
            (path / "remove").write_text("1")


_DEVICE_LOCK = threading.RLock()


def serialized(operation):
    """Serialize local claims and start checks; libvirt owns binding, never this module."""

    @wraps(operation)
    def locked(*args, **kwargs):
        with _DEVICE_LOCK:
            return operation(*args, **kwargs)

    return locked
