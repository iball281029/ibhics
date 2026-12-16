"""Driver for KVM/QEMU nodes through libvirt."""

from __future__ import annotations

import json
import logging
import os
import re
import select
import shutil
import subprocess
import tempfile
import time
import uuid as uuidlib
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlparse
from xml.sax.saxutils import escape, quoteattr

from . import customize, distributed, edge, hybrid, pci, terminal, vmstats
from .base import (
    ADVANCED_FIELDS,
    VIDEO_MODELS,
    VM_NAME_RE,
    CloneSpec,
    DiskSpec,
    Firmware,
    GuestInfo,
    GuestInterface,
    HostInfo,
    HypervisorDriver,
    InvalidState,
    MigrationFailed,
    NetworkInfo,
    NetworkSpec,
    NicSpec,
    PoolInfo,
    PoolNotFound,
    PoolSpec,
    PoolType,
    SnapshotInfo,
    SnapshotNotFound,
    VMEdit,
    VMExists,
    VMInfo,
    VMNotFound,
    VMSpec,
    VMState,
    VMStats,
    check_snapshot_name,
    clone_spec,
    snapshot_allowed,
)
from .domain_xml import (
    DIMM_MB,
    DISK_DEVS,
    MEMORY_SLOTS,
    META_NS,
    NAME_NS,
    apply_hardware_xml,
    build_domain_xml,
    build_volume_xml,
    cdrom_element,
    disk_element,
    disk_error_protected,
    disk_iothread_ids,
    file_name,
    hostdevs_from_xml,
    hotplug_ready,
    make_hotplug_ready,
    metadata_payload,
    nic_element,
    normalize_disk_error_policy,
    normalize_disk_io,
    recycled_at,
    set_recycled_mark,
    set_template_flag,
    template_facts,
    video_element,
    vm_meta,
    volume_name,
)
from .full_clone import try_reflink
from .net_xml import build_network_xml, render_vlan_iface, vlan_bridge, vlan_iface_file, vlan_of
from .pool_xml import (
    build_iscsi_session_xml,
    build_lvm_pool_xml,
    build_pool_xml,
    describe_pool_xml,
    iscsi_session_name,
)

GIB = 1024**3
SCRATCH_DIR = "/var/lib/ibhics/scratch"
SEED_DIR = "/var/lib/ibhics/seeds"  # guest customization CDs of deployed VMs
NVRAM_DIR = "/var/lib/libvirt/qemu/nvram"  # UEFI variables libvirt keeps per VM
MIGRATION_FILE_LIMIT = 64 << 20

try:
    import libvirt
except ImportError:  # pragma: no cover - depends on the host
    libvirt = None


def _state_from_libvirt(code: int) -> VMState:
    if code == libvirt.VIR_DOMAIN_RUNNING:
        return VMState.RUNNING
    if code == libvirt.VIR_DOMAIN_PAUSED:
        return VMState.PAUSED
    stopped = (libvirt.VIR_DOMAIN_SHUTOFF, libvirt.VIR_DOMAIN_SHUTDOWN, libvirt.VIR_DOMAIN_CRASHED)
    if code in stopped:
        return VMState.STOPPED
    return VMState.UNKNOWN


def _run(cmd: list[str]) -> None:
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed: {result.stderr.strip() or result.returncode}")


APPARMOR_LOCAL = Path("/etc/apparmor.d/local/abstractions/libvirt-qemu")
COVERED = ("/var/lib/ibhics/pools/", "/mnt/ibhics/")


def _qemu_may_write(path: Path) -> None:
    """mkdtemp makes a 0700 root folder; QEMU runs as libvirt-qemu and writes backups there."""
    path.chmod(0o755)
    try:
        shutil.chown(path, "libvirt-qemu", "kvm")
    except (LookupError, PermissionError, OSError):
        path.chmod(0o1777)  # no such user (tests, other distros): let anyone write


def allow_qemu_path(path: str, rules: Path = APPARMOR_LOCAL) -> bool:
    """Let QEMU open disk images under a folder pool outside the usual roots.

    Disks are <source pool volume>, which Debian's virt-aa-helper does not add to a
    VM's AppArmor profile; the installer allows the default roots, and this adds a
    custom folder. Profiles are rebuilt at each VM start, so no reload is needed."""
    path = os.path.realpath(path).rstrip("/")
    if any((path + "/").startswith(root) for root in COVERED) or not rules.parent.parent.is_dir():
        return False
    line = f"{path}/** rwk,"
    text = rules.read_text() if rules.exists() else ""
    if line in text.splitlines():
        return False
    rules.parent.mkdir(parents=True, exist_ok=True)
    with rules.open("a") as f:
        f.write(("" if not text or text.endswith("\n") else "\n") + line + "\n")
    return True


# What virt-sysprep resets on a deployed copy (users, data and settings stay).
log = logging.getLogger("ibhics.libvirt")
RESTART_TIMEOUT = 180  # s a guest has to shut down for a restart that applies changes
PROBE_SETTLE = 60  # s Windows gets to install the VirtIO disk driver
BLOCK_COPY_POLL = 2  # s between looks at a running disk copy
QEMU_IMG_PROGRESS = re.compile(r"\((\d+(?:\.\d+)?)/100%\)")

RESET_OPERATIONS = (
    "machine-id",
    "ssh-hostkeys",
    "logfiles",
    "bash-history",
    "tmp-files",
    "dhcp-client-state",
    "net-hwaddr",
    "udev-persistent-net",
    "utmp",
    "crash-data",
    "package-manager-cache",
    "customize",
)


