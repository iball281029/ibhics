"""Request and response models for the ibHiCS REST API."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import BaseModel, Field, SecretStr, model_serializer, model_validator

from ..backup import BackupInfo, BackupTarget, TargetType
from ..cluster.topology import NodeRole, Topology
from ..hypervisor import (
    CloneSpec,
    Customization,
    DiskEdit,
    DiskSpec,
    Firmware,
    HostInfo,
    NetworkSpec,
    NicEdit,
    NicSpec,
    PoolInfo,
    PoolSpec,
    PoolType,
    VMEdit,
    VMInfo,
    VMSpec,
    VMState,
)
from ..hypervisor.base import ADVANCED_FIELDS
from ..hypervisor.host import HostNetwork, IfaceConfig, SettingsEdit
from ..importer.nics import validate_mac

# VM names: letters (English or Thai), digits, '_', '.', '-'; see hypervisor.base.VM_NAME_RE.
VM_NAME_PATTERN = r"^[a-zA-Z0-9\u0E00-\u0E7F][a-zA-Z0-9\u0E00-\u0E7F_.-]{0,62}$"


class DiskIn(BaseModel):
    size_gb: int = Field(ge=1, le=65536)
    backend: str = Field(default="file", pattern="^(file|block)$")
    pool: str = "default"
    bus: str = Field(default="virtio", pattern="^(virtio|sata)$")  # sata: no virtio driver


class NicIn(BaseModel):
    network: str = "default"
    model: str = Field(default="virtio", pattern="^(virtio|e1000e|e1000)$")
    mac: str | None = Field(default=None, pattern="^([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$")


class DiskOut(BaseModel):
    @model_serializer(mode="wrap")
    def serialize_identity(self, handler):
        data = handler(self)
        if not self.resource:
            data.pop("resource", None)
            data.pop("cluster_id", None)
        return data

    resource: str = ""
    cluster_id: str = ""
    size_gb: int
    backend: str
    pool: str
    used_gb: float | None = None
    bus: str = "virtio"


class NicOut(BaseModel):
    network: str
    model: str
    mac: str | None = None


class HostDeviceIn(BaseModel):
    address: str = Field(pattern=r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]$")
    kind: Literal["pci", "mdev"] = "pci"
    mdev_type: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$")
    mdev_uuid: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$"
    )
    multifunction: bool = False
    rom_bar: bool | None = None


class VMHardware(BaseModel):
    hostdevs: list[dict] = Field(default_factory=list, max_length=64)
    kvm_hidden: bool = False

    @model_validator(mode="after")
    def validate_devices(self) -> Self:
        self.hostdevs = [HostDeviceIn(**d).model_dump(exclude_none=True) for d in self.hostdevs]
        return self

    cpu_sockets: int | None = Field(default=None, ge=1, le=256)
    cpu_cores: int | None = Field(default=None, ge=1, le=256)
    cpu_mode: Literal["default", "host-passthrough"] = "default"
    mouse: Literal["tablet", "ps2"] = "tablet"
    keymap: Literal["default", "en-us", "en-gb", "de", "fr", "es", "it", "ja", "th"] = "default"
    boot_menu_seconds: int = Field(default=0, ge=0, le=60)
    restart_on_crash: bool = True
    ballooning: bool = True
    serial_port: bool = True
    usb_controller: bool = False
    machine_type: Literal["q35", "i440fx"] = "q35"
    secure_boot: bool = False
    tpm: bool = False


class VMCreate(VMHardware):
    distributed_disks: bool = False
    distributed_rf: Literal[2, 3] = 2
    name: str = Field(pattern=VM_NAME_PATTERN)
    vcpus: int = Field(default=1, ge=1, le=256)
    memory_mb: int = Field(default=1024, ge=128)
    firmware: Firmware = Firmware.BIOS
    disks: list[DiskIn] = Field(default_factory=lambda: [DiskIn(size_gb=20)])
    nics: list[NicIn] = Field(default_factory=lambda: [NicIn()])
    iso: str | None = None
    # Second CD drive. None: the guest tools CD for a Windows guest (its installer needs
    # the virtio drivers to see the disk), nothing otherwise. "" for none at all.
    driver_iso: str | None = None
    description: str = Field(default="", max_length=1024)
    os_type: str = Field(default="", max_length=64)
    video: str = Field(default="virtio", pattern="^(virtio|vga|qxl|cirrus)$")
    # Manager only: which compute node to place the VM on. Empty picks automatically.
    node: str | None = None

    boot: list[str] | None = None
    autostart: bool = False

    def to_spec(self) -> VMSpec:
        return VMSpec(
            **{
                k: getattr(self, k)
                for k in (*ADVANCED_FIELDS, "machine_type", "secure_boot", "boot", "autostart")
            },
            distributed_disks=self.distributed_disks,
            distributed_rf=self.distributed_rf,
            name=self.name,
            vcpus=self.vcpus,
            memory_mb=self.memory_mb,
            firmware=self.firmware,
            disks=[DiskSpec(**d.model_dump()) for d in self.disks],
            nics=[NicSpec(**n.model_dump()) for n in self.nics],
            iso=self.iso,
            driver_iso=self.driver_iso or None,
            description=self.description,
            os_type=self.os_type,
            video=self.video,
        )


class VMOut(VMHardware):
    uuid: str
    name: str
    state: VMState
    vcpus: int
    memory_mb: int
    firmware: Firmware
    disks: list[DiskOut]
    nics: list[NicOut]
    iso: str | None
    driver_iso: str | None = None
    description: str
    os_type: str = ""
    boot: list[str] | None = None
    autostart: bool = False
    restart_needed: bool = False
    pause_reason: str = ""
    storage_error_protection: str = "unknown"
    template: bool = False
    linked_to: str = ""  # uuid of the template a linked clone's disks are based on
    recycled: str = ""  # when it went into the recycle bin; empty: in use
    node: str | None = None
    video: str = "virtio"

    @classmethod
    def from_info(cls, info: VMInfo, node: str | None = None) -> VMOut:
        spec = info.spec
        return cls(
            **{k: getattr(spec, k) for k in (*ADVANCED_FIELDS, "machine_type", "secure_boot")},
            node=node,
            uuid=info.uuid,
            name=spec.name,
            state=info.state,
            vcpus=spec.vcpus,
            memory_mb=spec.memory_mb,
            firmware=spec.firmware,
            disks=[
                DiskOut(
                    size_gb=d.size_gb,
                    backend=d.backend,
                    pool=d.pool,
                    used_gb=d.used_gb,
                    bus=d.bus,
                    resource=d.resource,
                    cluster_id=d.cluster_id,
                )
                for d in spec.disks
            ],
            nics=[NicOut(network=n.network, model=n.model, mac=n.mac) for n in spec.nics],
            iso=spec.iso,
            driver_iso=spec.driver_iso,
            description=spec.description,
            os_type=spec.os_type,
            boot=spec.boot,
            autostart=spec.autostart,
            restart_needed=info.restart_needed,
            pause_reason=info.pause_reason,
            storage_error_protection=info.storage_error_protection,
            template=spec.template,
            linked_to=spec.linked_to,
            recycled=spec.recycled,
            video=spec.video,
        )


class NetworkIn(BaseModel):
    name: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$")
    vlan: int = Field(ge=1, le=4094)

    def to_spec(self) -> NetworkSpec:
        return NetworkSpec(name=self.name, vlan=self.vlan)


class FirewallRuleIn(BaseModel):
    name: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$")
    action: str = Field(default="deny", pattern="^(allow|deny)$")
    src: str = "any"
    dst: str = "any"
    proto: str = Field(default="any", pattern="^(any|tcp|udp|icmp)$")
    port: int | None = Field(default=None, ge=1, le=65535)
    enabled: bool = True
    ports: str = Field(default="", max_length=200, description="e.g. 80,443,8000-8100")
    description: str = Field(default="", max_length=200)


class FirewallSimulateIn(BaseModel):
    src: str = Field(description="a VM name or an IPv4 address")
    dst: str = Field(description="a VM name or an IPv4 address")
    proto: str = Field(default="tcp", pattern="^(tcp|udp|icmp)$")
    port: int | None = Field(default=None, ge=1, le=65535)


class EdgeOut(BaseModel):
    pending_confirm_seconds: int | None = None
    rules: list[dict]


class TerminalIn(BaseModel):
    command: str = Field(min_length=1, max_length=1000)


class NetTestIn(BaseModel):
    kind: str = Field(default="ping", pattern="^(ping|trace)$")
    target: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9.:-]{0,252}$")
    network: str = ""
    node: str = ""


class HostIfaceIn(BaseModel):
    name: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}$")
    kind: str = "ethernet"
    method: str = "manual"
    address: str = ""
    gateway: str = ""
    mtu: int | None = None
    auto: bool = True
    ports: list[str] = Field(default_factory=list)
    bond_mode: str = ""
    options: list[str] = Field(default_factory=list)
    routes: list[str] = Field(default_factory=list, description="e.g. 10.20.0.0/16 via 10.0.0.1")
    roles: list[str] = Field(default_factory=list, description="management, migration, ...")
    flow_control: str = Field(default="", pattern="^(|on|off)$")


class HostNetworkIn(BaseModel):
    """The whole of the node's /etc/network/interfaces, as the Network page edits it."""

    interfaces: list[HostIfaceIn]

    def to_network(self) -> HostNetwork:
        return HostNetwork([IfaceConfig(**i.model_dump()) for i in self.interfaces])


