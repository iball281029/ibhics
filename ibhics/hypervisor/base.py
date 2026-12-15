"""Hypervisor driver interface shared by the manager and node agents."""

from __future__ import annotations

import abc
import re
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$")
# VM names may also be Thai; disk files still get an ASCII name (see domain_xml.volume_name).
VM_NAME_RE = re.compile(r"^[a-zA-Z0-9\u0E00-\u0E7F][a-zA-Z0-9\u0E00-\u0E7F_.-]{0,62}$")
VM_NAME_RULE = (
    "name must start with a letter or digit and use only letters (English or Thai), "
    "digits, '_', '.', '-'"
)


BOOT_DEVICES = ("hd", "cdrom", "network")


class VMState(StrEnum):
    RUNNING = "running"
    STOPPED = "stopped"
    PAUSED = "paused"
    UNKNOWN = "unknown"


class Firmware(StrEnum):
    BIOS = "bios"
    UEFI = "uefi"


@dataclass
class DiskSpec:
    size_gb: int
    # "file": a qcow2 image in a directory pool (local dir, NFS).
    # "block": a raw volume in a block pool (LVM on a local disk, FC or iSCSI LUN; Ceph RBD).
    # Drivers set this from the pool's type when the VM is created.
    backend: str = "file"
    pool: str = "default"
    bus: str = "virtio"
    # Reported, not requested: space the disk takes in its pool. Below size_gb for thin
    # disks (qcow2); on thick LVM it equals the size.
    used_gb: float | None = None
    resource: str = ""
    cluster_id: str = ""
    virtual_size: int | None = None


@dataclass
class NicSpec:
    network: str = "default"
    model: str = "virtio"
    mac: str | None = None


VIDEO_MODELS = ("virtio", "vga", "qxl", "cirrus")


ADVANCED_FIELDS = (
    "cpu_sockets",
    "cpu_cores",
    "cpu_mode",
    "tpm",
    "mouse",
    "keymap",
    "boot_menu_seconds",
    "restart_on_crash",
    "ballooning",
    "serial_port",
    "usb_controller",
    "hostdevs",
    "kvm_hidden",
)


@dataclass
class VMSpec:
    name: str
    vcpus: int = 1
    memory_mb: int = 1024
    firmware: Firmware = Firmware.BIOS
    disks: list[DiskSpec] = field(default_factory=list)
    nics: list[NicSpec] = field(default_factory=list)
    iso: str | None = None
    # A second CD drive, e.g. the virtio drivers a Windows installer needs to see the
    # disk, so the install disc can stay in the first drive.
    driver_iso: str | None = None
    description: str = ""
    os_type: str = ""  # what the admin says the guest runs, e.g. "Windows Server 2022"
    # Boot devices in order: "hd", "cdrom", "network". None: the CD first when an ISO is
    # set at creation, then the disk.
    boot: list[str] | None = None
    distributed_disks: bool = False
    distributed_rf: int = 2
    autostart: bool = False  # start with the node
    # A template is a stopped VM kept as the master copy new VMs are deployed from; it
    # cannot be powered on. linked_to: the template whose disks a linked clone's are based
    # on (copy-on-write qcow2 overlays), so that template must stay.
    template: bool = False
    linked_to: str = ""
    # When the VM went into the recycle bin (ISO 8601); empty while it is in use. A recycled
    # VM keeps its disks but cannot start until it is restored.
    recycled: str = ""
    # The display adapter: virtio (fast, Windows 10/2016+ and Linux), vga (standard VGA:
    # older Windows, which shows a black screen with virtio), qxl or cirrus.
    video: str = "virtio"

    cpu_sockets: int | None = None
    cpu_cores: int | None = None
    cpu_mode: str = "default"
    mouse: str = "tablet"
    keymap: str = "default"
    boot_menu_seconds: int = 0
    restart_on_crash: bool = True
    ballooning: bool = True
    serial_port: bool = True
    usb_controller: bool = False
    machine_type: str = "q35"
    secure_boot: bool = False
    tpm: bool = False

    hostdevs: list[dict] = field(default_factory=list)
    kvm_hidden: bool = False

    def validate(self) -> None:
        from .pci import validate_hostdevs

        validate_hostdevs(self.hostdevs, self.name)
        if (self.cpu_sockets is None) != (self.cpu_cores is None):
            raise ValueError("CPU sockets and cores must be provided together")
        if self.cpu_sockets is not None and (
            self.cpu_sockets < 1
            or self.cpu_cores < 1
            or self.cpu_sockets * self.cpu_cores != self.vcpus
        ):
            raise ValueError("vcpus must equal sockets multiplied by cores")
        if self.cpu_mode not in ("default", "host-passthrough"):
            raise ValueError("unsupported CPU mode")
        if self.mouse not in ("tablet", "ps2"):
            raise ValueError("unsupported mouse")
        if self.keymap not in ("default", "en-us", "en-gb", "de", "fr", "es", "it", "ja", "th"):
            raise ValueError("unsupported VNC keymap")
        if not 0 <= self.boot_menu_seconds <= 60:
            raise ValueError("boot menu delay must be between 0 and 60 seconds")
        if self.machine_type not in ("q35", "i440fx"):
            raise ValueError("unsupported machine type")
        if self.secure_boot and (self.firmware != Firmware.UEFI or self.machine_type != "q35"):
            raise ValueError("Secure Boot requires UEFI and Q35")
        if self.video not in VIDEO_MODELS:
            raise ValueError(f"video is one of {', '.join(VIDEO_MODELS)}")
        if len(self.os_type) > 64:
            raise ValueError("os_type is at most 64 characters")
        if not VM_NAME_RE.match(self.name):
            raise ValueError(VM_NAME_RULE)
        if self.vcpus < 1:
            raise ValueError("vcpus must be at least 1")
        if self.memory_mb < 128:
            raise ValueError("memory_mb must be at least 128")
        if self.boot is not None:
            if not self.boot or any(b not in BOOT_DEVICES for b in self.boot):
                raise ValueError(f"boot devices must be from {', '.join(BOOT_DEVICES)}")
            if len(set(self.boot)) != len(self.boot):
                raise ValueError("each boot device can appear once")
        for disk in self.disks:
            if disk.size_gb < 1:
                raise ValueError("disk size_gb must be at least 1")
            if disk.backend not in ("file", "block"):
                raise ValueError("disk backend must be 'file' or 'block'")