class LibvirtDriver(HypervisorDriver):
    # Backups copy disks here before they are chunked; it needs room for the largest VM
    # (raw images are sparse, so only the data actually written counts).
    scratch_dir = SCRATCH_DIR
    seed_dir = SEED_DIR
    nvram_dir = NVRAM_DIR
    run = staticmethod(_run)

    @staticmethod
    def clear_disks(devices: list[str]) -> None:
        from .disks import clear_disks

        clear_disks(devices)

    def __init__(self, uri: str = "qemu:///system") -> None:
        if libvirt is None:
            raise RuntimeError("libvirt-python is not installed: pip install 'ibhics[libvirt]'")
        self._conn = libvirt.open(uri)
        self._samples: dict[str, vmstats.Sample] = {}
        self._balloon_asked: set[str] = set()
        self._moves: dict[str, dict] = {}  # disk moves running: uuid -> step, percent

    def host_info(self) -> HostInfo:
        # model, memory, logical CPUs, MHz, NUMA nodes, sockets per node, cores per socket,
        # threads per core
        _model, memory_mb, cpus, _mhz, nodes, sockets, cores, threads = self._conn.getInfo()[:8]
        return HostInfo(
            hostname=self._conn.getHostname(),
            cpus=cpus,
            memory_mb=memory_mb,
            hypervisor=f"kvm (libvirt {self._conn.getLibVersion()})",
            sockets=nodes * sockets,
            cores=nodes * sockets * cores,
            threads=cpus,
        )

    def list_vms(self) -> list[VMInfo]:
        sizes = distributed.ReadSizes()
        return [self._info(dom, sizes) for dom in self._conn.listAllDomains()]

    def get_vm(self, uuid: str) -> VMInfo:
        return self._info(self._lookup(uuid), distributed.ReadSizes())

    def cache_guard_status(self) -> dict:
        from .cache_guard import status

        return status()

    def pci_inventory(self) -> dict:
        return pci.inventory(vms=self.list_vms())

    def _prepare_hostdevs(self, spec: VMSpec, own_uuid="") -> None:
        if spec.hostdevs:
            spec.validate()
            catalog = self.pci_inventory()
            spec.hostdevs = pci.expanded(spec.hostdevs, catalog)
            pci.check(spec.hostdevs, catalog, own_uuid)

    def hardware_capabilities(self) -> dict:
        import json

        caps = super().hardware_capabilities()
        caps["tpm"] = shutil.which("swtpm") is not None
        for folder in ("/usr/share/qemu/firmware", "/etc/qemu/firmware"):
            for descriptor in Path(folder).glob("*.json"):
                try:
                    data = json.loads(descriptor.read_text())
                    features = data.get("features", [])
                    mapping = data.get("mapping", {})
                    executable = mapping.get("executable", {}).get("filename", "")
                    template = mapping.get("nvram-template", {}).get("filename", "")
                    x86_q35 = any(
                        t.get("architecture") == "x86_64"
                        and any("q35" in m for m in t.get("machines", []))
                        for t in data.get("targets", [])
                    )
                    if (
                        x86_q35
                        and {"secure-boot", "enrolled-keys"} <= set(features)
                        and Path(executable).is_file()
                        and Path(template).is_file()
                    ):
                        caps["secure_boot"] = True
                except (OSError, ValueError, TypeError, AttributeError):
                    continue
        if any(
            (Path(folder) / "th").is_file()
            for folder in ("/usr/share/qemu/keymaps", "/usr/share/kvm/keymaps")
        ):
            caps["keymaps"].append("th")
        return caps

    @pci.serialized
    def create_vm(self, spec: VMSpec) -> VMInfo:
        spec.validate()
        self.validate_hardware(spec)
        self._prepare_hostdevs(spec)
        spec.linked_to = ""  # new disks are never overlays; only clone_vm makes those
        try:
            self._conn.lookupByName(spec.name)
        except libvirt.libvirtError:
            pass
        else:
            raise VMExists(f"VM named {spec.name!r} already exists")

        created = []
        defining = False
        try:
            for index, disk in enumerate(spec.disks):
                if disk.resource or disk.cluster_id:
                    raise InvalidState("New VMs cannot adopt existing distributed disks")
                if spec.distributed_disks and disk.pool == "virtualstorage":
                    provider = distributed.Provider()
                    vol = provider.create(disk.size_gb, spec.distributed_rf)
                    disk.resource, disk.cluster_id = vol.resource, provider.cluster_id
                    disk.backend = "block"
                    created.append(vol)
                else:
                    pool = self._pool(disk.pool)
                    disk.backend = _backend(pool)
                    created.append(pool.createXML(build_volume_xml(spec.name, index, disk), 0))
            defining = True
            dom = self._conn.defineXML(build_domain_xml(spec))
        except Exception as exc:
            resources = [vol.resource for vol in created if isinstance(vol, distributed.Volume)]
            if resources and defining:
                # A timed-out define may have succeeded. Retain all disks, including
                # legacy disks in mixed-provider VMs, until the domain is inspected.
                raise InvalidState(
                    f"VM definition uncertain; retained distributed disks {resources}: {exc}"
                ) from exc
            for vol in created:
                try:
                    vol.delete(0)
                except Exception as cleanup:
                    raise InvalidState(
                        f"VM create failed: {exc}; disk cleanup needs inspection: {cleanup}"
                    ) from exc
            raise
        if spec.autostart:
            dom.setAutostart(1)
        return self._info(dom)

    def insert_cdrom(self, uuid: str, iso: str | None) -> VMInfo:
        if iso and not Path(iso).is_file():
            raise ValueError(f"{iso} is not on node")
        dom = self._lookup(uuid)
        root = ET.fromstring(dom.XMLDesc(0))
        drive = root.find("./devices/disk[@device='cdrom']")
        new = cdrom_element(iso)
        if drive is not None:
            new.find("target").attrib.update(drive.find("target").attrib)
            flags = libvirt.VIR_DOMAIN_AFFECT_CONFIG
            if dom.isActive():
                flags |= libvirt.VIR_DOMAIN_AFFECT_LIVE
            dom.updateDeviceFlags(ET.tostring(new, encoding="unicode"), flags)
        elif dom.isActive():
            raise InvalidState("this VM has no CD drive; shut it down once to add one")
        else:  # VMs from before every VM had a drive
            root.find("devices").append(new)
            self._conn.defineXML(ET.tostring(root, encoding="unicode"))
        return self._info(self._lookup(uuid))

    @pci.serialized
    def update_vm(self, uuid: str, edit: VMEdit) -> VMInfo:
        dom = self._lookup(uuid)
        current = self._info(dom)
        new = edit.apply_to(current.spec)
        running = dom.isActive()
        self.validate_hardware(new, current.spec)
        if edit.hostdevs is not None:
            self._prepare_hostdevs(new, uuid)
        advanced_changed = any(getattr(new, k) != getattr(current.spec, k) for k in ADVANCED_FIELDS)
        if running and (
            advanced_changed or (new.cpu_sockets is not None and new.vcpus != current.spec.vcpus)
        ):
            raise InvalidState("shut down the VM before changing CPU topology or advanced hardware")
        root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
        name = root.findtext("name")

        description = root.find("description")
        if new.description:
            if description is None:
                description = ET.Element("description")
                root.insert(1, description)
            description.text = new.description
        elif description is not None:
            root.remove(description)
        meta = root.find(f"metadata/{{{META_NS}}}vm")
        if meta is None:
            metadata = root.find("metadata")
            if metadata is None:
                metadata = ET.SubElement(root, "metadata")
            meta = ET.SubElement(metadata, f"{{{META_NS}}}vm")
        os_label = meta.find(f"{{{META_NS}}}os")
        if os_label is None:
            os_label = ET.SubElement(meta, f"{{{META_NS}}}os")
        os_label.text = new.os_type
        cpu_mem_changed = (new.vcpus, new.memory_mb) != (
            current.spec.vcpus,
            current.spec.memory_mb,
        )
        hot_cpus = hot_mb = 0
        if running and hotplug_ready(root):
            # Grow a running VM at once; shrinking still waits for a restart.
            limit = int(root.findtext("vcpu"))
            if current.spec.vcpus < new.vcpus <= limit:
                hot_cpus = new.vcpus
            grow = new.memory_mb - current.spec.memory_mb
            dimms = len(root.findall("devices/memory[@model='dimm']"))
            if grow > 0 and grow % DIMM_MB == 0 and dimms < MEMORY_SLOTS:
                max_mb = _kib(root.find("maxMemory")) // 1024
                if new.memory_mb <= max_mb:
                    hot_mb = grow
        if (
            cpu_mem_changed and new.cpu_sockets is None and not hotplug_ready(root)
        ):  # room for next time
            make_hotplug_ready(root, new.vcpus, new.memory_mb)
        vcpu_el = root.find("vcpu")
        if hot_cpus or not running or new.vcpus < current.spec.vcpus or not hotplug_ready(root):
            if vcpu_el.get("current") is not None:
                vcpu_el.set("current", str(new.vcpus))
                if new.vcpus > int(vcpu_el.text):
                    vcpu_el.text = str(new.vcpus)
            else:
                vcpu_el.text = str(new.vcpus)
        if not hot_mb:  # an added DIMM brings its own size into the saved definition
            dimm_mb = sum(
                _kib(d.find("target/size")) // 1024
                for d in root.findall("devices/memory[@model='dimm']")
            )
            for tag in ("memory", "currentMemory"):
                el = root.find(tag)
                if el is not None:
                    el.set("unit", "KiB")
                    el.text = str(new.memory_mb * 1024)
            cell = root.find("cpu/numa/cell")
            if cell is not None:
                if not running:
                    # Offline the DIMMs fold back into the base memory.
                    for d in root.findall("devices/memory[@model='dimm']"):
                        root.find("devices").remove(d)
                    dimm_mb = 0
                cell.set("unit", "KiB")
                cell.set("memory", str(max(DIMM_MB, new.memory_mb - dimm_mb) * 1024))
        if edit.video is not None:
            for old in root.findall("devices/video"):
                root.find("devices").remove(old)
            root.find("devices").append(video_element(new.video))
        if edit.boot is not None:
            os_el = root.find("os")
            for boot in os_el.findall("boot"):
                os_el.remove(boot)
            for dev in new.boot:
                ET.SubElement(os_el, "boot", dev=dev)

        if advanced_changed or (new.cpu_sockets is not None and cpu_mem_changed):
            changed = tuple(
                k for k in ADVANCED_FIELDS if getattr(new, k) != getattr(current.spec, k)
            )
            if new.cpu_sockets is not None and cpu_mem_changed:
                changed += ("cpu_sockets", "cpu_cores")
            apply_hardware_xml(root, new, changed)
        devices = root.find("devices")
        attach, detach, update, resize, removed, created = [], [], [], [], [], []
        try:
            if edit.disks is not None:
                # A saved definition may have threads absent from the running VM.
                threads = disk_iothread_ids(root)
                if running:
                    threads &= disk_iothread_ids(ET.fromstring(dom.XMLDesc(0)))
                self._edit_disks(
                    root,
                    meta,
                    name,
                    current,
                    edit,
                    attach,
                    detach,
                    resize,
                    created,
                    iothread=min(threads, key=int) if threads else None,
                )
                removed = [(el, pool, vol) for el, pool, vol in detach if edit.delete_removed_disks]
                detach = [el for el, _pool, _vol in detach]
            if edit.nics is not None:
                self._edit_nics(devices, edit, attach, detach, update)
            self._conn.defineXML(ET.tostring(root, encoding="unicode"))
        except Exception as exc:
            resources = [vol.resource for vol in created if isinstance(vol, distributed.Volume)]
            if resources:
                raise InvalidState(
                    f"VM edit incomplete; retained distributed disks {resources}: {exc}"
                ) from exc
            for vol in created:
                vol.delete(0)
            raise

        if edit.hostdevs is not None:
            retained = {d.get("mdev_uuid") for d in new.hostdevs}
            # Ownership comes from the original definition, never client supplied fields.
            for el in root.findall(f"metadata/{{{META_NS}}}vm/{{{META_NS}}}mdev-owned"):
                if el.get("uuid") not in retained:
                    pci.remove_mdevs([Path("/sys/bus/mdev/devices") / el.get("uuid")])
        for vol, dev, size in resize:
            if isinstance(vol, distributed.Volume):
                vol.resize(size, 0)
            if running:
                dom.blockResize(dev, size, libvirt.VIR_DOMAIN_BLOCK_RESIZE_BYTES)
            elif not isinstance(vol, distributed.Volume):
                vol.resize(size, 0)
        if hot_cpus:
            dom.setVcpusFlags(hot_cpus, libvirt.VIR_DOMAIN_AFFECT_LIVE)
            try:  # bring them online inside the guest, if its agent runs
                dom.setVcpusFlags(hot_cpus, libvirt.VIR_DOMAIN_VCPU_GUEST)
            except libvirt.libvirtError:
                pass  # most Linux guests online new CPUs themselves
        if hot_mb:
            dimm = (
                "<memory model='dimm'><target>"
                f"<size unit='MiB'>{hot_mb}</size><node>0</node></target></memory>"
            )
            dom.attachDeviceFlags(
                dimm, libvirt.VIR_DOMAIN_AFFECT_LIVE | libvirt.VIR_DOMAIN_AFFECT_CONFIG
            )
        busy = set()
        if running:
            live = libvirt.VIR_DOMAIN_AFFECT_LIVE
            for el in detach:
                try:
                    dom.detachDeviceFlags(ET.tostring(el, encoding="unicode"), live)
                except libvirt.libvirtError:
                    busy.add(id(el))  # the guest holds it; gone after the next restart
            for el in attach:
                dom.attachDeviceFlags(ET.tostring(el, encoding="unicode"), live)
            for el in update:
                if el.tag == "interface":
                    _move_live_nic(dom, el, live)
                else:
                    dom.updateDeviceFlags(ET.tostring(el, encoding="unicode"), live)
        for el, _pool, volume in removed:
            if volume and id(el) not in busy:
                self._volume(el).delete(0)
        if edit.autostart is not None:
            dom.setAutostart(int(edit.autostart))
        return self._info(self._lookup(uuid))

    def _edit_disks(
        self, root, meta, name, current, edit, attach, detach, resize, created, iothread=None
    ):
        identities = distributed.disks_from_xml(root)
        if identities:
            provider = distributed.Provider()
            for resource, cluster_id in identities:
                provider.lookup(resource, cluster_id)
        devices = root.find("devices")
        disks = devices.findall("disk[@device='disk']")
        keep = {d.index for d in edit.disks if d.index is not None}
        for index, el in enumerate(disks):
            if index in keep:
                continue
            detach.append((el, *disk_source(root, el)))  # before its metadata goes
            devices.remove(el)
        for d in edit.disks:
            if d.index is not None and d.size_gb > current.spec.disks[d.index].size_gb:
                el = disks[d.index]
                if el.find("source/slices") is not None:
                    raise InvalidState(
                        "Resizing a migrated disk with a storage slice is not supported; "
                        "roll back the storage transfer before resizing"
                    )
                resize.append((self._volume(el), el.find("target").get("dev"), d.size_gb * GIB))
        # Metadata for removed disks goes; that for kept ones stays.
        gone = {el.find("target").get("dev") for el, _pool, _vol in detach}
        for entry in meta.findall(f"{{{META_NS}}}disk"):
            if entry.get("dev") in gone:
                meta.remove(entry)
        used = {t.get("dev") for t in devices.findall("disk/target")}
        for d in (d for d in edit.disks if d.index is None):
            use_distributed = d.distributed and d.pool == "virtualstorage"
            pool = None if use_distributed else self._pool(d.pool)
            bus = next(
                (t.get("bus") for t in devices.findall("disk[@device='disk']/target")), "virtio"
            )
            disk = DiskSpec(
                size_gb=d.size_gb,
                pool=d.pool,
                backend="block" if use_distributed else _backend(pool),
                bus="sata" if bus == "sata" else "virtio",
            )
            n = 0
            if use_distributed:
                provider = distributed.Provider()
                vol = provider.create(d.size_gb, d.distributed_rf)
                disk.resource, disk.cluster_id = vol.resource, provider.cluster_id
            else:
                while True:  # a volume name nobody uses yet
                    try:
                        pool.storageVolLookupByName(volume_name(name, n, disk))
                    except libvirt.libvirtError:
                        break
                    n += 1
                vol = pool.createXML(build_volume_xml(name, n, disk), 0)
            created.append(vol)
            pre, devs = ("vd", DISK_DEVS) if disk.bus == "virtio" else ("sd", DISK_DEVS[2:])
            dev = next(f"{pre}{c}" for c in devs if f"{pre}{c}" not in used)
            used.add(dev)
            el = disk_element(disk, volume_name(name, n, disk), dev, iothread=iothread)
            devices.append(el)
            ET.SubElement(
                meta,
                f"{{{META_NS}}}disk",
                dev=dev,
                pool=d.pool,
                volume=volume_name(name, n, disk),
                **(
                    {"resource": disk.resource, "cluster_id": disk.cluster_id}
                    if disk.resource
                    else {}
                ),
            )
            attach.append(el)

    @staticmethod
    def _edit_nics(devices, edit, attach, detach, update):
        wanted = {n.mac: n for n in edit.nics if n.mac}
        for el in devices.findall("interface"):
            mac = el.find("mac").get("address") if el.find("mac") is not None else None
            nic = wanted.get(mac)
            if nic is None:
                devices.remove(el)
                detach.append(el)
                continue
            source = el.find("source")
            if el.get("type") != "network" or source.get("network") != nic.network:
                el.set("type", "network")
                source.attrib.clear()
                source.set("network", nic.network)
                update.append(el)
        for nic in (n for n in edit.nics if not n.mac):
            # Our own MAC, so the saved and the live NIC are the same one.
            el = nic_element(NicSpec(network=nic.network, model=nic.model, mac=_random_mac()))
            devices.append(el)
            attach.append(el)

    @pci.serialized
    def start_vm(self, uuid: str) -> VMInfo:
        dom = self._lookup(uuid)
        if dom.isActive():
            try:
                paused = dom.state()[0] == libvirt.VIR_DOMAIN_PAUSED
            except (TypeError, AttributeError):
                paused = False
            if paused:
                self._guard_distributed_start(ET.fromstring(dom.XMLDesc(0)))
                dom.resume()
                return self._info(dom)
            raise InvalidState("VM is already running")
        root = ET.fromstring(dom.XMLDesc(0))
        self._guard_distributed_start(root)
        if template_facts(root)[0]:
            raise InvalidState(
                "this is a template, which does not run: deploy a VM from it, or convert it "
                "back to a VM first"
            )
        if recycled_at(root):
            raise InvalidState("this VM is in the recycle bin: restore it first")
        spec = None
        if (
            root.find("devices/hostdev") is not None
            or root.find(f"metadata/{{{META_NS}}}vm/{{{META_NS}}}hostdevs") is not None
        ):
            spec = _spec_from_xml(ET.tostring(root, encoding="unicode"))
            self._prepare_hostdevs(spec, uuid)
        owned = [
            el.get("uuid")
            for el in root.findall(f"metadata/{{{META_NS}}}vm/{{{META_NS}}}mdev-owned")
        ]
        created_mdevs = pci.create_mdevs(spec.hostdevs if spec else [], owned=owned)
        try:
            if spec and spec.hostdevs:
                apply_hardware_xml(root, spec, ("hostdevs",))
                for path in created_mdevs:
                    ET.SubElement(vm_meta(root), f"{{{META_NS}}}mdev-owned", uuid=path.name)
                dom = self._conn.defineXML(ET.tostring(root, encoding="unicode"))
            self._nvram_qcow2(dom)
            self._add_tablet(dom)
            self._enforce_disk_error_policy(dom)
            previous = self._normalize_disk_io(dom)
            try:
                dom.create()
            except libvirt.libvirtError:
                if previous is None:
                    raise
                # The tuned definition did not start: put the old one back and start that.
                log.warning("start with tuned disk I/O failed; restoring the previous definition")
                dom = self._conn.defineXML(previous)
                dom.create()
        except Exception:
            pci.remove_mdevs(created_mdevs)
            raise
        return self._info(dom)

    def _enforce_disk_error_policy(self, dom) -> None:
        if dom.isActive():
            raise InvalidState("Disk safety policy can only be applied while stopped")
        root = ET.fromstring(
            dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE | libvirt.VIR_DOMAIN_XML_SECURE)
        )
        if normalize_disk_error_policy(root):
            self._conn.defineXML(ET.tostring(root, encoding="unicode"))

    def _normalize_disk_io(self, dom) -> str | None:
        """Best effort persistent tuning, only while inactive; never edit live XML.
        Returns the previous definition when it changed, so a failed start can undo it."""
        if dom.isActive():
            return None
        try:
            previous = dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE | libvirt.VIR_DOMAIN_XML_SECURE)
            root = ET.fromstring(previous)
            if normalize_disk_io(root) and not dom.isActive():
                self._conn.defineXML(ET.tostring(root, encoding="unicode"))
                return previous
        except Exception as exc:
            log.warning("disk I/O tuning skipped; starting with existing definition: %s", exc)
        return None

    def _add_tablet(self, dom) -> None:
        """VMs made before 1.2 (and imported ones) get the USB tablet when they start."""
        root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
        devices = root.find("devices")
        if devices is None or devices.find("input[@type='tablet']") is not None:
            return
        ET.SubElement(devices, "input", type="tablet", bus="usb")
        self._conn.defineXML(ET.tostring(root, encoding="unicode"))

    def stop_vm(self, uuid: str, force: bool = False) -> VMInfo:
        dom = self._lookup(uuid)
        if not dom.isActive():
            raise InvalidState("VM is already stopped")
        if force:
            dom.destroy()
        else:
            # ACPI shutdown; the guest powers off on its own, so state may still read running.
            dom.shutdown()
        return self._info(dom)

    def restart_vm(self, uuid: str, force: bool = False) -> VMInfo:
        dom = self._lookup(uuid)
        if not dom.isActive():
            raise InvalidState("VM is not running")
        if self._info(dom).restart_needed:
            # A reboot stays in the same QEMU process, which keeps the old CPU, memory and
            # devices: power the VM off (cleanly unless forced) and start it again.
            if force:
                dom.destroy()
            else:
                self._power_off(dom, timeout=RESTART_TIMEOUT)
            return self.start_vm(uuid)
        if force:
            dom.reset(0)
        else:
            dom.reboot(0)
        return self._info(dom)

    @pci.serialized
    def delete_vm(self, uuid: str) -> None:
        dom = self._lookup(uuid)
        if dom.isActive():
            raise InvalidState("stop the VM before deleting it")
        self._refuse_if_linked(uuid, "deleting the template")
        root = ET.fromstring(dom.XMLDesc(0))
        identities = distributed.disks_from_xml(root)
        if identities:
            provider = distributed.Provider()
            for resource, cluster_id in identities:
                provider.lookup(resource, cluster_id)
                provider._unused(resource)
        self._remove_managed_mdevs(root)
        seed = Path(self.seed_dir) / f"{file_name(dom.name())}-seed.iso"
        seed.unlink(missing_ok=True)
        for disk in root.findall("./devices/disk[@device='disk']"):
            pool, volume = disk_source(root, disk)
            if volume:
                self._volume(disk).delete(0)
        # Internal snapshots live in the images just deleted; drop libvirt's record of them.
        dom.undefineFlags(
            libvirt.VIR_DOMAIN_UNDEFINE_NVRAM
            | libvirt.VIR_DOMAIN_UNDEFINE_SNAPSHOTS_METADATA
            | getattr(libvirt, "VIR_DOMAIN_UNDEFINE_CHECKPOINTS_METADATA", 0)
        )

    # Snapshots: internal qcow2 snapshots, with the memory of a running VM.

    def list_snapshots(self, uuid: str) -> list[SnapshotInfo]:
        dom = self._lookup(uuid)
        snaps = [_snapshot_info(s) for s in dom.listAllSnapshots(0)]
        return sorted(snaps, key=lambda s: s.created)

    def create_snapshot(
        self, uuid: str, name: str, description: str = "", restart: bool = False
    ) -> SnapshotInfo:
        self._distributed_unsupported(uuid, "snapshots")
        check_snapshot_name(name)
        dom = self._lookup(uuid)
        info = self._info(dom)
        root = ET.fromstring(dom.XMLDesc(0))
        backends = []
        for el in root.findall("./devices/disk[@device='disk']"):
            driver = el.find("driver")
            backends.append(
                "file" if driver is not None and driver.get("type") == "qcow2" else "block"
            )
        snapshot_allowed(info.spec, backends)
        if any(s.getName() == name for s in dom.listAllSnapshots(0)):
            raise InvalidState(f"{info.spec.name} already has a snapshot named {name!r}")
        if info.spec.firmware == Firmware.UEFI and not _nvram_is_qcow2(dom.XMLDesc(0)):
            # QEMU snapshots UEFI variables only in a qcow2 image; ours are converted while
            # the VM is off, so a running VM with raw variables needs one power cycle.
            if dom.isActive():
                if not restart:
                    raise InvalidState(
                        "this UEFI VM must power off once before its first snapshot (its UEFI "
                        "settings move to a format QEMU can snapshot); choose 'shut down and "
                        "start again' to do it now"
                    )
                self._power_off(dom)
                self._nvram_qcow2(dom)
                dom.create()
            else:
                self._nvram_qcow2(dom)
        xml = f"<domainsnapshot><name>{escape(name)}</name>"
        if description:
            xml += f"<description>{escape(description)}</description>"
        xml += "</domainsnapshot>"
        _drop_checkpoints(dom)
        return _snapshot_info(dom.snapshotCreateXML(xml, 0))

    def _power_off(self, dom, timeout: float = 300, poll: float = 2) -> None:
        """Shut the guest down cleanly (ACPI), waiting for it to power off."""
        dom.shutdown()
        deadline = time.monotonic() + timeout
        while dom.isActive():
            if time.monotonic() > deadline:
                raise InvalidState(
                    f"{dom.name()} did not shut down within {int(timeout)} s: shut it down "
                    "from inside the guest, then take the snapshot"
                )
            time.sleep(poll)

    def _nvram_qcow2(self, dom) -> bool:
        """Move a stopped UEFI VM's variables to a qcow2 image, so it can be snapshotted
        (raw pflash cannot). Firmware is pinned, as autoselection expects raw variables."""
        root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
        os_el = root.find("os")
        loader = os_el.find("loader") if os_el is not None else None
        nvram = os_el.find("nvram") if os_el is not None else None
        if loader is None or nvram is None or not (nvram.text or "").strip():
            return False  # never started: libvirt has not picked the firmware yet
        if nvram.get("format") == "qcow2":
            return True
        src = nvram.text.strip()
        if dom.isActive() or not Path(src).is_file() or not (loader.text or "").strip():
            return False
        dst = (src[:-3] if src.endswith(".fd") else src) + ".qcow2"
        self.run(["qemu-img", "convert", "-f", "raw", "-O", "qcow2", src, dst])
        os_el.attrib.pop("firmware", None)
        for el in os_el.findall("firmware"):
            os_el.remove(el)
        loader.set("format", loader.get("format", "raw"))
        for attr in ("template", "templateFormat"):
            nvram.attrib.pop(attr, None)
        nvram.set("format", "qcow2")
        nvram.text = dst
        try:
            self._conn.defineXML(ET.tostring(root, encoding="unicode"))
        except libvirt.libvirtError:
            Path(dst).unlink(missing_ok=True)
            raise
        Path(src).unlink(missing_ok=True)
        return True

    def _set_display_name(self, dom, name: str, live: bool) -> None:
        flags = libvirt.VIR_DOMAIN_AFFECT_CONFIG
        if live:
            flags |= libvirt.VIR_DOMAIN_AFFECT_LIVE
        element = ET.Element("name")
        element.text = name
        xml = metadata_payload(element) if name else None
        try:
            dom.setMetadata(libvirt.VIR_DOMAIN_METADATA_ELEMENT, xml, "ibhics-name", NAME_NS, flags)
        except libvirt.libvirtError:
            if name:
                raise

    def _reset_identity(self, disks: list[str]) -> None:
        """virt-sysprep on a new copy's disks: users and data stay. A disk without a Linux
        it recognises (an appliance, BSD) is left as it is."""
        cmd = ["virt-sysprep", "--quiet", "--operations", ",".join(RESET_OPERATIONS)]
        for disk in disks:
            cmd += ["-a", disk]
        # Debian and Ubuntu do not make new SSH host keys by themselves.
        cmd += ["--delete", "/var/lib/cloud/instance", "--delete", "/var/lib/cloud/instances"]
        cmd += ["--firstboot-command", "test -e /etc/ssh/ssh_host_ed25519_key || ssh-keygen -A;"
                " systemctl restart ssh sshd 2>/dev/null || true"]  # fmt: skip
        try:
            self.run(cmd)
        except FileNotFoundError:
            log.warning("identity not reset: virt-sysprep (guestfs-tools) is not installed")
        except RuntimeError as exc:
            if "no operating systems" in str(exc).lower():
                log.warning("identity not reset: %s", exc)
                return
            raise

    def distributed_transfer(self, uuid: str, action: str, rf: int = 2) -> dict:
        from .storage_transfer import Transfer

        return Transfer(self, uuid).run(action, rf)

    def distributed_transfer_status(self, uuid: str) -> dict:
        from .storage_transfer import Transfer

        return Transfer(self, uuid).status()

    def disk_move_progress(self, uuid: str) -> dict:
        return dict(self._moves.get(uuid, {}))

    def move_disks(self, uuid: str, moves: dict[int, str]) -> VMInfo:
        self._distributed_unsupported(uuid, "disk moves")
        clones = self.linked_clones(uuid)
        if clones:
            raise InvalidState(f"linked clones still use these disks: {', '.join(clones)}")
        dom = self._lookup(uuid)
        root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
        disks = root.findall("devices/disk[@device='disk']")
        plan = []
        for i, pool_name in sorted(moves.items()):
            if not 0 <= i < len(disks):
                raise ValueError(f"this VM has no disk {i + 1}")
            self._pool(pool_name)
            if disk_source(root, disks[i])[0] != pool_name:
                plan.append((i, disks[i].find("target").get("dev"), pool_name))
        if not plan:
            return self._info(dom)
        if dom.snapshotNum(0):
            raise InvalidState(
                "this VM has snapshots, which stay inside its disk files: delete them (or "
                "restore one and delete the rest) before moving its disks"
            )
        self._moves[uuid] = {"step": "Starting", "percent": 0.0}
        try:
            for n, (i, dev, pool_name) in enumerate(plan):

                def progress(pct: float, i=i, n=n, pool_name=pool_name) -> None:
                    self._moves[uuid] = {
                        "step": f"Disk {i + 1} → {pool_name}",
                        "percent": round((n + pct / 100) * 100 / len(plan), 1),
                    }

                progress(0)
                self._move_disk(dom, dev, pool_name, progress)
        finally:
            self._moves.pop(uuid, None)
        return self._info(self._lookup(uuid))

    def _move_disk(self, dom, dev: str, pool_name: str, progress) -> None:
        root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
        disk = next(d for d in root.findall("devices/disk[@device='disk']")
                    if d.find("target").get("dev") == dev)  # fmt: skip
        src = self._volume(disk)
        src_fmt = (disk.find("driver").get("type") if disk.find("driver") is not None else "") \
            or "raw"  # fmt: skip
        dest_pool = self._pool(pool_name)
        if not dest_pool.isActive():
            raise InvalidState(f"pool {pool_name} is offline")
        backend = _backend(dest_pool)
        name = src.name().removesuffix(".qcow2") + (".qcow2" if backend == "file" else "")
        if name in dest_pool.listVolumes():
            raise InvalidState(f"pool {pool_name} already has a volume named {name}")
        vol = ET.fromstring(build_volume_xml("x", 0, DiskSpec(size_gb=1, backend=backend)))
        vol.find("name").text = name
        cap = vol.find("capacity")
        cap.set("unit", "bytes")
        cap.text = str(src.info()[1])
        new = dest_pool.createXML(ET.tostring(vol, encoding="unicode"), 0)
        try:
            if dom.isActive():
                self._block_copy(dom, dev, new.path(), backend, progress)
            else:
                self._offline_copy(src.path(), src_fmt, new.path(), backend, progress)
        except BaseException:
            new.delete(0)
            raise
        # The definition: the disk now names the new volume (bus, boot order, address and
        # serial stay), and the metadata says which pool and volume it is.
        root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
        devices = root.find("devices")
        old = next(d for d in devices.findall("disk[@device='disk']")
                   if d.find("target").get("dev") == dev)  # fmt: skip
        bus = old.find("target").get("bus", "virtio")
        el = disk_element(DiskSpec(size_gb=1, backend=backend, pool=pool_name, bus=bus), name, dev)
        old_driver = old.find("driver")
        if old_driver is not None:
            for attr in ("cache", "io", "discard", "iothread"):
                if attr in old_driver.attrib:
                    el.find("driver").set(attr, old_driver.get(attr))
            for threads in old_driver.findall("iothreads"):
                el.find("driver").append(threads)
        for keep in ("boot", "address", "serial", "iotune"):
            for child in old.findall(keep):
                el.append(child)
        devices.insert(list(devices).index(old), el)
        devices.remove(old)
        for meta in root.findall(f"metadata/{{{META_NS}}}vm/{{{META_NS}}}disk"):
            if meta.get("dev") == dev:
                meta.set("pool", pool_name)
                meta.set("volume", name)
        self._conn.defineXML(ET.tostring(root, encoding="unicode"))
        vm_meta = root.find(f"metadata/{{{META_NS}}}vm")
        if dom.isActive() and vm_meta is not None:
            # The running domain keeps its own copy of the metadata, which VMInfo reads.
            dom.setMetadata(libvirt.VIR_DOMAIN_METADATA_ELEMENT,
                            metadata_payload(vm_meta), "ibhics", META_NS,
                            libvirt.VIR_DOMAIN_AFFECT_LIVE)  # fmt: skip
        src.delete(0)
        progress(100)

    @staticmethod
    def _offline_copy(src: str, src_fmt: str, dest: str, backend: str, progress) -> None:
        fmt = "qcow2" if backend == "file" else "raw"
        proc = subprocess.Popen(
            ["qemu-img", "convert", "-p", "-n", "-f", src_fmt, "-O", fmt, src, dest],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        )  # fmt: skip
        buf = b""
        deadline = time.monotonic() + 86400
        reported = -1.0
        try:
            while True:
                if time.monotonic() > deadline:
                    raise InvalidState("Disk conversion timed out")
                ready, _, _ = select.select([proc.stdout], [], [], 0.5)
                if ready:
                    chunk = os.read(proc.stdout.fileno(), 4096)
                    if not chunk:
                        break
                    buf = (buf + chunk)[-4000:]
                    for match in QEMU_IMG_PROGRESS.finditer(buf.decode(errors="replace")):
                        percent = float(match.group(1))
                        if percent > reported:
                            progress(percent)
                            reported = percent
                elif proc.poll() is not None:
                    break
            if proc.wait():
                raise InvalidState(
                    f"copying the disk failed: {buf.decode(errors='replace')[-400:]}"
                )
        except BaseException:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            raise
        finally:
            proc.stdout.close()

    def _block_copy(self, dom, dev: str, dest: str, backend: str, progress) -> None:
        if backend == "file":
            xml = f"<disk type='file'><source file={quoteattr(dest)}/><driver type='qcow2'/></disk>"
        else:
            xml = f"<disk type='block'><source dev={quoteattr(dest)}/><driver type='raw'/></disk>"
        dom.blockCopy(dev, xml, None, libvirt.VIR_DOMAIN_BLOCK_COPY_REUSE_EXT
                      | libvirt.VIR_DOMAIN_BLOCK_COPY_TRANSIENT_JOB)  # fmt: skip
        try:
            while True:
                info = dom.blockJobInfo(dev, 0)
                if not info:
                    raise InvalidState("the disk copy stopped: see the node's libvirt log")
                if info.get("end"):
                    progress(min(99.0, 100 * info["cur"] / info["end"]))
                if info.get("end") and info["cur"] == info["end"]:
                    try:  # both copies are in step: QEMU switches to the new one
                        dom.blockJobAbort(dev, libvirt.VIR_DOMAIN_BLOCK_JOB_ABORT_PIVOT)
                        return
                    except libvirt.libvirtError:
                        pass  # not ready yet
                time.sleep(BLOCK_COPY_POLL)
        except BaseException:
            try:
                dom.blockJobAbort(dev, 0)
            except libvirt.libvirtError:
                pass
            raise

    def switch_to_virtio(self, uuid: str) -> VMInfo:
        dom = self._lookup(uuid)
        root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
        sata = [
            d
            for d in root.findall("devices/disk[@device='disk']")
            if d.find("target") is not None and d.find("target").get("bus") == "sata"
        ]
        if not sata:
            raise InvalidState("this VM's disks are VirtIO already")
        was_running = bool(dom.isActive())
        if was_running:
            try:
                self._power_off(dom, timeout=RESTART_TIMEOUT)
            except InvalidState:
                dom.destroy()
        # 1. Once with a small VirtIO disk: Windows finds it and binds viostor (from the
        #    guest tools), which then loads at boot.
        pool = self._pool(disk_source(root, sata[0])[0] or "default")
        probe_disk = DiskSpec(size_gb=1, backend=_backend(pool))
        name = root.findtext("name")
        vol_xml = ET.fromstring(build_volume_xml(name, 99, probe_disk))
        vol_xml.find("name").text = f"{file_name(name)}-virtio-probe" + (
            ".qcow2" if probe_disk.backend == "file" else ""
        )
        probe = pool.createXML(ET.tostring(vol_xml, encoding="unicode"), 0)
        try:
            with_probe = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
            el = disk_element(probe_disk, probe.name(), "vdz")
            source = el.find("source")
            for k in list(source.attrib):
                del source.attrib[k]
            source.set("file" if probe_disk.backend == "file" else "dev", probe.path())
            if probe_disk.backend == "file":
                el.set("type", "file")
            else:
                el.set("type", "block")
            with_probe.find("devices").append(el)
            self._conn.defineXML(ET.tostring(with_probe, encoding="unicode"))
            dom = self._lookup(uuid)
            self.start_vm(uuid)
            self._wait_guest_agent(dom, timeout=900)
            time.sleep(PROBE_SETTLE)  # Plug and Play installs the driver for the new disk
            try:
                self._power_off(dom, timeout=RESTART_TIMEOUT)
            except InvalidState:
                dom.destroy()
        finally:
            # 2. Probe disk out, SATA disks onto VirtIO (vda, vdb, ...).
            root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
            devices = root.find("devices")
            for d in devices.findall("disk[@device='disk']"):
                if d.find("target") is not None and d.find("target").get("dev") == "vdz":
                    devices.remove(d)
            probe.delete(0)
        used = {d.find("target").get("dev") for d in devices.findall("disk[@device='disk']")}
        free = (f"vd{c}" for c in DISK_DEVS if f"vd{c}" not in used)
        meta = root.find(f"metadata/{{{META_NS}}}vm")
        for d in devices.findall("disk[@device='disk']"):
            target = d.find("target")
            if target.get("bus") != "sata":
                continue
            old, new = target.get("dev"), next(free)
            target.set("dev", new)
            target.set("bus", "virtio")
            address = d.find("address")
            if address is not None:
                d.remove(address)
            if meta is not None:
                for entry in meta.findall(f"{{{META_NS}}}disk"):
                    if entry.get("dev") == old:
                        entry.set("dev", new)
        self._conn.defineXML(ET.tostring(root, encoding="unicode"))
        if was_running:
            return self.start_vm(uuid)
        return self._info(self._lookup(uuid))

    def backup_boot_ready(self, uuid: str) -> bool:
        import libvirt_qemu

        try:
            libvirt_qemu.qemuAgentCommand(self._lookup(uuid), '{"execute":"guest-ping"}', 1, 0)
            return True
        except libvirt.libvirtError:
            return False

    def backup_screenshot(self, uuid: str) -> tuple[bytes, str]:
        stream = self._conn.newStream(0)
        try:
            mime = self._lookup(uuid).screenshot(stream, 0, 0)
            parts = []
            while block := stream.recv(65536):
                parts.append(block)
            stream.finish()
            return b"".join(parts), mime
        except BaseException:
            stream.abort()
            raise

    def _wait_guest_agent(self, dom, timeout: float) -> None:
        import libvirt_qemu

        deadline = time.monotonic() + timeout
        while True:
            try:
                libvirt_qemu.qemuAgentCommand(dom, '{"execute":"guest-ping"}', 5, 0)
                return
            except libvirt.libvirtError:
                if time.monotonic() > deadline:
                    raise InvalidState(
                        "Windows did not start its guest agent: install the guest tools in it "
                        "first (⋯ → Insert guest tools CD). Nothing was switched."
                    ) from None
                time.sleep(5)

    def sysprep_vm(self, uuid: str) -> None:
        dom = self._lookup(uuid)
        if not dom.isActive():
            raise InvalidState("start the VM (with its guest tools) to run sysprep")
        import libvirt_qemu

        command = {
            "execute": "guest-exec",
            "arguments": {
                "path": r"C:\Windows\System32\Sysprep\sysprep.exe",
                "arg": ["/generalize", "/oobe", "/shutdown", "/quiet"],
            },
        }
        try:
            libvirt_qemu.qemuAgentCommand(dom, json.dumps(command), 30, 0)
        except libvirt.libvirtError as exc:
            raise InvalidState(
                f"the guest agent did not answer ({exc}): install the guest tools in the VM, "
                "or run sysprep /generalize /oobe /shutdown there yourself"
            ) from None

    def rename_vm(self, uuid: str, name: str) -> VMInfo:
        if not VM_NAME_RE.match(name):
            raise ValueError("VM names use letters (Thai too), digits and '_.-'")
        dom = self._lookup(uuid)
        if dom.name() == name:
            return self._info(dom)
        try:
            self._conn.lookupByName(name)
        except libvirt.libvirtError:
            pass
        else:
            raise VMExists(f"VM named {name!r} already exists")
        if dom.isActive():
            # A running domain keeps its libvirt name; the new one shows everywhere until
            # the next rename while it is off, which renames the domain itself.
            self._set_display_name(dom, name, live=True)
            return self._info(dom)
        # libvirt renames only a domain without snapshots: keep their XML, drop only the
        # metadata, rename, then define them again under the new name.
        topo = getattr(libvirt, "VIR_DOMAIN_SNAPSHOT_LIST_TOPOLOGICAL", 0)
        snaps = dom.listAllSnapshots(topo)
        current = dom.snapshotCurrent(0).getName() if dom.hasCurrentSnapshot(0) else ""
        saved = [(s.getName(), s.getXMLDesc(0)) for s in snaps]
        for snap in reversed(snaps):
            snap.delete(libvirt.VIR_DOMAIN_SNAPSHOT_DELETE_METADATA_ONLY)
        renamed = False
        try:
            dom.rename(name, 0)
            renamed = True
            self._set_display_name(dom, "", live=False)
        finally:
            dom = self._lookup(uuid)
            for snap_name, xml in saved:
                root = ET.fromstring(xml)
                for tag in ("domain/name", "inactiveDomain/name"):
                    el = root.find(tag)
                    if el is not None and renamed:
                        el.text = name
                flags = libvirt.VIR_DOMAIN_SNAPSHOT_CREATE_REDEFINE
                if snap_name == current:
                    flags |= libvirt.VIR_DOMAIN_SNAPSHOT_CREATE_CURRENT
                dom.snapshotCreateXML(ET.tostring(root, encoding="unicode"), flags)
        return self._info(dom)

    def revert_snapshot(self, uuid: str, name: str) -> VMInfo:
        self._distributed_unsupported(uuid, "snapshots")
        dom = self._lookup(uuid)
        if template_facts(ET.fromstring(dom.XMLDesc(0)))[0]:
            raise InvalidState("a template's snapshots cannot be reverted to")
        snapshot = self._snapshot(dom, name)
        _drop_checkpoints(dom)
        dom.revertToSnapshot(snapshot, 0)
        return self._info(dom)

    def delete_snapshot(self, uuid: str, name: str) -> None:
        self._distributed_unsupported(uuid, "snapshots")
        dom = self._lookup(uuid)
        snapshot = self._snapshot(dom, name)
        _drop_checkpoints(dom)
        snapshot.delete(0)

    @staticmethod
    def _snapshot(dom, name: str):
        try:
            return dom.snapshotLookupByName(name, 0)
        except libvirt.libvirtError:
            raise SnapshotNotFound(name) from None

    # Templates and deploying from them.

    def set_template(self, uuid: str, template: bool) -> VMInfo:
        dom = self._lookup(uuid)
        if template and dom.isActive():
            raise InvalidState("shut the VM down before converting it to a template")
        if not template:
            self._refuse_if_linked(uuid, "converting the template back to a VM")
        root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
        set_template_flag(vm_meta(root), template)
        self._conn.defineXML(ET.tostring(root, encoding="unicode"))
        dom = self._lookup(uuid)
        if template:
            dom.setAutostart(0)
        return self._info(dom)

    def set_recycled(self, uuid: str, at: str) -> VMInfo:
        dom = self._lookup(uuid)
        if at and dom.isActive():
            raise InvalidState("shut the VM down before deleting it")
        root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
        set_recycled_mark(vm_meta(root), at)
        self._conn.defineXML(ET.tostring(root, encoding="unicode"))
        dom = self._lookup(uuid)
        if at:
            dom.setAutostart(0)
        return self._info(dom)

    def linked_clones(self, uuid: str) -> list[str]:
        """Names of the VMs whose disks are overlays on this template's."""
        names = []
        for dom in self._conn.listAllDomains():
            try:
                if template_facts(ET.fromstring(dom.XMLDesc(0)))[1] == uuid:
                    names.append(dom.name())
            except libvirt.libvirtError:
                continue
        return sorted(names)

    def _refuse_if_linked(self, uuid: str, what: str) -> None:
        clones = self.linked_clones(uuid)
        if clones:
            raise InvalidState(
                f"linked clones are based on this template ({', '.join(clones)}); delete them "
                f"before {what}"
            )

    def clone_vm(self, uuid: str, clone: CloneSpec) -> VMInfo:
        clone.validate()
        self._distributed_unsupported(uuid, "cloning")
        try:
            self._conn.lookupByName(clone.name)
        except libvirt.libvirtError:
            pass
        else:
            raise VMExists(f"VM named {clone.name!r} already exists")
        src = self._lookup(uuid)
        if src.isActive():
            raise InvalidState("shut the VM down before cloning it, so its disks are consistent")
        source = self._info(src)
        if clone.linked and not source.spec.template:
            raise InvalidState("linked clones are made from templates: convert the VM first")
        spec = clone_spec(source.spec, clone, uuid)
        root = ET.fromstring(src.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
        new_uuid = str(uuidlib.uuid4())
        created, seed = [], None
        try:
            for index, (disk, el) in enumerate(
                zip(spec.disks, root.findall("./devices/disk[@device='disk']"), strict=True)
            ):
                base = self._volume(el)
                pool = self._pool(disk.pool)
                disk.backend = _backend(pool)
                if clone.linked:
                    driver = el.find("driver")
                    if disk.backend != "file" or (
                        driver is not None and driver.get("type") != "qcow2"
                    ):
                        raise InvalidState(
                            "linked clones need the template's disks in qcow2 (a folder, thin "
                            "disk or NFS pool); deploy a full clone instead"
                        )
                    xml = build_volume_xml(spec.name, index, disk, backing=base.path())
                    created.append(pool.createXML(xml, 0))
                    continue
                vol = pool.createXML(build_volume_xml(spec.name, index, disk), 0)
                created.append(vol)
                driver = el.find("driver")
                src_fmt = driver.get("type", "qcow2") if driver is not None else "qcow2"
                dst_fmt = "raw" if disk.backend == "block" else "qcow2"
                if src_fmt == dst_fmt == "qcow2" and try_reflink(
                    base.path(), vol.path(), int(disk.size_gb * 1024**3)
                ):
                    logging.getLogger(__name__).info("Full clone %s used reflink", clone.name)
                    continue
                self.run(
                    ["qemu-img", "convert", "-n", "-f", src_fmt, "-O", dst_fmt]
                    + [base.path(), vol.path()]
                )
            if clone.reset_identity and "windows" not in spec.os_type.lower():
                self._reset_identity([vol.path() for vol in created])
            if clone.customization:
                seed = Path(self.seed_dir) / f"{file_name(spec.name)}-seed.iso"
                files = customize.seed_files(clone.customization, spec.name, new_uuid)
                customize.build_iso(files, seed, run=self.run)
                spec.iso = str(seed)
            dom = self._conn.defineXML(build_domain_xml(spec, new_uuid))
        except Exception:
            for vol in created:
                vol.delete(0)
            if seed:
                seed.unlink(missing_ok=True)
            raise
        return self._info(dom)

    def list_pools(self) -> list[PoolInfo]:
        pools = self._conn.listAllStoragePools()
        sessions = {}
        for pool in pools:
            if _pool_kind(pool) == "iscsi":
                root = ET.fromstring(pool.XMLDesc(0))
                host = root.find("source/host")
                device = root.find("source/device")
                sessions[pool.name()] = (
                    f"{host.get('name')}:{host.get('port', '3260')} {device.get('path')}"
                )
        result = []
        for pool in pools:
            described = describe_pool_xml(pool.XMLDesc(0), sessions)
            if described is None:
                continue
            kind, source = described
            _state, capacity, allocation, available = pool.info()
            vg = hybrid.vg_of(source) if kind == PoolType.DISK else None
            result.append(
                PoolInfo(
                    name=pool.name(),
                    type=kind,
                    active=bool(pool.isActive()),
                    capacity_gb=round(capacity / GIB, 1),
                    allocation_gb=round(allocation / GIB, 1),
                    available_gb=round(available / GIB, 1),
                    source=source,
                    hybrid=vg is not None,
                    cache=hybrid.stats(self.lvm, vg) if vg else None,
                )
            )
        return result

    lvm = staticmethod(hybrid.run_lvm)

    def pool_cache(
        self,
        name: str,
        action: str,
        devices: list[str] | None = None,
        mode: str = "writethrough",
        size_gb: int | None = None,
    ) -> PoolInfo:
        described = describe_pool_xml(self._pool(name).XMLDesc(0), {})
        vg = hybrid.vg_of(described[1]) if described else None
        if not vg:
            raise InvalidState(
                f"{name} is not a hybrid pool: an SSD cache needs a pool made as Hybrid. "
                "Move its VMs to another pool, remove it and add it again as Hybrid."
            )
        if action == "add":
            if not devices:
                raise ValueError("pick the SSDs for the cache")
            if mode == "writeback":
                from .cache_guard import require_writeback_redundancy

                require_writeback_redundancy(self.lvm, devices)
            self.clear_disks(devices)
            hybrid.add_cache(self.lvm, vg, devices, mode, size_gb)
        elif action == "remove":
            hybrid.remove_cache(self.lvm, vg)
        elif action == "mode":
            hybrid.set_mode(self.lvm, vg, mode)
        else:
            raise ValueError("action is add, remove or mode")
        return next(p for p in self.list_pools() if p.name == name)

    def create_pool(self, spec: PoolSpec) -> PoolInfo:
        spec.validate()
        if spec.name in self._pool_names() or iscsi_session_name(spec.name) in self._pool_names():
            raise InvalidState(f"a pool named {spec.name!r} already exists")

        made_vg = None
        if spec.type == PoolType.DISK and spec.cache_devices:
            # Hybrid: HDDs + SSD cache in a volume group of its own; XFS goes on its data
            # volume below, as on a plain thin pool's disk.
            data, cache = spec.all_devices(), list(spec.cache_devices)
            if spec.cache_mode == "writeback":
                from .cache_guard import require_writeback_redundancy

                require_writeback_redundancy(self.lvm, cache)
            self.clear_disks([*data, *cache])
            made_vg = hybrid.vg_name(spec.name)
            try:
                device = hybrid.build(self.lvm, spec.name, data, cache, spec.cache_mode,
                                      spec.cache_gb)  # fmt: skip
            except Exception:
                try:
                    hybrid.destroy(self.lvm, made_vg)
                except RuntimeError:
                    pass
                raise
            spec = replace(spec, device=device, devices=None, cache_devices=None)
        elif spec.type == PoolType.LVM:
            # libvirt finds the volume group by the device name pvs reports (/dev/sda), so a
            # /dev/disk/by-id link would make the pool fail to start after vgcreate.
            # (/dev/mapper names are what pvs reports for multipath, so they stay.)
            devices = [
                os.path.realpath(d) if d.startswith("/dev/disk/") else d for d in spec.all_devices()
            ]
            spec = replace(spec, device=devices[0], devices=devices)
        if spec.type == PoolType.DISK and not made_vg:
            # The pool mounts its disk on every start, so it must not follow /dev/sdX letters.
            spec = replace(spec, device=stable_device(spec.all_devices()[0]), devices=None)
        if spec.type in (PoolType.LVM, PoolType.DISK) and not made_vg:
            # Old partitions, another system's LVM or a Ceph OSD would make the build fail;
            # the caller confirmed the erase, so clear them first.
            self.clear_disks(spec.all_devices())
        session = None
        try:
            if spec.type == PoolType.ISCSI:
                session = self._start(
                    self._conn.storagePoolDefineXML(build_iscsi_session_xml(spec))
                )
                device = _lun_path(session, spec.lun)
                xml = build_lvm_pool_xml(spec.name, device)
            else:
                xml = build_pool_xml(spec)
            pool = self._conn.storagePoolDefineXML(xml)
            built = False
            try:
                # dir/netfs: create the directory. logical: pvcreate + vgcreate (erases the device).
                # fs: mkfs.xfs over whatever is on the disk, which the caller confirmed.
                flags = (
                    libvirt.VIR_STORAGE_POOL_BUILD_OVERWRITE if spec.type == PoolType.DISK else 0
                )
                pool.build(flags)
                built = True
                self._start(pool)
            except Exception:
                root = ET.fromstring(pool.XMLDesc(0))
                _undefine(pool)
                if built and root.get("type") == "logical":
                    # Do not leave a volume group behind that blocks the next try.
                    vg = root.findtext("source/name")
                    devices = [d.get("path") for d in root.findall("source/device")]
                    for cmd in (["vgremove", "-f", vg], ["pvremove", "-ff", "-y", *devices]):
                        try:
                            self.run(cmd)
                        except RuntimeError:
                            pass
                raise
        except Exception:
            if session is not None:
                _undefine(session)
            if made_vg:
                try:
                    hybrid.destroy(self.lvm, made_vg)
                except RuntimeError:
                    pass
            raise
        if spec.type == PoolType.DIR and spec.path:
            allow_qemu_path(spec.path)
        return next(p for p in self.list_pools() if p.name == spec.name)

    def list_networks(self) -> list[NetworkInfo]:
        nets = []
        for net in self._conn.listAllNetworks():
            bridge = ET.fromstring(net.XMLDesc(0)).find("bridge")
            name = bridge.get("name", "") if bridge is not None else ""
            nets.append(
                NetworkInfo(net.name(), name, vlan=vlan_of(name), active=bool(net.isActive()))
            )
        return sorted(nets, key=lambda n: (n.vlan or 0, n.name))

    def create_network(self, spec: NetworkSpec) -> NetworkInfo:
        spec.validate()
        for net in self.list_networks():
            if net.name == spec.name:
                raise InvalidState(f"a network named {spec.name!r} already exists")
            if net.vlan == spec.vlan:
                raise InvalidState(f"VLAN {spec.vlan} already has network {net.name!r}")
        bridge = vlan_bridge(spec.vlan)
        path = Path(vlan_iface_file(spec.vlan))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_vlan_iface(spec.vlan))
        try:
            self.run(["ifup", bridge])
            net = self._conn.networkDefineXML(build_network_xml(spec.name, bridge))
            net.setAutostart(1)
            net.create()
        except Exception:
            self._drop_vlan(spec.vlan)
            raise
        return NetworkInfo(spec.name, bridge, vlan=spec.vlan)

    def retag_network(self, name: str, vlan: int) -> NetworkInfo:
        from .network_changes import change_network

        return change_network(self, name, vlan=vlan)

    def rename_network(self, name: str, new_name: str) -> NetworkInfo:
        from .network_changes import change_network

        return change_network(self, name, new_name=new_name)

    def delete_network(self, name: str) -> None:
        if name == "default":
            raise InvalidState("the default network is the LAN itself and stays")
        for dom in self._conn.listAllDomains():
            root = ET.fromstring(dom.XMLDesc(0))
            if root.find(f"./devices/interface/source[@network='{name}']") is not None:
                raise InvalidState(f"VM {dom.name()!r} is still on network {name!r}")
        try:
            net = self._conn.networkLookupByName(name)
        except libvirt.libvirtError:
            raise InvalidState(f"no network named {name!r}") from None
        bridge = ET.fromstring(net.XMLDesc(0)).find("bridge").get("name", "")
        vlan = vlan_of(bridge)
        if net.isActive():
            net.destroy()
        net.undefine()
        # A rename can leave an old definition on the same bridge. Its tombstone
        # removes the definition, never the bridge that the new name still uses.
        if vlan is not None and not any(n.bridge == bridge for n in self.list_networks()):
            ports = Path("/sys/class/net") / bridge / "brif"
            if not ports.is_dir() or all(p.name == f"br0.{vlan}" for p in ports.iterdir()):
                self._drop_vlan(vlan)

    def _bridges(self) -> dict[str, str]:
        return {n.name: n.bridge for n in self.list_networks()}

    def apply_edge(self, config: dict, router: bool) -> None:
        cfg = edge.EdgeConfig.from_dict(config)
        bridges = self._bridges()
        cfg.validate(set(bridges))
        edge.apply(cfg, bridges, self.run, router)
        state = Path(edge.EDGE_STATE)
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps({"config": cfg.to_dict(), "router": router}))

    def refresh_network_firewall(self) -> None:
        """Rebind rules after retag without flushing addresses on unrelated bridges."""
        state = Path(edge.EDGE_STATE)
        if not state.is_file():
            return
        data = json.loads(state.read_text())
        cfg = edge.EdgeConfig.from_dict(data["config"])
        if cfg.routers:
            # Legacy routed networks also need their gateway/DHCP moved.
            self.restore_edge()
            return
        bridges = self._bridges()
        cfg.validate(set(bridges))
        rules = Path("/etc/ibhics/edge.nft")
        rules.parent.mkdir(parents=True, exist_ok=True)
        rules.write_text(edge.render_nft(cfg, bridges, "br0", router=False))
        self.run(["nft", "-f", str(rules)])

    def restore_edge(self) -> None:
        """Put the router and firewall back after a reboot, from the last config."""
        state = Path(edge.EDGE_STATE)
        if state.is_file():
            data = json.loads(state.read_text())
            self.apply_edge(data["config"], data["router"])

    def run_command(self, line: str) -> tuple[int, str]:
        def run(cmd: list[str]) -> tuple[int, str]:
            try:
                done = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=terminal.TIMEOUT,
                    stdin=subprocess.DEVNULL,
                )
            except subprocess.TimeoutExpired as exc:
                out = (
                    (exc.stdout or b"").decode(errors="replace")
                    if isinstance(exc.stdout, bytes)
                    else (exc.stdout or "")
                )
                return 124, f"{out}\n{cmd[0]}: stopped after {terminal.TIMEOUT} s".strip()
            except FileNotFoundError:
                return 127, f"{cmd[0]}: not installed on this node"
            return done.returncode, (done.stdout + done.stderr).rstrip()

        return terminal.run_line(line, run)

    def net_test(self, kind: str, target: str, network: str = "") -> tuple[bool, str]:
        def run(cmd: list[str]) -> tuple[int, str]:
            try:
                done = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            except subprocess.TimeoutExpired:
                return 1, f"{cmd[0]}: no answer within 60 s"
            return done.returncode, (done.stdout + done.stderr).strip()

        source = self._bridges().get(network, "") if network else ""
        return edge.net_test(kind, target, run, source)

    def _drop_vlan(self, vlan: int) -> None:
        try:
            self.run(["ifdown", vlan_bridge(vlan)])
        except RuntimeError:
            pass
        Path(vlan_iface_file(vlan)).unlink(missing_ok=True)

    def containers(self):
        from .containers import LxcContainers

        def run(cmd: list[str]) -> tuple[int, str]:
            try:
                done = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=3600, stdin=subprocess.DEVNULL
                )
            except subprocess.TimeoutExpired:
                return 124, f"{cmd[0]}: no answer within an hour"
            except FileNotFoundError:
                return 127, f"{cmd[0]}: not installed on this node (package lxc)"
            return done.returncode, done.stdout + done.stderr

        def bridge(network: str) -> str:
            bridges = self._bridges()
            if network not in bridges:
                raise InvalidState(f"no network named {network!r}")
            return bridges[network]

        return LxcContainers(
            self.pool_path, bridge, run, lambda: [p.name for p in self.list_pools()]
        )

    def host_system(self):
        from .host import LinuxHost

        if getattr(self, "_host", None) is None:
            self._host = LinuxHost(reattach=self.reattach_ports)
        return self._host

    def reattach_ports(self) -> None:
        """Puts running VMs' network ports back on their bridges. Taking a bridge down and
        up again (a change on the node's Network page) leaves them off it."""
        bridges = {}
        for net in self._conn.listAllNetworks():
            try:
                bridges[net.name()] = net.bridgeName()
            except libvirt.libvirtError:
                pass
        for dom in self._conn.listAllDomains(libvirt.VIR_CONNECT_LIST_DOMAINS_ACTIVE):
            root = ET.fromstring(dom.XMLDesc(0))
            for iface in root.findall("./devices/interface"):
                source, target = iface.find("source"), iface.find("target")
                if source is None or target is None or not target.get("dev"):
                    continue
                bridge = source.get("bridge") or bridges.get(source.get("network", ""))
                if not bridge:
                    continue
                try:
                    self.run(["ip", "link", "set", target.get("dev"), "master", bridge])
                except RuntimeError:
                    pass  # the bridge is not back (yet); the next change tries again

    def pool_path(self, name: str) -> str | None:
        try:
            pool = self._conn.storagePoolLookupByName(name)
        except libvirt.libvirtError:
            raise PoolNotFound(name) from None
        root = ET.fromstring(pool.XMLDesc(0))
        if root.get("type") not in ("dir", "netfs", "fs") or not pool.isActive():
            return None
        return root.findtext("target/path")

    def list_local_disks(self):
        from .disks import list_local_disks

        return list_local_disks()

    @contextmanager
    def scratch_space(self, pool: str, size_gb: int) -> Iterator[Path]:
        try:
            target = self._conn.storagePoolLookupByName(pool)
        except libvirt.libvirtError:
            raise PoolNotFound(pool) from None
        root = ET.fromstring(target.XMLDesc(0))
        pool_type = root.get("type")
        if pool_type in ("dir", "netfs", "fs"):
            location = root.findtext("target/path")
            if not location or not target.isActive():
                raise InvalidState(f"Storage pool {pool!r} is unavailable for migration scratch")
            directory = Path(location).resolve()
            if pool_type in ("netfs", "fs") and not directory.is_mount():
                raise InvalidState(f"Storage pool {pool!r} is not mounted at {directory}")
            self._check_migration_scratch(pool, directory, size_gb)
            base = directory / ".ibhics-scratch"
            if base.is_symlink():
                raise InvalidState(f"Storage pool {pool!r} migration scratch must not be a symlink")
            base.mkdir(exist_ok=True)
            self._check_migration_scratch(pool, base, size_gb)
            path = Path(tempfile.mkdtemp(dir=base))
            try:
                yield path
            finally:
                shutil.rmtree(path, ignore_errors=True)
            return
        if pool_type != "logical" or size_gb <= 0:
            raise InvalidState(f"Storage pool {pool!r} cannot provide migration scratch")
        # LVM pool: a temporary logical volume with a filesystem, removed afterwards.
        name = f"ibhics-scratch-{uuidlib.uuid4().hex[:8]}"
        vol = target.createXML(
            f"<volume><name>{name}</name><capacity unit='GiB'>{size_gb + 1}</capacity></volume>", 0
        )
        Path(self.scratch_dir).mkdir(parents=True, exist_ok=True)
        mount = Path(tempfile.mkdtemp(prefix=f"{pool}-", dir=self.scratch_dir))
        try:
            self.run(["mkfs.xfs", "-q", vol.path()])
            self.run(["mount", vol.path(), str(mount)])
            try:
                self._check_migration_scratch(pool, mount, size_gb)
                yield mount
            finally:
                self.run(["umount", str(mount)])
        finally:
            mount.rmdir()
            vol.delete(0)

    @staticmethod
    def _check_migration_scratch(pool: str, directory: Path, size_gb: int) -> None:
        if not directory.is_dir() or directory.stat().st_dev == Path("/").stat().st_dev:
            raise InvalidState(
                f"Storage pool {pool!r} scratch at {directory} "
                "is unavailable or on the root filesystem"
            )
        if shutil.disk_usage(directory).free < size_gb * 1024**3:
            raise InvalidState(
                f"Storage pool {pool!r} needs {size_gb} GiB of free migration scratch"
            )

    def delete_pool(self, name: str) -> None:
        pool = self._pool(name)
        for dom in self._conn.listAllDomains():
            root = ET.fromstring(dom.XMLDesc(0))
            disks = root.findall("./devices/disk[@device='disk']")
            if any(disk_source(root, d)[0] == name for d in disks):
                raise InvalidState(f"VM {dom.name()!r} still has disks in pool {name!r}")
        described = describe_pool_xml(pool.XMLDesc(0), {})
        vg = hybrid.vg_of(described[1]) if described else None
        _undefine(pool)
        if vg:  # a hybrid pool's volume group is its own: free its disks with it
            hybrid.destroy(self.lvm, vg)
        try:
            _undefine(self._conn.storagePoolLookupByName(iscsi_session_name(name)))
        except libvirt.libvirtError:
            pass

    def migrate_vm(
        self,
        uuid: str,
        dest_uri: str,
        copy_storage: bool = False,
        bandwidth_mib: int | None = None,
        data_address: str = "",
    ) -> None:
        dom = self._lookup(uuid)
        # Peer-to-peer: this node's libvirtd connects to the destination's itself, over TLS
        # or SSH as set up when the node joined. The destination keeps the definition and
        # this node forgets it, so the VM is never defined on two nodes at once.
        flags = (
            libvirt.VIR_MIGRATE_PEER2PEER
            | libvirt.VIR_MIGRATE_PERSIST_DEST
            | libvirt.VIR_MIGRATE_UNDEFINE_SOURCE
        )
        if dom.isActive():
            flags |= libvirt.VIR_MIGRATE_LIVE | libvirt.VIR_MIGRATE_AUTO_CONVERGE
            if dest_uri.startswith("qemu+tls://"):
                flags |= libvirt.VIR_MIGRATE_TLS
            if copy_storage:
                # libvirt creates same-named volumes in the same-named pools on the other side.
                flags |= libvirt.VIR_MIGRATE_NON_SHARED_DISK
        elif copy_storage:
            raise InvalidState("only a running VM can have its disks copied; start it first")
        else:
            flags |= libvirt.VIR_MIGRATE_OFFLINE
        root = ET.fromstring(dom.XMLDesc(0))
        disks = root.findall("./devices/disk[@device='disk']")
        identities = distributed.disks_from_xml(root)
        if identities and copy_storage:
            raise InvalidState("Distributed disks are shared; storage copying is unsupported")
        volumes = [self._volume(d) for d in disks] if copy_storage else []
        params = {}
        if flags & getattr(libvirt, "VIR_MIGRATE_TLS", 0):
            params[libvirt.VIR_MIGRATE_PARAM_TLS_DESTINATION] = urlparse(dest_uri).hostname
        if bandwidth_mib:
            params[libvirt.VIR_MIGRATE_PARAM_BANDWIDTH] = bandwidth_mib
        if data_address:
            # Memory and disk data over the destination's migration interface.
            params[libvirt.VIR_MIGRATE_PARAM_URI] = f"tcp://{data_address}"
            if copy_storage:
                params[libvirt.VIR_MIGRATE_PARAM_DISKS_URI] = f"tcp://{data_address}"
        precreated = []
        try:
            if copy_storage:
                precreated = self._precreate_block_disks(dest_uri, root, disks, volumes)
            hook = distributed.Provider().migration(identities) if identities else nullcontext()
            with hook:
                dom.migrateToURI3(dest_uri, params, flags)
        except libvirt.libvirtError as exc:
            for vol in precreated:
                try:
                    vol.delete(0)
                except libvirt.libvirtError:
                    pass
            raise MigrationFailed(str(exc)) from None
        for vol in volumes:  # the copies now live on the destination
            vol.delete(0)

    def _local_file_roots(self) -> tuple[Path, ...]:
        return (Path(self.nvram_dir), Path(self.seed_dir))

    def _stageable(self, path: str) -> Path | None:
        """`path` if it is a plain file name directly inside the NVRAM or seed folder."""
        p = Path(path)
        if not p.is_absolute() or p.name in ("", ".", "..") or p.name.startswith("."):
            return None
        return p if p.parent in self._local_file_roots() else None

    def _local_files_of(self, root) -> list[str]:
        paths = [(root.findtext("os/nvram") or "").strip()]
        for drive in root.findall("./devices/disk[@device='cdrom']/source"):
            paths.append(drive.get("file") or "")
        return [p for p in paths if p and self._stageable(p)]

    def _files_in_use(self) -> set[str]:
        used = set()
        for dom in self._conn.listAllDomains():
            try:
                xml = dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)
            except libvirt.libvirtError:
                continue
            used.update(self._local_files_of(ET.fromstring(xml)))
        return used

    def abort_migration(self, uuid: str) -> bool:
        try:
            self._lookup(uuid).abortJob()
        except libvirt.libvirtError:
            return False
        return True

    def _guard_distributed_start(self, root):
        identities = distributed.disks_from_xml(root)
        if identities:
            provider = distributed.Provider()
            for resource, cluster_id in identities:
                provider.attach(resource, cluster_id)
                provider.guard(resource, cluster_id)

    def _distributed_unsupported(self, uuid, operation):
        if distributed.disks_from_xml(self._lookup(uuid).XMLDesc(0)):
            raise InvalidState(f"Distributed disk {operation}: not supported yet")

    def prepare_distributed(self, definition: str) -> None:
        identities = distributed.disks_from_xml(definition)
        if identities:
            provider = distributed.Provider()
            for resource, cluster_id in identities:
                provider.attach(resource, cluster_id)

    def vm_definition(self, uuid: str) -> str:
        return self._lookup(uuid).XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)

    def refresh_pools(self, names: list[str]) -> None:
        for name in dict.fromkeys(names):
            try:
                pool = self._conn.storagePoolLookupByName(name)
                if pool.isActive():
                    pool.refresh(0)
            except libvirt.libvirtError:
                pass  # missing here: the migration or definition reports it

    def define_vm(self, definition: str) -> VMInfo:
        root = ET.fromstring(definition)
        self.refresh_pools([s.get("pool") for s in root.findall("./devices/disk/source[@pool]")])
        for drive in root.findall("./devices/disk[@device='cdrom']"):
            source = drive.find("source")
            if source is not None and source.get("file") and not Path(source.get("file")).exists():
                drive.remove(source)  # e.g. a seed CD left on the failed node: start without it
        uuid = root.findtext("uuid") or ""
        try:
            self._conn.lookupByUUIDString(uuid)
        except libvirt.libvirtError:
            pass
        else:
            raise VMExists(f"VM {root.findtext('name')!r} is already defined here")
        return self._info(self._conn.defineXML(ET.tostring(root, encoding="unicode")))

    def _remove_managed_mdevs(self, root) -> None:
        owned = {
            el.get("uuid")
            for el in root.findall(f"metadata/{{{META_NS}}}vm/{{{META_NS}}}mdev-owned")
        }
        devices = hostdevs_from_xml(root)
        pci.validate_hostdevs(devices)
        pci.remove_mdevs(
            [
                Path("/sys/bus/mdev/devices") / d["mdev_uuid"]
                for d in devices
                if d["kind"] == "mdev" and d["mdev_uuid"] in owned
            ]
        )

    @pci.serialized
    def forget_vm(self, uuid: str) -> None:
        dom = self._lookup(uuid)
        files = self._local_files_of(ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)))
        if dom.isActive():
            dom.destroy()
        self._remove_managed_mdevs(ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)))
        dom.undefineFlags(
            libvirt.VIR_DOMAIN_UNDEFINE_NVRAM
            | libvirt.VIR_DOMAIN_UNDEFINE_SNAPSHOTS_METADATA
            | getattr(libvirt, "VIR_DOMAIN_UNDEFINE_MANAGED_SAVE", 0)
            | getattr(libvirt, "VIR_DOMAIN_UNDEFINE_CHECKPOINTS_METADATA", 0)
        )
        self.remove_migration_files(files)

    def migration_files(self, uuid: str) -> dict[str, bytes]:
        root = ET.fromstring(self._lookup(uuid).XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
        files = {}
        for path in self._local_files_of(root):
            p = Path(path)
            if p.is_file() and not p.is_symlink():
                if p.stat().st_size > MIGRATION_FILE_LIMIT:
                    raise InvalidState(f"{p.name} is too large to send with the VM")
                files[path] = p.read_bytes()
        return files

    def stage_migration_files(self, files: dict[str, bytes]) -> list[str]:
        targets = {}
        for path, data in files.items():
            p = self._stageable(path)
            if p is None:
                raise ValueError(f"refusing to stage {path!r}: not an NVRAM or seed file")
            if len(data) > MIGRATION_FILE_LIMIT:
                raise ValueError(f"{p.name} is too large")
            targets[p] = data
        busy = self._files_in_use() & {str(p) for p in targets}
        if busy:
            raise InvalidState(f"another VM here already uses {', '.join(sorted(busy))}")
        written = []
        try:
            for p, data in targets.items():
                p.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".stage-")
                try:
                    with os.fdopen(fd, "wb") as out:
                        out.write(data)
                        out.flush()
                        os.fsync(out.fileno())
                    os.chmod(tmp, 0o600 if p.parent == Path(self.nvram_dir) else 0o644)
                    os.replace(tmp, p)
                except BaseException:
                    Path(tmp).unlink(missing_ok=True)
                    raise
                written.append(str(p))
        except BaseException:
            for path in written:
                Path(path).unlink(missing_ok=True)
            raise
        return written

    def remove_migration_files(self, paths: list[str]) -> list[str]:
        used = self._files_in_use()
        removed = []
        for path in paths:
            p = self._stageable(path)
            if p is None or str(p) in used or p.is_symlink() or not p.is_file():
                continue
            p.unlink()
            removed.append(str(p))
        return removed

    def _precreate_block_disks(self, dest_uri, root, disks, volumes) -> list:
        """libvirt creates the destination copy of a volume disk itself, but not of a
        block disk, so make those LVs on the destination first."""
        block = [(d, v) for d, v in zip(disks, volumes, strict=True) if d.get("type") == "block"]
        if not block:
            return []
        dest = libvirt.open(dest_uri)
        created = []
        try:
            for disk, vol in block:
                pool, name = disk_source(root, disk)
                capacity = vol.info()[1]
                xml = f"<volume><name>{escape(name)}</name><capacity>{capacity}</capacity></volume>"
                created.append(dest.storagePoolLookupByName(pool).createXML(xml, 0))
        except libvirt.libvirtError:
            for vol in created:
                vol.delete(0)
            raise
        return created

    def _raw_stats(self) -> list[tuple[str, dict]]:
        flags = (
            libvirt.VIR_DOMAIN_STATS_CPU_TOTAL
            | libvirt.VIR_DOMAIN_STATS_BALLOON
            | libvirt.VIR_DOMAIN_STATS_VCPU
            | libvirt.VIR_DOMAIN_STATS_INTERFACE
            | libvirt.VIR_DOMAIN_STATS_BLOCK
        )
        records = self._conn.getAllDomainStats(
            flags, libvirt.VIR_CONNECT_GET_ALL_DOMAINS_STATS_ACTIVE
        )
        result = []
        for dom, raw in records:
            uuid = dom.UUIDString()
            if "balloon.available" not in raw and uuid not in self._balloon_asked:
                # The balloon driver reports guest memory use only when asked to.
                self._balloon_asked.add(uuid)
                try:
                    dom.setMemoryStatsPeriod(5, libvirt.VIR_DOMAIN_AFFECT_LIVE)
                except libvirt.libvirtError:
                    pass
            result.append((uuid, raw))
        return result

    def list_vm_stats(self) -> dict[str, VMStats]:
        now = time.monotonic()
        raw = self._raw_stats()
        if any(uuid not in self._samples for uuid, _ in raw):
            # A rate needs two samples: take a first one for VMs seen for the first time.
            for uuid, r in raw:
                self._samples.setdefault(uuid, vmstats.sample(r, now))
            time.sleep(0.5)
            now = time.monotonic()
            raw = self._raw_stats()
        result = {}
        for uuid, r in raw:
            cur = vmstats.sample(r, now)
            result[uuid] = vmstats.rates(self._samples.get(uuid), cur)
            self._samples[uuid] = cur
        for gone in set(self._samples) - set(result):
            del self._samples[gone]
        return result

    def guest_info(self, uuid: str) -> GuestInfo:
        dom = self._lookup(uuid)
        if not dom.isActive():
            return GuestInfo()
        info = GuestInfo()
        try:
            data = dom.guestInfo(
                libvirt.VIR_DOMAIN_GUEST_INFO_OS | libvirt.VIR_DOMAIN_GUEST_INFO_HOSTNAME, 0
            )
            info.agent = True
            info.os_name = data.get("os.pretty-name") or data.get("os.name", "")
            info.os_version = data.get("os.version", "")
            info.kernel = data.get("os.kernel-release", "")
            info.hostname = data.get("hostname", "")
        except libvirt.libvirtError:
            pass  # no agent in the guest, or it isn't running yet
        if info.agent:
            try:
                fs = dom.guestInfo(libvirt.VIR_DOMAIN_GUEST_INFO_FILESYSTEM, 0)
                info.fs_used_gb, info.fs_total_gb = filesystem_usage(fs)
            except libvirt.libvirtError:
                pass
        sources = [libvirt.VIR_DOMAIN_INTERFACE_ADDRESSES_SRC_AGENT] if info.agent else []
        sources.append(libvirt.VIR_DOMAIN_INTERFACE_ADDRESSES_SRC_LEASE)
        for source in sources:
            try:
                ifaces = dom.interfaceAddresses(source, 0)
            except libvirt.libvirtError:
                continue
            info.interfaces = [
                GuestInterface(
                    name=name,
                    mac=data.get("hwaddr") or "",
                    ips=[f"{a['addr']}/{a['prefix']}" for a in data.get("addrs") or []],
                )
                for name, data in ifaces.items()
                if name != "lo"
            ]
            if info.interfaces:
                break
        return info

    def console_address(self, uuid: str) -> tuple[str, int]:
        dom = self._lookup(uuid)
        if not dom.isActive():
            raise InvalidState("start the VM to open its console")
        graphics = ET.fromstring(dom.XMLDesc(0)).find("./devices/graphics[@type='vnc']")
        port = int(graphics.get("port", "-1")) if graphics is not None else -1
        if port <= 0:
            raise InvalidState("the VM has no VNC display")
        return "127.0.0.1", port

    @contextmanager
    def export_disks(self, uuid: str) -> Iterator[list[Path]]:
        self._distributed_unsupported(uuid, "backup")
        dom = self._lookup(uuid)
        disks = ET.fromstring(dom.XMLDesc(0)).findall("./devices/disk[@device='disk']")
        base = self._backup_staging(disks)
        scratch = Path(tempfile.mkdtemp(prefix=f"backup-{uuid}-", dir=base))
        _qemu_may_write(scratch)
        try:
            images = [scratch / f"disk{i}.raw" for i in range(len(disks))]
            if dom.isActive():
                # Push-mode backup: QEMU copies a point-in-time view while the guest runs.
                self._push_backup(dom, disks, images)
            else:
                for disk, image in zip(disks, images, strict=True):
                    self.run(
                        ["qemu-img", "convert", "-O", "raw", self._disk_path(disk), str(image)]
                    )
            yield images
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    def abort_backup(self, uuid: str, backup_socket: str) -> bool:
        """Abort only a currently active backup, keeping the domain running."""
        dom = self._lookup(uuid)
        try:
            backup = ET.fromstring(dom.backupGetXMLDesc(0))
        except libvirt.libvirtError:
            return False
        server = backup.find("server")
        if server is None or server.get("socket") != backup_socket:
            return False  # never abort a backup owned by another operation
        try:
            dom.abortJob()
        except libvirt.libvirtError:
            return False  # it may have completed between inspection and abort
        return True

    def export_backup(self, uuid, parent=None):
        from .backup_cbt import capture

        self._distributed_unsupported(uuid, "backup")
        return capture(self, uuid, parent)

    def _backup_staging(self, disks) -> Path:
        """Where the backup copies of these disks can wait: beside them on their own pool
        when it is a folder, else the node's scratch folder; never somewhere too small.
        A copy that runs out of room makes QEMU pause the running guest."""
        need = sum(self._volume(d).info()[2] for d in disks)  # data actually allocated
        need = int(need * 1.1) + (1 << 30)
        places = []
        for disk in disks:
            source = disk.find("source")
            try:
                root = ET.fromstring(self._pool(source.get("pool")).XMLDesc(0))
            except Exception:  # not a pool volume, or a pool that cannot tell
                continue
            if root.get("type") in ("dir", "netfs", "fs"):
                places.append(Path(root.findtext("target/path")) / ".ibhics-scratch")
        places.append(Path(self.scratch_dir))
        free = []
        for place in dict.fromkeys(places):
            try:
                place.mkdir(parents=True, exist_ok=True)
                room = shutil.disk_usage(place).free
            except OSError:
                continue
            if room >= need:
                return place
            free.append(f"{place} has {room / GIB:.0f} GB free")
        raise InvalidState(
            f"not enough room to stage the backup ({need / GIB:.0f} GB needed; "
            + "; ".join(free)
            + "). Free space there first."
        )

    def import_disk(self, uuid: str, index: int, raw_image: Path) -> None:
        self._distributed_unsupported(uuid, "restore into existing disks")
        dom = self._lookup(uuid)
        if dom.isActive():
            raise InvalidState("stop the VM before overwriting its disks")
        disks = ET.fromstring(dom.XMLDesc(0)).findall("./devices/disk[@device='disk']")
        vol = self._volume(disks[index])
        if Path(raw_image).stat().st_size > vol.info()[1]:
            raise ValueError(f"image is larger than disk {index}")
        driver = disks[index].find("driver")
        fmt = driver.get("type", "qcow2") if driver is not None else "qcow2"
        self.run(["qemu-img", "convert", "-n", "-f", "raw", "-O", fmt, str(raw_image), vol.path()])

    def _push_backup(self, dom, disks, images: list[Path], poll: float = 1.0) -> None:
        entries = "".join(
            f"<disk name={quoteattr(d.find('target').get('dev'))} backup='yes' type='file'>"
            f"<target file={quoteattr(str(image))}/><driver type='raw'/></disk>"
            for d, image in zip(disks, images, strict=True)
        )
        xml = f"<domainbackup mode='push'><disks>{entries}</disks></domainbackup>"
        _retry_locked(lambda: dom.backupBegin(xml, None))
        while (
            _retry_locked(lambda: dom.jobStats(0)).get("type", libvirt.VIR_DOMAIN_JOB_NONE)
            != libvirt.VIR_DOMAIN_JOB_NONE
        ):
            time.sleep(poll)
        done = _retry_locked(lambda: dom.jobStats(libvirt.VIR_DOMAIN_JOB_STATS_COMPLETED))
        if done.get("type") != libvirt.VIR_DOMAIN_JOB_COMPLETED:
            raise RuntimeError(f"disk backup of {dom.name()} did not complete: {done}")

    def _volume(self, disk):
        source = disk.find("source")
        path = source.get("dev", "") if source is not None else ""
        if path.startswith("/dev/drbd/by-res/"):
            resource = path.removeprefix("/dev/drbd/by-res/").removesuffix("/0")
            provider = distributed.Provider()
            provider.lookup(resource)
            return distributed.Volume(provider, resource)
        if source is not None and source.get("volume"):
            return self._pool(source.get("pool")).storageVolLookupByName(source.get("volume"))
        # <source dev> (LVM) or <source file>: a disk moved or added by hand (virsh).
        path = (source.get("dev") or source.get("file")) if source is not None else None
        if path:
            try:
                return self._conn.storageVolLookupByPath(path)
            except libvirt.libvirtError:
                pass
        raise InvalidState("only disks in ibHiCS storage pools can be backed up")

    def _disk_path(self, disk) -> str:
        return self._volume(disk).path()

    def _pool(self, name: str):
        try:
            return self._conn.storagePoolLookupByName(name)
        except libvirt.libvirtError:
            raise PoolNotFound(name) from None

    def _pool_names(self) -> set[str]:
        return {p.name() for p in self._conn.listAllStoragePools()}

    @staticmethod
    def _start(pool):
        if not pool.isActive():
            pool.create(0)
        pool.setAutostart(1)
        return pool

    def _lookup(self, uuid: str):
        try:
            return self._conn.lookupByUUIDString(uuid)
        except libvirt.libvirtError:
            raise VMNotFound(uuid) from None

    def _pool_of_path(self, path: str | None) -> str:
        """The pool whose folder holds this file (a volume libvirt has not listed yet)."""
        if not path:
            return ""
        for pool in self._conn.listAllStoragePools():
            try:
                target = ET.fromstring(pool.XMLDesc(0)).findtext("target/path") or ""
            except libvirt.libvirtError:
                continue
            if target and path.startswith(target.rstrip("/") + "/"):
                return pool.name()
        return ""

    def _info(self, dom, sizes=None) -> VMInfo:
        state, _reason = dom.state()
        xml = dom.XMLDesc(0)
        spec = _spec_from_xml(xml)
        # The domain XML doesn't carry disk sizes; read them from the volumes.
        for disk, el in zip(
            spec.disks, ET.fromstring(xml).findall("./devices/disk[@device='disk']"), strict=True
        ):
            try:
                source = el.find("source")
                path = source.get("dev", "") if source is not None else ""
                if sizes is not None and path.startswith("/dev/drbd/by-res/"):
                    resource = path.removeprefix("/dev/drbd/by-res/").removesuffix("/0")
                    capacity = allocation = sizes.size(resource, disk.cluster_id)
                    vol = None
                else:
                    vol = self._volume(el)
                    _type, capacity, allocation = vol.info()
                # A hand-written block disk may omit its pool.
                if not disk.pool and vol is not None:
                    disk.pool = vol.storagePoolLookupByVolume().name()
            except (InvalidState, PoolNotFound, libvirt.libvirtError):
                # Not in a pool we know (a hand-written disk): ask QEMU/libvirt directly.
                source = el.find("source")
                path = source.get("dev") or source.get("file") if source is not None else None
                disk.pool = disk.pool or self._pool_of_path(path)
                try:
                    capacity, allocation, _physical = dom.blockInfo(path)
                except (TypeError, libvirt.libvirtError):
                    continue
            capacity = disk.virtual_size if disk.virtual_size is not None else capacity
            disk.size_gb = -(-capacity // GIB)
            disk.used_gb = round(allocation / GIB, 1)
        info = VMInfo(uuid=dom.UUIDString(), spec=spec, state=_state_from_libvirt(state))
        if info.state == VMState.PAUSED:
            info.pause_reason = (
                "storage_io"
                if _reason == getattr(libvirt, "VIR_DOMAIN_PAUSED_IOERROR", None)
                else "paused"
            )
        info.storage_error_protection = (
            "active" if disk_error_protected(ET.fromstring(xml)) else "not_configured"
        )
        try:
            spec.autostart = bool(dom.autostart())
            if info.state == VMState.RUNNING:
                saved = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
                info.restart_needed = _restart_key(saved) != _restart_key(ET.fromstring(xml))
                if info.storage_error_protection != "active" and disk_error_protected(saved):
                    info.storage_error_protection = "pending_restart"
        except libvirt.libvirtError:
            pass
        return info


def _retry_locked(call, tries: int = 10, wait: float = 15):
    """libvirt answers "cannot acquire state change lock" while QEMU is busy with another
    change of the VM (e.g. just after a snapshot with memory): wait and try again."""
    for attempt in range(tries):
        try:
            return call()
        except libvirt.libvirtError as exc:
            if "state change lock" not in str(exc) or attempt == tries - 1:
                raise
            time.sleep(wait)


def _nvram_is_qcow2(xml: str) -> bool:
    nvram = ET.fromstring(xml).find("os/nvram")
    return nvram is not None and nvram.get("format") == "qcow2"


def _snapshot_info(snap) -> SnapshotInfo:
    root = ET.fromstring(snap.getXMLDesc(0))
    created = int(root.findtext("creationTime", "0") or 0)
    try:
        parent = snap.getParent(0).getName()
    except libvirt.libvirtError:
        parent = ""
    state = root.findtext("state", "")
    return SnapshotInfo(
        name=snap.getName(),
        created=time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(created)),
        vm_state="running" if state in ("running", "paused") else "stopped",
        description=root.findtext("description", ""),
        parent=parent,
        current=bool(snap.isCurrent(0)),
    )