class HostSettingsIn(BaseModel):
    timezone: str | None = None
    dns: list[str] | None = None
    ntp: list[str] | None = None

    def to_edit(self) -> SettingsEdit:
        return SettingsEdit(**self.model_dump())


class PowerIn(BaseModel):
    action: Literal["reboot", "shutdown"]
    force: bool = Field(default=False, description="even with VMs running on the node")


class NetworkOut(BaseModel):
    name: str
    bridge: str
    vlan: int | None = None
    nodes: list[str] = Field(default_factory=list, description="compute nodes that have it")
    configurations: dict[str, dict] = Field(default_factory=dict)
    revision: int = 1
    drift: list[dict[str, str]] = Field(default_factory=list)


class DiskEditIn(BaseModel):
    size_gb: int = Field(ge=1)
    index: int | None = Field(default=None, ge=0, description="existing disk; empty = new")
    pool: str = "default"
    distributed: bool | None = None
    distributed_rf: Literal[2, 3] = 2


class NicEditIn(BaseModel):
    network: str = "default"
    mac: str | None = Field(default=None, description="existing NIC; empty = new")
    model: str = Field(default="virtio", pattern=r"^(virtio|e1000e|e1000|rtl8139)$")


class RenameIn(BaseModel):
    name: str = Field(pattern=VM_NAME_PATTERN)