HOSTNAME_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
GUEST_OS = ("linux", "windows")


@dataclass
class Customization:
    """Guest OS customization for the first boot of a VM deployed from a template, like
    VMware's customization specs. Linux reads it with cloud-init (a NoCloud seed CD);
    a Windows template that was generalized with sysprep reads an unattend answer file
    from the same CD."""

    os: str = "linux"
    hostname: str = ""  # blank: the VM's name
    username: str = ""  # an admin user to create; Linux, blank: the image's default user
    password: str = ""  # that user's, and on Windows also the Administrator's
    ssh_keys: list[str] = field(default_factory=list)
    timezone: str = ""  # Linux: "Asia/Bangkok"; Windows: "SE Asia Standard Time"
    user_data: str = ""  # Linux: an own #cloud-config, used instead of the fields above

    def validate(self) -> None:
        if self.os not in GUEST_OS:
            raise ValueError("customization os must be 'linux' or 'windows'")
        if self.hostname and not HOSTNAME_RE.match(self.hostname):
            raise ValueError("hostname must be letters, digits and '-', at most 63 characters")
        if self.os == "windows" and len(self.hostname) > 15:
            raise ValueError("a Windows computer name is at most 15 characters")
        if self.username and not re.match(r"^[a-z_][a-z0-9_-]{0,31}$", self.username):
            raise ValueError("username must be lower case letters, digits, '_' or '-'")
        if any("\n" in k or not k.strip() for k in self.ssh_keys):
            raise ValueError("each SSH key is one line")


@dataclass
class CloneSpec:
    """A new VM from an existing one or from a template."""

    name: str
    # Linked: the new disks are thin overlays on the template's (instant, little space;
    # qcow2 pools only). Full: an independent copy of every disk.
    linked: bool = False
    pool: str | None = None  # full clones: put every disk here; None: beside the source's
    customization: Customization | None = None
    description: str | None = None  # None: the source's
    # Linux: give the copy its own identity before it first boots (machine-id, SSH host
    # keys, cloud-init state, logs, persistent NIC names). Windows gets a new SID only
    # from sysprep (see sysprep_vm).
    reset_identity: bool = True

    def validate(self) -> None:
        if not VM_NAME_RE.match(self.name):
            raise ValueError(VM_NAME_RULE)
        if self.linked and self.pool:
            raise ValueError("a linked clone's disks stay in the template's pool")
        if self.customization:
            self.customization.validate()