def stable_device(device: str, by_id: str = "/dev/disk/by-id") -> str:
    """A /dev/disk/by-id name for device, preferring the WWN; device itself if none."""
    if device.startswith("/dev/disk/"):
        return device
    real = os.path.realpath(device)
    try:
        names = sorted(os.listdir(by_id), key=lambda n: (not n.startswith("wwn-"), n))
    except OSError:
        return device
    for name in names:
        link = os.path.join(by_id, name)
        if "-part" not in name and os.path.realpath(link) == real:
            return link
    return device


def filesystem_usage(data: dict) -> tuple[float | None, float | None]:
    """Used and total GB over the guest's filesystems, from guestInfo's fs.N.* keys. A
    filesystem mounted twice (bind mounts, btrfs subvolumes) counts once."""
    seen, used, total = set(), 0, 0
    for i in range(int(data.get("fs.count", 0))):
        size = data.get(f"fs.{i}.total-bytes")
        if size is None:
            continue
        key = (data.get(f"fs.{i}.name"), size)
        if key in seen:
            continue
        seen.add(key)
        total += int(size)
        used += int(data.get(f"fs.{i}.used-bytes", 0))
    if not total:
        return None, None
    return round(used / GIB, 1), round(total / GIB, 1)


def _pool_kind(pool) -> str:
    return ET.fromstring(pool.XMLDesc(0)).get("type", "")