class VMEditIn(BaseModel):
    """New settings for a VM. Fields left out stay as they are; disks and nics, when
    given, are the whole list (existing ones left out are removed)."""

    description: str | None = Field(default=None, max_length=1024)
    os_type: str | None = Field(default=None, max_length=64)
    vcpus: int | None = Field(default=None, ge=1, le=256)
    memory_mb: int | None = Field(default=None, ge=128)
    boot: list[str] | None = None
    autostart: bool | None = None
    video: str | None = Field(default=None, pattern="^(virtio|vga|qxl|cirrus)$")
    disks: list[DiskEditIn] | None = Field(default=None, max_length=26)
    nics: list[NicEditIn] | None = Field(default=None, max_length=16)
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

    hostdevs: list[HostDeviceIn] | None = Field(default=None, max_length=64)
    kvm_hidden: bool | None = None

    def to_edit(self) -> VMEdit:
        data = self.model_dump()
        if self.disks is not None:
            data["disks"] = [
                DiskEdit(**{**d, "distributed": bool(d["distributed"])}) for d in data["disks"]
            ]
        if self.nics is not None:
            data["nics"] = [NicEdit(**n) for n in data["nics"]]
        return VMEdit(**data)


class GuestInterfaceOut(BaseModel):
    name: str
    mac: str
    ips: list[str]


class VMStatsOut(BaseModel):
    uuid: str
    cpu_pct: float | None = None
    mem_used_mb: int | None = None
    disk_read_bps: float = 0
    disk_write_bps: float = 0
    net_rx_bps: float = 0
    net_tx_bps: float = 0


class VMGroupIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    parent: str = ""
    description: str = Field("", max_length=200)


class VMGroupUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=64)
    parent: str | None = None
    description: str | None = Field(None, max_length=200)


class VMGroupOut(BaseModel):
    id: str
    name: str
    parent: str
    description: str


class VMGroupsOut(BaseModel):
    groups: list[VMGroupOut]
    members: dict[str, str]  # VM uuid -> group id


class GroupMembersIn(BaseModel):
    vms: list[str] = Field(min_length=1)
    group: str = ""  # "" takes the VMs out of every group


class GuestOut(BaseModel):
    uuid: str = ""
    agent: bool
    os_name: str
    os_version: str
    kernel: str
    hostname: str
    interfaces: list[GuestInterfaceOut]
    ips: list[str]
    fs_used_gb: float | None = None
    fs_total_gb: float | None = None


class HostOut(BaseModel):
    hostname: str
    cpus: int
    memory_mb: int
    hypervisor: str
    sockets: int = 0
    cores: int = 0
    threads: int = 0

    @classmethod
    def from_info(cls, info: HostInfo) -> HostOut:
        return cls(**info.__dict__)