def clone_spec(source: VMSpec, clone: CloneSpec, source_uuid: str = "") -> VMSpec:
    """The new VM's spec: the source's hardware with its own name, new MAC addresses, no
    disc in the drives, booting from disk; drivers fill in disks and the seed CD."""
    return VMSpec(
        name=clone.name,
        vcpus=source.vcpus,
        memory_mb=source.memory_mb,
        firmware=source.firmware,
        disks=[
            DiskSpec(
                size_gb=d.size_gb,
                backend=d.backend,
                pool=d.pool if clone.linked or not clone.pool else clone.pool,
                bus=d.bus,
            )
            for d in source.disks
        ],
        nics=[NicSpec(network=n.network, model=n.model) for n in source.nics],
        description=source.description if clone.description is None else clone.description,
        os_type=source.os_type,
        boot=["hd"],
        linked_to=source_uuid if clone.linked else "",
        video=source.video,
    )


def snapshot_allowed(spec: VMSpec, backends: list[str]) -> None:
    """Shared rules: snapshots live inside qcow2 images, and never on templates."""
    if any(d.resource for d in spec.disks):
        raise InvalidState("Distributed disk snapshots: not supported yet")
    if spec.template:
        raise InvalidState("templates do not take snapshots: linked clones depend on their disks")
    if any(b != "file" for b in backends):
        raise InvalidState(
            "snapshots need qcow2 disks (a folder, thin disk or NFS pool); this VM has a disk "
            "on block storage (LVM/iSCSI), so back it up instead"
        )


class PoolType(StrEnum):
    DIR = "dir"  # directory on a local filesystem
    NFS = "nfs"
    ISCSI = "iscsi"  # log in to a target, then LVM on the chosen LUN
    LVM = "lvm"  # LVM volume group on a block device: local disk or FC/multipath LUN
    # A whole local disk formatted XFS, holding thin qcow2 images: disks take only the
    # space the guest writes, and imports skip empty areas instead of writing zeros.
    DISK = "disk"


BLOCK_POOL_TYPES = (PoolType.ISCSI, PoolType.LVM)
WIPE_POOL_TYPES = (*BLOCK_POOL_TYPES, PoolType.DISK)
DEV_RE = re.compile(r"^/dev/[A-Za-z0-9_./:-]+$")
IQN_RE = re.compile(r"^(iqn\.\d{4}-\d{2}\.[^\s]+|eui\.[0-9A-Fa-f]{16})$")
HOST_RE = re.compile(r"^[A-Za-z0-9_.:\[\]-]+$")