def _backend(pool) -> str:
    return "file" if _pool_kind(pool) in ("dir", "netfs", "fs") else "block"


def _random_mac() -> str:
    return "52:54:00:" + ":".join(f"{b:02x}" for b in os.urandom(3))


def _video_of(root) -> str:
    model = root.find("devices/video/model")
    kind = model.get("type", "virtio") if model is not None else "virtio"
    return kind if kind in VIDEO_MODELS else "virtio"


def _kib(el) -> int:
    """A libvirt size element in KiB, whatever its unit."""
    if el is None or not (el.text or "").strip():
        return 0
    unit = (el.get("unit") or "KiB").lower()
    scale = {
        "b": 1 / 1024,
        "bytes": 1 / 1024,
        "k": 1,
        "kib": 1,
        "kb": 1000 / 1024,
        "m": 1024,
        "mib": 1024,
        "mb": 1000**2 / 1024,
        "g": 1024**2,
        "gib": 1024**2,
        "gb": 1000**3 / 1024,
    }
    return int(float(el.text) * scale.get(unit, 1))


def _restart_key(root) -> tuple:
    memory = root.find("memory")
    vcpu = root.find("vcpu")
    return (
        (vcpu.get("current") or vcpu.text) if vcpu is not None else None,
        memory.text if memory is not None else None,
        [b.get("dev") for b in root.findall("os/boot")],
        _video_of(root),
        tuple(
            (d.get("error_policy"), d.get("rerror_policy"))
            for d in root.findall("devices/disk[@device='disk']/driver")
        ),
    )