class StopRequest(BaseModel):
    force: bool = False


class SnapshotIn(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
    description: str = Field(default="", max_length=1024)
    restart: bool = False  # running UEFI VM: shut down and start again first, if needed


class SnapshotOut(BaseModel):
    name: str
    created: str
    vm_state: str
    description: str = ""
    parent: str = ""
    current: bool = False


class VMSnapshotOut(SnapshotOut):
    vm_uuid: str
    vm_name: str
    node: str
    stored_in: str = ""  # the pools of the VM's disks: snapshots live inside its qcow2 images


class RecycledOut(BaseModel):
    vm: VMOut
    expires: str | None  # when it is deleted for good; None: kept until emptied by hand


class RecycleBinOut(BaseModel):
    days: int  # how long deleted VMs are kept; 0: deleting is permanent
    vms: list[RecycledOut]


class TemplateRequest(BaseModel):
    template: bool = True  # false: convert the template back to a VM
    pool: str | None = Field(default=None, min_length=1, max_length=128)


class CustomizationIn(BaseModel):
    os: str = Field(default="linux", pattern=r"^(linux|windows)$")
    hostname: str = Field(default="", max_length=63)
    username: str = Field(default="", max_length=32)
    password: str = Field(default="", max_length=128)
    ssh_keys: list[str] = Field(default_factory=list, max_length=32)
    timezone: str = Field(default="", max_length=64)
    user_data: str = Field(default="", max_length=65536)

    def to_customization(self) -> Customization:
        return Customization(**self.model_dump())


class CloneIn(BaseModel):
    node: str | None = None
    name: str = Field(pattern=VM_NAME_PATTERN)
    linked: bool = False
    pool: str | None = None
    description: str | None = Field(default=None, max_length=1024)
    customization: CustomizationIn | None = None
    power_on: bool = False  # manager only: start the VM once it is deployed
    reset_identity: bool = True

    def to_clone(self) -> CloneSpec:
        return CloneSpec(
            name=self.name,
            linked=self.linked,
            pool=self.pool or None,
            description=self.description,
            customization=self.customization.to_customization() if self.customization else None,
            reset_identity=self.reset_identity,
        )


class FailedJobOut(BaseModel):
    help: dict | None = None

    @model_validator(mode="after")
    def explain_failure(self) -> Self:
        from .fixes import explain

        if self.state == "failed":
            self.help = explain(self.error or "Task failed")
        return self


class DeployOut(FailedJobOut):
    source_node: str
    id: str
    vm: str  # the new VM's name
    source: str  # the template's (or VM's) name
    source_uuid: str
    node: str
    linked: bool
    customized: bool
    power_on: bool
    state: str
    created: str
    finished: str | None = None
    error: str | None = None
    result: str | None = None  # the new VM's uuid


class DiskMoveIn(BaseModel):
    index: int = Field(ge=0, le=63)  # the disk's place in the VM, 0 = the first
    pool: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$")


class MigrateRequest(BaseModel):
    node: str | None = Field(default=None, description="destination; omit to pick one")
    copy_storage: bool | None = Field(
        default=None,
        description="copy disks that are not on shared storage; omit to decide automatically",
    )
    bandwidth_mib: int | None = Field(default=None, ge=1, description="limit in MiB/s")
    # Change host and storage: after the move, disks go to these pools on the new node.
    disks: list[DiskMoveIn] | None = Field(default=None, max_length=64)


class MigrationOut(FailedJobOut):
    reason: str | None = None
    id: str
    vm: str
    uuid: str
    source: str
    target: str | None
    copy_storage: bool
    live: bool
    state: str
    created: str
    finished: str | None
    error: str | None
    step: str = ""
    disk_pools: dict[int, str] | None = None


class AgentMigrate(BaseModel):
    dest_uri: str = Field(pattern=r"^qemu\+(tls|ssh|tcp)://[^\s/]+/system$")
    copy_storage: bool = False
    bandwidth_mib: int | None = Field(default=None, ge=1)
    data_address: str = Field(default="", pattern=r"^([0-9]{1,3}\.){3}[0-9]{1,3}$|^$")


class NodeJoin(BaseModel):
    name: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$")
    role: NodeRole
    address: str = Field(pattern=r"^https?://", description="Agent URL, e.g. http://10.0.0.12:8007")
    agent_token: SecretStr | None = None


class MemberOut(BaseModel):
    storage: dict | None = None
    name: str
    display_name: str = ""
    role: NodeRole
    address: str | None
    local: bool
    healthy: bool
    last_error: str | None
    maintenance: bool = False


class NodeDisplayNameIn(BaseModel):
    display_name: str = Field(max_length=80)


class MaintenanceIn(BaseModel):
    on: bool = True
    evacuate: bool = True  # move the node's VMs to other nodes first


class ClusterCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)