@dataclass
class PoolSpec:
    name: str
    type: PoolType
    path: str | None = None  # dir: where images live
    host: str | None = None  # nfs server, or iSCSI portal host
    port: int = 3260  # iSCSI portal port
    export: str | None = None  # nfs export path
    iqn: str | None = None  # iSCSI target IQN
    lun: int = 0
    device: str | None = None  # lvm: /dev/mapper/mpatha, /dev/disk/by-id/..., /dev/sdb
    # lvm only: several disks in one volume group (the pool is their sum). `device`, when
    # set, is the first of them.
    devices: list[str] | None = None
    # Creating an LVM volume group erases the device; callers must say they mean it.
    confirm_wipe: bool = False
    # disk only: a hybrid pool. `devices` (HDDs or an md RAID) hold the data and these
    # SSDs cache it (LVM dm-cache); cache_gb None uses all of them.
    cache_devices: list[str] | None = None
    cache_mode: str = "writethrough"
    cache_gb: int | None = None

    @property
    def disk_backend(self) -> str:
        return "block" if self.type in BLOCK_POOL_TYPES else "file"

    def all_devices(self) -> list[str]:
        """The pool's disks: `devices`, or the single `device`."""
        if self.devices:
            return list(self.devices)
        return [self.device] if self.device else []

    def validate(self) -> None:
        if not NAME_RE.match(self.name):
            raise ValueError("pool name must use only letters, digits, '_', '.', '-'")
        if self.type == PoolType.DIR:
            if self.path is not None and not self.path.startswith("/"):
                raise ValueError("dir pool path must be absolute")
        elif self.type == PoolType.NFS:
            if not self.host or not HOST_RE.match(self.host):
                raise ValueError("nfs pool needs a server host")
            if not self.export or not self.export.startswith("/"):
                raise ValueError("nfs pool needs an absolute export path")
        elif self.type == PoolType.ISCSI:
            if not self.host or not HOST_RE.match(self.host):
                raise ValueError("iscsi pool needs a portal host")
            if not self.iqn or not IQN_RE.match(self.iqn):
                raise ValueError("iscsi pool needs a target IQN (iqn.YYYY-MM.... or eui....)")
            if self.lun < 0 or not 0 < self.port < 65536:
                raise ValueError("invalid iSCSI LUN or port")
        elif self.type in (PoolType.LVM, PoolType.DISK):
            devices = self.all_devices()
            if not devices or not all(DEV_RE.match(d) for d in devices):
                raise ValueError(f"{self.type} pool needs a block device path under /dev/")
            if len(set(devices)) != len(devices):
                raise ValueError("the same disk is listed twice")
            if self.type == PoolType.DISK and len(devices) > 1 and not self.cache_devices:
                raise ValueError("a thin (XFS) pool takes one disk; use LVM for several")
            if self.cache_devices:
                if self.type != PoolType.DISK:
                    raise ValueError("an SSD cache goes on a thin (XFS) pool")
                if not all(DEV_RE.match(d) for d in self.cache_devices):
                    raise ValueError("cache disks are block device paths under /dev/")
                if set(self.cache_devices) & set(devices):
                    raise ValueError("a disk cannot hold data and cache both")
                if self.cache_mode not in ("writethrough", "writeback"):
                    raise ValueError("cache mode is writethrough or writeback")
                if self.cache_gb is not None and self.cache_gb < 1:
                    raise ValueError("the cache is at least 1 GB")
        if self.type in WIPE_POOL_TYPES and not self.confirm_wipe:
            raise ValueError("this pool erases its device; set confirm_wipe to true")


@dataclass
class PoolInfo:
    name: str
    type: PoolType
    active: bool
    capacity_gb: float
    allocation_gb: float
    available_gb: float
    source: str = ""  # human-readable origin: path, host:/export, iqn/lun, device
    # Hybrid pools: their SSD cache (mode, size_gb, used_pct, dirty_gb, hit ratios).
    # hybrid is true for any pool on its own volume group, with a cache or without.
    hybrid: bool = False
    cache: dict | None = None
    display_name: str = ""


class PoolNotFound(LookupError):
    pass


SNAPSHOT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")


@dataclass
class SnapshotInfo:
    """A point-in-time copy of a VM's disks (and, taken while it ran, its memory) that the
    VM can go back to."""

    name: str
    created: str  # ISO 8601
    vm_state: str  # "running" when memory is included: reverting resumes the VM
    description: str = ""
    parent: str = ""  # the snapshot this one was taken after
    current: bool = False  # the VM's disks are based on this one (VMware's "You are here")


class SnapshotNotFound(LookupError):
    pass


def check_snapshot_name(name: str) -> None:
    if not SNAPSHOT_NAME_RE.match(name):
        raise ValueError(
            "snapshot name: letters, digits and '_.-' (no spaces), starting with a letter or digit"
        )


@dataclass
class VMInfo:
    uuid: str
    spec: VMSpec
    state: VMState
    # Running with settings saved that only apply after the next power off and on.
    restart_needed: bool = False
    pause_reason: str = ""
    storage_error_protection: str = "unknown"


@dataclass
class NetworkInfo:
    name: str
    bridge: str  # the Linux bridge VMs are plugged into
    vlan: int | None = None  # 802.1Q tag on the uplink; None: untagged (the LAN itself)
    active: bool = True


@dataclass
class NetworkSpec:
    """A VM network on a VLAN of the node's LAN bridge (br0): VMs on it see the frames
    tagged `vlan` on the switch port, untagged."""

    name: str
    vlan: int

    def validate(self) -> None:
        if not NAME_RE.match(self.name):
            raise ValueError("network name must use only letters, digits, '_', '.', '-'")
        if not 1 <= self.vlan <= 4094:
            raise ValueError("VLAN ID must be 1 to 4094")


