"""JSON form of VM specs, shared by the agent API and backup manifests."""

from __future__ import annotations

from dataclasses import asdict

from .base import (
    ADVANCED_FIELDS,
    CloneSpec,
    Customization,
    DiskEdit,
    DiskSpec,
    Firmware,
    GuestInfo,
    GuestInterface,
    NicEdit,
    NicSpec,
    VMEdit,
    VMInfo,
    VMSpec,
    VMState,
)


def spec_from_json(data: dict) -> VMSpec:
    return VMSpec(
        **{
            k: data[k]
            for k in (
                *ADVANCED_FIELDS,
                "machine_type",
                "secure_boot",
                "video",
                "distributed_disks",
                "distributed_rf",
            )
            if k in data
        },
        name=data["name"],
        vcpus=data["vcpus"],
        memory_mb=data["memory_mb"],
        firmware=Firmware(data["firmware"]),
        disks=[DiskSpec(**d) for d in data["disks"]],
        nics=[NicSpec(**n) for n in data["nics"]],
        iso=data.get("iso"),
        driver_iso=data.get("driver_iso"),
        description=data.get("description", ""),
        os_type=data.get("os_type", ""),
        boot=data.get("boot"),
        autostart=data.get("autostart", False),
        template=data.get("template", False),
        linked_to=data.get("linked_to", ""),
        recycled=data.get("recycled", ""),
    )


def info_from_json(data: dict) -> VMInfo:
    return VMInfo(
        uuid=data["uuid"],
        spec=spec_from_json(data),
        state=VMState(data["state"]),
        restart_needed=data.get("restart_needed", False),
        pause_reason=data.get("pause_reason", ""),
        storage_error_protection=data.get("storage_error_protection", "unknown"),
    )


def edit_to_json(edit: VMEdit) -> dict:
    return asdict(edit)


def edit_from_json(data: dict) -> VMEdit:
    data = dict(data)
    if data.get("disks") is not None:
        data["disks"] = [DiskEdit(**d) for d in data["disks"]]
    if data.get("nics") is not None:
        data["nics"] = [NicEdit(**n) for n in data["nics"]]
    return VMEdit(**data)


def spec_to_json(spec: VMSpec) -> dict:
    return {
        **{
            k: getattr(spec, k)
            for k in (
                *ADVANCED_FIELDS,
                "machine_type",
                "secure_boot",
                "video",
                "distributed_disks",
                "distributed_rf",
            )
        },
        "name": spec.name,
        "vcpus": spec.vcpus,
        "memory_mb": spec.memory_mb,
        "firmware": str(spec.firmware),
        "disks": [asdict(d) for d in spec.disks],
        "nics": [{"network": n.network, "model": n.model, "mac": n.mac} for n in spec.nics],
        "iso": spec.iso,
        "driver_iso": spec.driver_iso,
        "description": spec.description,
        "os_type": spec.os_type,
        "boot": spec.boot,
        "autostart": spec.autostart,
        "template": spec.template,
        "linked_to": spec.linked_to,
        "recycled": spec.recycled,
    }


def guest_to_json(guest: GuestInfo) -> dict:
    return {
        "agent": guest.agent,
        "os_name": guest.os_name,
        "os_version": guest.os_version,
        "kernel": guest.kernel,
        "hostname": guest.hostname,
        "interfaces": [{"name": i.name, "mac": i.mac, "ips": i.ips} for i in guest.interfaces],
        "ips": guest.ips,
        "fs_used_gb": guest.fs_used_gb,
        "fs_total_gb": guest.fs_total_gb,
    }


def guest_from_json(data: dict) -> GuestInfo:
    return GuestInfo(
        agent=data["agent"],
        os_name=data.get("os_name", ""),
        os_version=data.get("os_version", ""),
        kernel=data.get("kernel", ""),
        hostname=data.get("hostname", ""),
        interfaces=[GuestInterface(**i) for i in data.get("interfaces", [])],
        fs_used_gb=data.get("fs_used_gb"),
        fs_total_gb=data.get("fs_total_gb"),
    )


def clone_to_json(clone: CloneSpec) -> dict:
    return asdict(clone)


def clone_from_json(data: dict) -> CloneSpec:
    data = dict(data)
    if data.get("customization") is not None:
        data["customization"] = Customization(**data["customization"])
    return CloneSpec(**data)