class ClusterOut(BaseModel):
    active_manager: str | None = None
    cluster_id: str = ""
    name: str = ""
    topology: Topology
    quorum: bool
    ha_capable: bool
    members: list[MemberOut]


class PoolCreate(BaseModel):
    name: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$")
    type: PoolType
    path: str | None = Field(default=None, description="dir: image directory")
    host: str | None = Field(default=None, description="nfs server or iSCSI portal")
    port: int = Field(default=3260, ge=1, le=65535)
    export: str | None = Field(default=None, description="nfs export path")
    iqn: str | None = None
    lun: int = Field(default=0, ge=0)
    device: str | None = Field(default=None, description="disk or lvm: e.g. /dev/disk/by-id/...")
    devices: list[str] | None = Field(
        default=None, max_length=64, description="lvm: several disks in one pool"
    )
    confirm_wipe: bool = Field(
        default=False, description="required for iscsi, lvm and disk: the device is erased"
    )
    cache_devices: list[str] | None = Field(
        default=None, max_length=16, description="disk: SSDs that cache the pool (hybrid)"
    )
    cache_mode: str = Field(default="writethrough", pattern="^(writethrough|writeback)$")
    cache_gb: int | None = Field(default=None, ge=1)

    def to_spec(self) -> PoolSpec:
        return PoolSpec(**self.model_dump())


class DiskMovesIn(BaseModel):
    moves: list[DiskMoveIn] = Field(min_length=1, max_length=64)

    def as_dict(self) -> dict[int, str]:
        return {m.index: m.pool for m in self.moves}


class PoolCacheIn(BaseModel):
    action: str = Field(pattern="^(add|remove|mode)$")
    devices: list[str] | None = Field(default=None, max_length=16)
    mode: str = Field(default="writethrough", pattern="^(writethrough|writeback)$")
    size_gb: int | None = Field(default=None, ge=1)
    confirm_wipe: bool = False

    @model_validator(mode="after")
    def _wipe(self) -> PoolCacheIn:
        if self.action == "add" and not self.confirm_wipe:
            raise ValueError("adding a cache erases its SSDs; set confirm_wipe to true")
        return self


class LocalDiskOut(BaseModel):
    path: str
    size_gb: float
    model: str
    serial: str
    transport: str
    empty: bool
    contents: str
    media: str = ""


class NodePoolOut(BaseModel):
    name: str
    display_name: str = ""
    type: PoolType
    active: bool
    capacity_gb: float | None
    allocation_gb: float | None
    available_gb: float | None
    source: str
    hybrid: bool = False
    cache: dict | None = None
    node: str | None = None

    @classmethod
    def from_info(cls, info: PoolInfo, node: str | None = None) -> Self:
        return cls(node=node, **info.__dict__)


class PoolOut(NodePoolOut):
    storage_id: str | None = None
    scope: str | None = None


class StorageAttachmentOut(BaseModel):
    node: str
    pool: str
    active: bool
    capacity_gb: float | None
    allocation_gb: float | None
    available_gb: float | None


class ClusterStorageOut(BaseModel):
    id: str
    scope: str
    name: str
    type: PoolType
    source: str
    display_name: str
    active: bool
    capacity_gb: float | None
    allocation_gb: float | None
    available_gb: float | None
    hybrid: bool
    attachments: list[StorageAttachmentOut]


NAME_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$"


class BackupTargetIn(BaseModel):
    name: str = Field(pattern=NAME_PATTERN)
    type: TargetType
    path: str | None = Field(default=None, description="local: backup directory on each node")
    host: str | None = Field(default=None, description="nfs or smb server")
    export: str | None = Field(default=None, description="nfs export path")
    share: str | None = Field(default=None, description="smb share name")
    username: str | None = None
    password: str | None = None
    domain: str | None = None
    port: int = Field(default=3260, ge=1, le=65535, description="iscsi portal port")
    iqn: str | None = Field(default=None, description="iscsi target IQN")
    lun: int = Field(default=0, ge=0)
    device: str | None = Field(
        default=None, description="usb: /dev/disk/by-label/BACKUP; fc: /dev/mapper/mpathb"
    )
    confirm_wipe: bool = Field(
        default=False, description="iscsi/fc: format the LUN if it has no filesystem"
    )
    endpoint: str | None = Field(default=None, description="s3: e.g. https://minio.local:9000")
    bucket: str | None = None
    region: str = "us-east-1"
    access_key: str | None = None
    secret_key: str | None = None
    prefix: str = "ibhics"
    storage_class: Literal["STANDARD", "STANDARD_IA", "ONEZONE_IA", "GLACIER_IR"] = "STANDARD"
    compression: Literal["fast", "balanced", "maximum"] = "balanced"
    immutability_days: int = Field(default=0, ge=0, le=36500)
    pool: str | None = Field(
        default=None, pattern=NAME_PATTERN, description="local: keep backups in this storage pool"
    )
    quota_gb: int | None = Field(default=None, ge=1, description="local: space set aside (GB)")

    def to_target(self) -> BackupTarget:
        return BackupTarget(**self.model_dump())