def _drop_checkpoints(dom) -> None:
    """libvirt refuses internal snapshots while backup checkpoints (CBT) exist. Drop
    them: the next backup of the VM is then a full one instead of an incremental."""
    try:
        checkpoints = dom.listAllCheckpoints(0)
    except Exception:  # an older libvirt without checkpoints, or a stand-in in tests
        return
    for checkpoint in checkpoints:
        try:
            checkpoint.delete(0)
        except Exception:
            checkpoint.delete(getattr(libvirt, "VIR_DOMAIN_CHECKPOINT_DELETE_METADATA_ONLY", 0))


def _undefine(pool) -> None:
    if pool.isActive():
        pool.destroy()
    pool.undefine()


def _lun_path(session, lun: int) -> str:
    session.refresh(0)
    for vol in session.listAllVolumes():
        path = vol.path()
        if path.endswith(f"-lun-{lun}"):
            return path
    raise ValueError(f"LUN {lun} not found on the iSCSI target")


def disk_source(root, disk) -> tuple[str, str]:
    """(pool, volume) of a domain disk: from <source pool volume>, or for a block disk
    from the ibHiCS metadata kept beside it. Empty strings for disks outside any pool."""
    source = disk.find("source")
    if source is not None and source.get("volume"):
        return source.get("pool", ""), source.get("volume")
    target = disk.find("target")
    dev = target.get("dev") if target is not None else None
    metas = root.findall(f"metadata/{{{META_NS}}}vm/{{{META_NS}}}disk")
    for meta in metas:
        if meta.get("dev") == dev:
            return meta.get("pool", ""), meta.get("volume", "")
    # The domain was edited by hand (e.g. virsh: vda -> sdc) and the metadata kept the old
    # device name: match the volume by the file or device the disk points at instead.
    path = (source.get("dev") or source.get("file") or "") if source is not None else ""
    name = path.rsplit("/", 1)[-1]
    for meta in metas:
        if name and meta.get("volume") == name:
            return meta.get("pool", ""), meta.get("volume", "")
    return "", ""