@dataclass
class DiskEdit:
    """One disk in a VM edit: index of an existing disk (to keep or grow), or None for a
    new disk of size_gb in pool."""

    size_gb: int
    index: int | None = None
    pool: str = "default"
    distributed: bool = False
    distributed_rf: int = 2


@dataclass
class NicEdit:
    """One NIC in a VM edit: mac of an existing NIC (to keep or move), or None for new."""

    network: str = "default"
    mac: str | None = None
    model: str = "virtio"


@dataclass
class VMEdit:
    """A VM's new settings. Fields left None stay as they are. disks and nics, when given,
    are the whole new list: existing entries left out are removed."""

    description: str | None = None
    os_type: str | None = None
    vcpus: int | None = None
    memory_mb: int | None = None
    boot: list[str] | None = None
    autostart: bool | None = None
    video: str | None = None
    disks: list[DiskEdit] | None = None
    nics: list[NicEdit] | None = None
    # Removing a disk detaches it; this also deletes its volume and data.
    delete_removed_disks: bool = False
    cpu_sockets: int | None = None
    cpu_cores: int | None = None
    cpu_mode: str | None = None
    tpm: bool | None = None
    mouse: str | None = None
    keymap: str | None = None
    boot_menu_seconds: int | None = None
    restart_on_crash: bool | None = None
    ballooning: bool | None = None
    serial_port: bool | None = None
    usb_controller: bool | None = None

    hostdevs: list[dict] | None = None
    kvm_hidden: bool | None = None

    def apply_to(self, spec: VMSpec) -> VMSpec:
        """The VMSpec this edit asks for, validated; disks and NICs are checked apart."""
        new = VMSpec(**{**spec.__dict__})
        for name in (
            "description",
            "os_type",
            "vcpus",
            "memory_mb",
            "boot",
            "autostart",
            "video",
            *ADVANCED_FIELDS,
        ):
            if getattr(self, name) is not None:
                setattr(new, name, getattr(self, name))
        new.validate()
        if self.disks is not None:
            seen = [d.index for d in self.disks if d.index is not None]
            if len(set(seen)) != len(seen) or any(not 0 <= i < len(spec.disks) for i in seen):
                raise ValueError("unknown or repeated disk index")
            for d in self.disks:
                if d.size_gb < 1:
                    raise ValueError("disk size_gb must be at least 1")
                if d.index is not None and d.size_gb < spec.disks[d.index].size_gb:
                    raise ValueError(f"disk {d.index + 1} cannot shrink, only grow")
            if not self.disks:
                raise ValueError("a VM needs at least one disk")
        if self.nics is not None:
            macs = [n.mac for n in self.nics if n.mac]
            known = {n.mac for n in spec.nics}
            if len(set(macs)) != len(macs) or not set(macs) <= known:
                raise ValueError("unknown or repeated NIC")
        return new


@dataclass
class GuestInterface:
    name: str
    mac: str
    ips: list[str] = field(default_factory=list)  # with prefix, e.g. 10.0.0.21/24


@dataclass
class VMStats:
    """How busy a running VM is right now. CPU is a percentage of all its vCPUs;
    rates are averaged since the previous sample. None means not known (yet): memory
    use needs the balloon driver in the guest."""

    cpu_pct: float | None = None
    mem_used_mb: int | None = None
    disk_read_bps: float = 0.0
    disk_write_bps: float = 0.0
    net_rx_bps: float = 0.0
    net_tx_bps: float = 0.0


@dataclass
class GuestInfo:
    """What the guest itself reports through qemu-guest-agent. Without an agent only
    `agent=False` (and, for NAT networks, DHCP lease addresses) is known."""

    agent: bool = False
    os_name: str = ""  # pretty name, e.g. "Ubuntu 24.04.1 LTS"
    os_version: str = ""
    kernel: str = ""
    hostname: str = ""
    interfaces: list[GuestInterface] = field(default_factory=list)
    # Filesystems as the guest sees them: what is really used, whatever the disk format.
    fs_used_gb: float | None = None
    fs_total_gb: float | None = None

    @property
    def ips(self) -> list[str]:
        return [
            ip.split("/")[0]
            for i in self.interfaces
            for ip in i.ips
            if not ip.startswith(("127.", "::1", "fe80"))
        ]