TARGET_FIELDS = {
    TargetType.LOCAL: ("path", "pool", "quota_gb"),
    TargetType.NFS: ("host", "export", "prefix"),
    TargetType.SMB: ("host", "share", "username", "password", "domain", "prefix"),
    TargetType.USB: ("device", "prefix"),
    TargetType.ISCSI: ("host", "port", "iqn", "lun", "confirm_wipe", "prefix"),
    TargetType.FC: ("device", "confirm_wipe", "prefix"),
    TargetType.S3: (
        "endpoint",
        "bucket",
        "region",
        "access_key",
        "secret_key",
        "prefix",
        "storage_class",
    ),
}


class BackupTargetOut(BaseModel):
    name: str
    type: TargetType
    source: str
    shared: bool
    on_demand: bool  # attached only while a job runs, detached (isolated) otherwise
    settings: dict  # the target's fields, secrets masked

    @classmethod
    def from_target(cls, target: BackupTarget, *, shared: bool | None = None) -> BackupTargetOut:
        fields = (*TARGET_FIELDS[target.type], "compression", "immutability_days")
        settings = {k: v for k, v in target.public_dict().items() if k in fields and v}
        return cls(
            name=target.name,
            type=target.type,
            source=target.describe(),
            shared=target.shared if shared is None else shared,
            on_demand=target.on_demand,
            settings=settings,
        )


class BackupOut(BaseModel):
    entity_type: Literal["vm", "container"] = "vm"
    id: str
    vm_name: str
    vm_uuid: str
    created: str
    size_bytes: int
    stored_bytes: int
    disks: int
    kind: str = "full"
    source_id: str | None = None
    read_bytes: int = 0
    note: str = ""
    new_data_bytes: int = 0
    dedup_saved_bytes: int = 0
    compression: str = "legacy-zlib"
    verified: Literal["passed", "failed", "skipped"] = "skipped"
    verification: dict | None = None
    immutable_until: str | None = None
    lock_status: str = "none"
    suspicious: bool = False
    anomaly_reason: str = ""
    node: str | None = None  # set for local targets: the node that holds the backup

    @classmethod
    def from_info(cls, info: BackupInfo, node: str | None = None) -> BackupOut:
        return cls(node=node, **info.__dict__)


class BackupRequest(BaseModel):
    target: str
    keep_last: int | None = Field(default=None, ge=1, description="prune older backups after")
    mode: Literal["incremental", "active_full"] = "incremental"


class BackupOperation(BaseModel):
    node: str | None = None
    destination: str | None = None
    archive: bool = False


class RestoreRequest(BaseModel):
    name: str | None = Field(default=None, pattern=VM_NAME_PATTERN, description="default: original")
    node: str | None = Field(default=None, description="shared targets: where to restore")
    pool: str | None = Field(default=None, description="put every disk in this pool")
    source_node: str | None = Field(default=None, description="local targets: node holding it")