def _current_topology(root) -> tuple[int | None, int | None]:
    topology = root.find("cpu/topology")
    vcpu = root.find("vcpu")
    if topology is None or vcpu is None:
        return None, None
    sockets = int(topology.get("sockets", "1"))
    cores = int(topology.get("cores", "1")) * int(topology.get("threads", "1"))
    # Existing domains may describe maximum capacity with fewer CPUs online. Keep
    # their XML intact on unrelated edits rather than inventing a current topology.
    current = int(vcpu.get("current") or vcpu.text or "1")
    return (sockets, cores) if sockets * cores == current else (None, None)


def _spec_from_xml(xml: str) -> VMSpec:
    root = ET.fromstring(xml)
    memory = root.find("memory")
    amount = int(memory.text)
    # libvirt reports KiB; XML we built ourselves (and haven't round-tripped) says MiB.
    memory_mb = amount if memory.get("unit") == "MiB" else amount // 1024
    disks = []
    for disk in root.findall("./devices/disk[@device='disk']"):
        driver = disk.find("driver")
        backend = "block" if driver is not None and driver.get("type") == "raw" else "file"
        dev = disk.find("target")
        entry = next(
            (
                e
                for e in root.findall(f"metadata/{{{META_NS}}}vm/{{{META_NS}}}disk")
                if dev is not None and e.get("dev") == dev.get("dev")
            ),
            None,
        )
        disks.append(
            DiskSpec(
                resource=entry.get("resource", "") if entry is not None else "",
                cluster_id=entry.get("cluster_id", "") if entry is not None else "",
                virtual_size=int(entry.get("virtual_size"))
                if entry is not None and entry.get("virtual_size") is not None
                else None,
                size_gb=0,  # capacity lives on the volume, not in the domain XML
                backend=backend,
                pool=disk_source(root, disk)[0],
                bus="sata"
                if (disk.find("target") is not None and disk.find("target").get("bus") == "sata")
                else "virtio",
            )
        )
    nics = [
        NicSpec(
            # A hand-made <interface type='bridge'> reports its bridge, e.g. br0.
            network=iface.find("source").get("network") or iface.find("source").get("bridge", ""),
            model=iface.find("model").get("type", "virtio")
            if iface.find("model") is not None
            else "",
            mac=iface.find("mac").get("address") if iface.find("mac") is not None else None,
        )
        for iface in root.findall("./devices/interface")
        if iface.get("type") in ("network", "bridge") and iface.find("source") is not None
    ]
    # The first drive is the one ISOs go into; a second one holds drivers (Windows).
    drives = [d.find("source") for d in root.findall("./devices/disk[@device='cdrom']")]
    cdrom = drives[0] if drives else None
    driver_cd = drives[1] if len(drives) > 1 else None
    template, linked_to = template_facts(root)
    os_el = root.find("os")
    uefi = os_el is not None and (os_el.get("firmware") == "efi" or os_el.find("nvram") is not None)
    firmware = Firmware.UEFI if uefi else Firmware.BIOS
    return VMSpec(
        hostdevs=hostdevs_from_xml(root),
        kvm_hidden=root.find("features/kvm/hidden[@state='on']") is not None,
        name=root.findtext(f"metadata/{{{NAME_NS}}}name") or root.findtext("name", ""),
        video=_video_of(root),
        secure_boot=root.find("os/firmware/feature[@name='secure-boot'][@enabled='yes']")
        is not None
        or (root.find("os/loader") is not None and root.find("os/loader").get("secure") == "yes"),
        tpm=root.find("devices/tpm/backend[@type='emulator'][@version='2.0']") is not None,
        cpu_sockets=_current_topology(root)[0],
        cpu_cores=_current_topology(root)[1],
        cpu_mode="host-passthrough"
        if root.find("cpu") is not None and root.find("cpu").get("mode") == "host-passthrough"
        else "default",
        mouse="tablet" if root.find("devices/input[@type='tablet']") is not None else "ps2",
        keymap=root.find("devices/graphics[@type='vnc']").get("keymap", "default")
        if root.find("devices/graphics[@type='vnc']") is not None
        else "default",
        boot_menu_seconds=int(root.find("os/bootmenu").get("timeout", "0")) // 1000
        if root.find("os/bootmenu") is not None
        else 0,
        restart_on_crash=root.findtext("on_crash", "restart") == "restart",
        ballooning=root.find("devices/memballoon") is not None
        and root.find("devices/memballoon").get("model") != "none",
        serial_port=root.find("devices/serial") is not None,
        usb_controller=root.find("devices/controller[@type='usb'][@model='qemu-xhci']") is not None,
        machine_type="q35"
        if root.find("os/type") is None or "q35" in root.find("os/type").get("machine", "q35")
        else "i440fx",
        vcpus=int(
            (root.find("vcpu").get("current") if root.find("vcpu") is not None else None)
            or root.findtext("vcpu", "1")
        ),
        memory_mb=memory_mb,
        firmware=firmware,
        disks=disks,
        nics=nics,
        iso=cdrom.get("file") if cdrom is not None else None,
        driver_iso=driver_cd.get("file") if driver_cd is not None else None,
        description=root.findtext("description", ""),
        os_type=root.findtext(f"metadata/{{{META_NS}}}vm/{{{META_NS}}}os", ""),
        boot=[b.get("dev") for b in root.findall("os/boot")] or None,
        template=template,
        linked_to=linked_to,
        recycled=recycled_at(root),
    )


def _move_live_nic(dom, el, live_flag) -> None:
    """Switch a running VM's NIC to another network, and check that it really moved.

    The saved definition's element carries more than the live device accepts for a
    change; a bare interface (MAC, network, model) is what libvirt applies live."""
    mac = el.find("mac").get("address")
    network = el.find("source").get("network")
    bare = ET.Element("interface", type="network")
    ET.SubElement(bare, "mac", address=mac)
    ET.SubElement(bare, "source", network=network)
    model = el.find("model")
    ET.SubElement(bare, "model", type=model.get("type") if model is not None else "virtio")
    dom.updateDeviceFlags(ET.tostring(bare, encoding="unicode"), live_flag)
    now = ET.fromstring(dom.XMLDesc(0))
    for iface in now.findall("devices/interface"):
        found = iface.find("mac")
        if found is not None and found.get("address") == mac:
            if iface.find("source").get("network") != network:
                raise InvalidState(
                    f"NIC {mac} is saved on {network} but the running VM did not move; "
                    "it moves at the next power off and on"
                )
            return