@dataclass
class HostInfo:
    hostname: str
    cpus: int  # logical CPUs (threads): what vCPUs run on
    memory_mb: int
    hypervisor: str
    sockets: int = 0
    cores: int = 0  # physical cores, all sockets
    threads: int = 0  # = cpus


class VMNotFound(LookupError):
    pass


class VMExists(ValueError):
    pass


class InvalidState(RuntimeError):
    pass


class MigrationFailed(RuntimeError):
    pass


class HypervisorDriver(abc.ABC):
    """Operations every node must support. The manager talks only to this interface."""

    def pci_inventory(self) -> dict:
        return {"devices": [], "iommu": False, "guidance": "PCI inventory unavailable"}

    def hardware_capabilities(self) -> dict:
        return {
            "tpm": False,
            "secure_boot": False,
            "keymaps": ["default", "en-us", "en-gb", "de", "fr", "es", "it", "ja"],
        }

    def validate_hardware(self, spec: VMSpec, previous: VMSpec | None = None) -> None:
        caps = self.hardware_capabilities()
        if spec.tpm and not (previous and previous.tpm) and not caps.get("tpm"):
            raise ValueError("TPM 2.0 requires swtpm on the selected node")
        if (
            spec.secure_boot
            and not (previous and previous.secure_boot)
            and not caps.get("secure_boot")
        ):
            raise ValueError(
                "Secure Boot requires OVMF firmware with enrolled keys on the selected node"
            )
        if (
            spec.keymap == "th"
            and not (previous and previous.keymap == "th")
            and "th" not in caps.get("keymaps", [])
        ):
            raise ValueError("Thai VNC keymap is not available on the selected node")

    @abc.abstractmethod
    def host_info(self) -> HostInfo: ...

    @abc.abstractmethod
    def list_vms(self) -> list[VMInfo]: ...

    @abc.abstractmethod
    def get_vm(self, uuid: str) -> VMInfo: ...

    @abc.abstractmethod
    def create_vm(self, spec: VMSpec) -> VMInfo: ...

    @abc.abstractmethod
    def start_vm(self, uuid: str) -> VMInfo: ...

    @abc.abstractmethod
    def stop_vm(self, uuid: str, force: bool = False) -> VMInfo: ...

    def restart_vm(self, uuid: str, force: bool = False) -> VMInfo:
        """Reboot a running VM: through the guest (ACPI), or a hard reset with force."""
        raise NotImplementedError

    @abc.abstractmethod
    def delete_vm(self, uuid: str) -> None: ...

    @abc.abstractmethod
    def list_pools(self) -> list[PoolInfo]: ...

    @abc.abstractmethod
    def create_pool(self, spec: PoolSpec) -> PoolInfo: ...

    def cache_guard_status(self) -> dict:
        """Latest cache guard observation; unsupported drivers have no caches."""
        return {"caches": [], "actions": [], "checked_at": None, "error": None}

    def pool_cache(
        self,
        name: str,
        action: str,
        devices: list[str] | None = None,
        mode: str = "writethrough",
        size_gb: int | None = None,
    ) -> PoolInfo:
        """A hybrid pool's SSD cache: add (erases the SSDs), remove (flushes first) or
        mode (writethrough/writeback)."""
        raise NotImplementedError

    @abc.abstractmethod
    def delete_pool(self, name: str) -> None:
        """Stop managing the pool. Data on it (images, LVM volumes) is left in place."""

    def migrate_vm(
        self,
        uuid: str,
        dest_uri: str,
        copy_storage: bool = False,
        bandwidth_mib: int | None = None,
        data_address: str = "",
    ) -> None:
        """Move the VM to the node whose libvirt daemon is at `dest_uri`. With
        `data_address` the VM's memory and disks travel to that address of the destination
        (its migration interface), while libvirt still talks over `dest_uri`.

        A running VM keeps running (live migration); a stopped one is moved by definition
        only, which needs shared storage. With `copy_storage` the disks are copied to the
        same-named pool on the destination while the VM runs, then removed here.
        """
        raise NotImplementedError

    def abort_migration(self, uuid: str) -> bool:
        """Stop a live migration in progress; the VM keeps running here."""
        return False

    def vm_definition(self, uuid: str) -> str:
        """The VM's saved definition, enough for `define_vm` on another node to run the
        same VM from the same shared disks (HA restart). Opaque to the caller."""
        raise NotImplementedError

    def define_vm(self, definition: str) -> VMInfo:
        """Register a VM from `vm_definition` here without creating any disk. A CD whose
        file this node does not have is left empty."""
        raise NotImplementedError

    def forget_vm(self, uuid: str) -> None:
        """Stop (if needed) and unregister a VM another node now runs, keeping its
        disks; drops its node-local UEFI and seed files."""
        raise NotImplementedError

    def migration_files(self, uuid: str) -> dict[str, bytes]:
        """Node-local files the VM needs on the destination that libvirt does not move:
        UEFI variables and the VM's customization CD. Path -> content."""
        return {}

    def stage_migration_files(self, files: dict[str, bytes]) -> list[str]:
        """Write files from `migration_files` here before a VM arrives. Refuses paths
        that another VM on this node uses. Returns the paths written."""
        return []

    def prepare_distributed(self, definition: str) -> None:
        """Prepare shared block devices before a migration; legacy drivers do nothing."""
        from .distributed import disks_from_xml

        if disks_from_xml(definition):
            raise InvalidState("Distributed disks are unavailable on this driver")

    def refresh_pools(self, names: list[str]) -> None:
        """Re-read these pools: a shared pool lists a volume another node made only after
        a refresh, and libvirt finds a VM's disk volumes by that list."""
        return None  # drivers without a pool cache have nothing to re-read

    def remove_migration_files(self, paths: list[str]) -> list[str]:
        """Delete staged or left-behind files that no VM on this node uses any more."""
        return []

    def insert_cdrom(self, uuid: str, iso: str | None) -> VMInfo:
        """Put an ISO in the VM's CD drive, or empty it with None; works while it runs."""
        raise NotImplementedError

    def update_vm(self, uuid: str, edit: VMEdit) -> VMInfo:
        """Change a VM's settings. On a running VM disks and NICs change at once; CPU,
        memory and boot order are saved for its next start (restart_needed)."""
        raise NotImplementedError

    def set_template(self, uuid: str, template: bool) -> VMInfo:
        """Convert a stopped VM to a template, or a template back to a VM (refused while
        linked clones are based on it)."""
        raise NotImplementedError

    def set_recycled(self, uuid: str, at: str) -> VMInfo:
        """Move a stopped VM into the recycle bin (`at`: when), or restore it with ""."""
        raise NotImplementedError

    def clone_vm(self, uuid: str, clone: CloneSpec) -> VMInfo:
        """Deploy a new VM from a template or a stopped VM: a full copy of its disks, or for
        templates on qcow2 pools a linked clone. The new VM is left stopped."""
        raise NotImplementedError

    def list_snapshots(self, uuid: str) -> list[SnapshotInfo]:
        """The VM's snapshots, oldest first."""
        return []

    def create_snapshot(
        self, uuid: str, name: str, description: str = "", restart: bool = False
    ) -> SnapshotInfo:
        """Snapshot the VM's disks; a running VM's memory too (it pauses briefly).

        `restart`: a running UEFI VM that cannot be snapshotted live yet may be shut down
        and started again first."""
        raise NotImplementedError

    def move_disks(self, uuid: str, moves: dict[int, str]) -> VMInfo:
        """Disks (by their order, 0 = the first) to other pools on this node: copied while
        the VM runs (block copy, then a switch to the copy) or while it is off, then the
        old volume is deleted."""
        raise NotImplementedError

    def distributed_transfer(self, uuid: str, action: str, rf: int = 2) -> dict:
        """Move legacy NFS disks, roll back, or clean retained copies."""
        raise InvalidState("Distributed storage transfers require a libvirt compute node")

    def distributed_transfer_status(self, uuid: str) -> dict:
        return {}

    def disk_move_progress(self, uuid: str) -> dict:
        """{"step", "percent"} of a move_disks running for this VM; {} when none is."""
        return {}

    def switch_to_virtio(self, uuid: str) -> VMInfo:
        """Move a Windows VM's SATA disks to VirtIO once its guest tools are in: start it
        once with a small VirtIO disk so Windows binds the driver, then switch the bus."""
        raise NotImplementedError

    def sysprep_vm(self, uuid: str) -> None:
        """Start sysprep /generalize /oobe /shutdown in the running Windows VM, through its
        guest agent: the VM shuts down, ready to become a template."""
        raise NotImplementedError

    def rename_vm(self, uuid: str, name: str) -> VMInfo:
        """Give the stopped VM a new name (Thai allowed). Its disk files keep theirs."""
        raise NotImplementedError

    def revert_snapshot(self, uuid: str, name: str) -> VMInfo:
        """Put the VM back as it was at the snapshot: running if memory was included."""
        raise NotImplementedError

    def delete_snapshot(self, uuid: str, name: str) -> None:
        """Remove a snapshot; the VM itself is unchanged."""
        raise NotImplementedError

    def list_networks(self) -> list[NetworkInfo]:
        """The networks VMs on this node can be plugged into."""
        return [NetworkInfo(name="default", bridge="br0")]

    def create_network(self, spec: NetworkSpec) -> NetworkInfo:
        raise NotImplementedError

    def retag_network(self, name: str, vlan: int) -> NetworkInfo:
        """Move consumers without stopping them; restore the old network on failure."""
        raise NotImplementedError

    def rename_network(self, name: str, new_name: str) -> NetworkInfo:
        raise NotImplementedError

    def delete_network(self, name: str) -> None:
        raise NotImplementedError

    def apply_edge(self, config: dict, router: bool) -> None:
        """Set up the virtual router (when `router`) and the firewall from an
        edge.EdgeConfig in dict form."""
        raise NotImplementedError

    def run_command(self, line: str) -> tuple[int, str]:
        """Run an allowlisted diagnostic command on this node (see terminal.py)."""
        raise NotImplementedError

    def net_test(self, kind: str, target: str, network: str = "") -> tuple[bool, str]:
        """Ping or trace `target` from this node, out of `network` when it has a router."""
        raise NotImplementedError

    def list_local_disks(self) -> list:
        """Whole disks on this node that could become an LVM pool (disks.LocalDisk)."""
        return []

    def pool_path(self, name: str) -> str | None:
        """The folder a file-based pool (folder, thin XFS disk, NFS) keeps its files in,
        when this process can reach it; None for LVM pools and pools on other nodes."""
        return None

    def containers(self):
        """This node's LXC containers (containers.LxcContainers and alike)."""
        raise NotImplementedError

    def host_system(self):
        """The node itself: its summary, network ports and settings (host.HostSystem)."""
        raise NotImplementedError

    @contextmanager
    def scratch_space(self, pool: str, size_gb: int) -> Iterator[Path]:
        """A temporary directory with room for size_gb of disk images, on storage pool
        `pool` where the driver can do that, so a large import does not fill the system
        disk. Removed afterwards."""
        path = Path(tempfile.mkdtemp(prefix="ibhics-scratch-"))
        try:
            yield path
        finally:
            shutil.rmtree(path, ignore_errors=True)

    def guest_info(self, uuid: str) -> GuestInfo:
        """OS, hostname and addresses as the running guest reports them."""
        return GuestInfo()

    def list_guest_info(self) -> dict[str, GuestInfo]:
        """guest_info for every running VM on this node, keyed by uuid."""
        result = {}
        for vm in self.list_vms():
            if vm.state == VMState.RUNNING:
                try:
                    result[vm.uuid] = self.guest_info(vm.uuid)
                except (VMNotFound, InvalidState):
                    continue
        return result

    def list_vm_stats(self) -> dict[str, VMStats]:
        """VMStats for every running VM on this node, keyed by uuid."""
        return {}

    def backup_boot_ready(self, uuid: str) -> bool:
        """A responding guest agent proves more than the VM's running state."""
        raise NotImplementedError

    def backup_screenshot(self, uuid: str) -> tuple[bytes, str]:
        raise NotImplementedError

    def console_address(self, uuid: str) -> tuple[str, int]:
        """Host and TCP port of the running VM's VNC display, reachable from this node."""
        raise NotImplementedError

    # Backup primitives. Agents and the manager's own node implement them; the backup
    # engine (ibhics.backup) does the rest.

    def export_disks(self, uuid: str) -> AbstractContextManager[list[Path]]:
        """Raw images of the VM's disks, consistent with each other, for the length of the
        with-block. Running VMs keep running."""
        raise NotImplementedError

    def import_disk(self, uuid: str, index: int, raw_image: Path) -> None:
        """Overwrite disk `index` of a stopped VM with a raw image."""
        raise NotImplementedError