class PolicyIn(BaseModel):
    entity_type: Literal["vm", "container"] = "vm"
    allow_stop: bool = False
    name: str = Field(pattern=NAME_PATTERN)
    target: str
    vms: list[str] = Field(default_factory=list, description="VM names; empty means every VM")
    at: str | None = Field(default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$", description="daily")
    every_hours: int | None = Field(default=None, ge=1, le=168)
    keep_last: int = Field(default=7, ge=1, le=1000)
    enabled: bool = True
    mode: Literal["incremental", "active_full"] = "incremental"
    full_weekday: int | None = Field(default=None, ge=0, le=6)
    synthetic_weekday: int | None = Field(default=None, ge=0, le=6)
    keep_weekly: int = Field(default=0, ge=0, le=520)
    keep_monthly: int = Field(default=0, ge=0, le=120)
    keep_yearly: int = Field(default=0, ge=0, le=100)
    copy_target: str | None = None
    copy_keep_last: int = Field(default=14, ge=1, le=1000)
    archive_target: str | None = None
    archive_weekday: int = Field(default=6, ge=0, le=6)
    archive_keep_weekly: int = Field(default=4, ge=0, le=520)
    archive_keep_monthly: int = Field(default=12, ge=0, le=120)
    archive_keep_yearly: int = Field(default=3, ge=0, le=100)
    verify_after_backup: bool = False
    verify_pool: str | None = Field(default=None, pattern=NAME_PATTERN)
    verify_timeout: int = Field(default=300, ge=1, le=3600)
    retries: int = Field(default=2, ge=0, le=10)
    retry_delay_minutes: int = Field(default=15, ge=1, le=1440)
    rpo_hours: float | None = Field(default=None, gt=0)


class PolicyOut(PolicyIn):
    last_run: str | None = None
    created: str | None = None


class JobOut(FailedJobOut):
    entity_type: Literal["vm", "container"] = "vm"
    id: str
    kind: str
    state: str
    target: str
    vm: str
    node: str | None
    policy: str | None
    created: str
    finished: str | None
    result: str | None
    error: str | None
    step: str = ""
    percent: float | None = None
    report: dict = Field(default_factory=dict)
    progress: dict = Field(default_factory=dict)
    cancel_requested: bool = False


# Agent-only request bodies: the manager sends the whole target, credentials included.


class AgentBackupRun(BaseModel):
    uuid: str
    target: dict
    mode: Literal["incremental", "active_full", "container_stop"] = "incremental"


class AgentBackupOperation(BaseModel):
    target: dict
    backup_id: str
    destination: dict | None = None
    archive: bool = False


class AgentBackupList(BaseModel):
    target: dict
    vm_name: str | None = None


class AgentRestore(BaseModel):
    target: dict
    backup_id: str
    name: str | None = Field(default=None, pattern=VM_NAME_PATTERN)
    pool: str | None = None


class AgentVerify(AgentRestore):
    timeout: int = Field(default=300, ge=1, le=3600)


class AgentBackupDelete(BaseModel):
    target: dict
    backup_id: str


class AgentPrune(BaseModel):
    target: dict
    vm_name: str
    keep_last: int = Field(ge=1)
    weekly: int = Field(default=0, ge=0)
    monthly: int = Field(default=0, ge=0)
    yearly: int = Field(default=0, ge=0)


# Sign-in and users


class LoginRequest(BaseModel):
    provider: Literal["local", "directory"] | None = None
    username: str = Field(max_length=64)
    code: str = Field(default="", max_length=64)
    password: str = Field(max_length=256)


class PasswordChange(BaseModel):
    current_password: str = Field(max_length=256)
    new_password: str = Field(max_length=256)


class UserOut(BaseModel):
    external_username: str = ""
    source: str = "local"
    name: str
    role: str
    enabled: bool
    must_change_password: bool
    created: str
    last_login: str | None
    totp_enabled: bool = False
    require_2fa: bool = False
    permissions: list[str] = Field(default_factory=list)

    @classmethod
    def from_user(cls, user) -> UserOut:
        return cls(
            name=user.name,
            source=user.source,
            external_username=user.external_username,
            role=str(user.role),
            enabled=user.enabled,
            must_change_password=user.must_change_password,
            created=user.created,
            last_login=user.last_login,
            totp_enabled=bool(user.totp_secret),
            require_2fa=bool(getattr(user, "require_totp", False)),
            permissions=user.permissions,
        )


class LoginOut(BaseModel):
    token: str  # for scripts: send as "Authorization: Bearer <token>"; browsers use the cookie
    idle_timeout: int
    user: UserOut


class UserIn(BaseModel):
    name: str = Field(max_length=32)
    role: str = Field(pattern=r"^[a-z][a-z0-9_.-]{1,31}$")
    password: str = Field(max_length=256)


class UserUpdate(BaseModel):
    role: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_.-]{1,31}$")
    enabled: bool | None = None
    password: str | None = Field(default=None, max_length=256)
    require_2fa: bool | None = None


class AuditOut(BaseModel):
    time: str
    user: str
    action: str
    target: str
    result: int
    address: str


# ibHiCS Migrate


class SourceIn(BaseModel):
    name: str
    type: str = Field(pattern=r"^(vmware|kvm|nutanix|sangfor|ova|disk)$")
    host: str | None = None
    username: str | None = None
    password: str | None = Field(default=None, max_length=256)
    path: str | None = None
    verify_tls: bool = False
    transport: str = Field(default="ssh", pattern=r"^(ssh|https)$")

    def to_source(self):
        from ..importer import Source, SourceType

        return Source(**{**self.model_dump(), "type": SourceType(self.type)})


class CdromRequest(BaseModel):
    iso: str | None = Field(default=None, pattern=r"^/.+\.[iI][sS][oO]$")


class IsoOut(BaseModel):
    name: str
    path: str
    size_bytes: int
    pool: str = ""  # empty: the ISO library folder on the system disk
    folder: str = ""
    node: str = ""
    storage_id: str | None = None


class PoolFileOut(BaseModel):
    name: str
    path: str  # relative to the pool
    dir: bool
    size_bytes: int
    modified: float


class FolderIn(BaseModel):
    path: str = Field(min_length=1, max_length=512)


class UploadOut(BaseModel):
    name: str
    size_bytes: int


class SourceCheckOut(BaseModel):
    step: str
    ok: bool
    detail: str
    hint: str


class SourceTestOut(BaseModel):
    checks: list[SourceCheckOut]
    node: str | None = None


class SourceOut(BaseModel):
    name: str
    type: str
    settings: dict  # password masked


class SourceVMOut(BaseModel):
    staged_nodes: list[str] | None = None  # manager-only placement choices for local files
    sockets: int | None = None
    cores_per_socket: int | None = None
    ref: str
    name: str
    vcpus: int
    memory_mb: int
    firmware: str
    disks_gb: list[int]
    nics: int
    networks: list[str] = []
    macs: list[str] = []
    state: str
    guest_os: str
    notes: str = ""


class DiskTarget(BaseModel):
    pool: str | None = Field(default=None, min_length=1, max_length=128)
    size_gb: int | None = Field(default=None, ge=1)


class NicTarget(BaseModel):
    network: str = Field(min_length=1, max_length=128)
    mac: str | None = None
    mac_mode: Literal["keep", "new", "custom"] = "new"

    @model_validator(mode="after")
    def check_mac(self):
        if self.mac is not None:
            self.mac = validate_mac(self.mac)
        if self.mac_mode == "custom" and not self.mac:
            raise ValueError("custom MAC mode requires a MAC")
        if self.mac_mode != "custom" and self.mac is not None:
            raise ValueError("only custom MAC mode accepts an explicit MAC")
        return self


class ImportRequest(BaseModel):
    optimize_drivers: bool = True

    cpu_sockets: int | None = Field(default=None, ge=1, le=256)
    cpu_cores: int | None = Field(default=None, ge=1, le=256)

    nics: list[NicTarget] | None = Field(default=None, max_length=16)
    disks: list[DiskTarget] | None = None
    source: str
    vm: str = Field(description="the ref from GET /migrate/sources/{name}/vms")
    name: str | None = Field(default=None, pattern=VM_NAME_PATTERN)
    node: str | None = None
    pool: str = "default"
    network: str | list[str] = Field(
        default="default", description="one network, or one per source NIC"
    )
    vcpus: int | None = Field(default=None, ge=1, le=256)
    memory_mb: int | None = Field(default=None, ge=128)
    start: bool = False
    clear_hibernation: bool = Field(
        default=False,
        description="Windows only: clear hibernation / Fast Startup on the copied disks",
    )


class ImportJobOut(FailedJobOut):
    warnings: list[str] = Field(default_factory=list)

    nics: list[NicTarget] | None = Field(default=None, max_length=16)
    disks: list[DiskTarget] | None = None
    pool: str = "default"
    id: str
    source: str
    vm: str
    name: str
    node: str
    state: str
    created: str
    finished: str | None
    result: str | None
    error: str | None
    step: str = ""
    percent: int | None = None
    via: str = ""  # the node that converted it for `node`


class AgentImportResult(VMOut):
    import_warnings: list[str] = Field(default_factory=list)


class AgentImport(BaseModel):
    optimize_drivers: bool = True

    cpu_sockets: int | None = Field(default=None, ge=1, le=256)
    cpu_cores: int | None = Field(default=None, ge=1, le=256)

    nics: list[NicTarget] | None = Field(default=None, max_length=16)
    disks: list[DiskTarget] | None = None
    source: dict
    vm: dict
    name: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$")
    pool: str = "default"
    network: str | list[str] = Field(
        default="default", description="one network, or one per source NIC"
    )
    vcpus: int | None = None
    memory_mb: int | None = None
    start: bool = False
    clear_hibernation: bool = False
