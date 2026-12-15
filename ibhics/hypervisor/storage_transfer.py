"""Recoverable NFS to LINSTOR transfers. The journal lives beside the shared files.

Never infer that a failed pivot left the old disk active. Reconcile the live and
persistent sources before deleting any allocation, including after a process crash.
"""

from __future__ import annotations

import copy
import fcntl
import json
import math
import os
import subprocess
import time
import uuid as uuidlib
import xml.etree.ElementTree as ET
from pathlib import Path

from .base import InvalidState
from .distributed import Provider, ReplicasPending, valid_resource
from .domain_xml import META_NS, metadata_payload, source_matches, storage_slice

LEGACY = Path("/mnt/ibhics/virtualstorage")
JOURNALS = LEGACY / ".ibhics-migrations"
RETENTION = 7 * 86400
TIMEOUT = 86400


class Transfer:
    def __init__(self, driver, uuid, *, provider=None, root=None, clock=time.time):
        self.driver = driver
        self.uuid = str(uuidlib.UUID(uuid))
        self.provider = provider
        self.root = JOURNALS if root is None else root
        self.clock = clock
        self.path = self.root / (self.uuid + ".json")
        self.dom = driver._lookup(self.uuid)
        # Import lazily: this module's journal and XML helpers need no libvirt bindings.
        from . import libvirt_driver

        self.lv = libvirt_driver.libvirt

    def save(self, journal):
        temporary = self.path.with_suffix(".tmp")
        with temporary.open("w") as stream:
            os.chmod(temporary, 0o600)
            json.dump(journal, stream)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(self.path)
        fd = os.open(self.root, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def status(self):
        return json.loads(self.path.read_text()) if self.path.exists() else {}

    def run(self, action, rf=2):
        if action not in ("move", "rollback", "cleanup") or rf not in (2, 3):
            raise ValueError("Invalid distributed transfer action or replication factor")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.root / (self.uuid + ".lock")).open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise InvalidState("A storage transfer for this VM is already running") from None
            self.provider = self.provider or Provider()
            journal = self.status()
            if journal:
                if journal.get("uuid") != self.uuid:
                    raise InvalidState("Storage journal VM identity mismatch")
                for disk in journal["disks"]:
                    valid_resource(disk["resource"])
                    if disk["cluster_id"] != self.provider.cluster_id:
                        raise InvalidState("Storage journal cluster identity mismatch")
            self.preflight(journal)
            if action == "cleanup":
                return self.cleanup(journal)
            if action == "rollback":
                if not journal or journal["state"] == "cleaned":
                    raise InvalidState("No retained old copy is available for rollback")
                return self.rollback(journal)
            if journal and journal["state"] in ("done", "cleaned"):
                if not all(self.committed(d) for d in journal["disks"]):
                    raise InvalidState("Completed transfer identity changed; inspect the journal")
                return journal  # idempotent retry after an HTTP timeout
            if journal and journal["state"] != "rolled-back":
                # Restart recovery first restores any pivoted disks, then removes only
                # confirmed unreferenced allocations. A retry never copies stale NFS data.
                self.rollback(journal)
            journal = self.plan(rf)
            self.save(journal)
            try:
                for index, disk in enumerate(journal["disks"]):

                    def progress(percent, index=index, disk=disk):
                        self.driver._moves[self.uuid] = {
                            "step": f"Disk {disk['dev']} → distributed: {percent:.1f}%",
                            "percent": round(
                                (index + percent / 100) * 100 / len(journal["disks"]), 1
                            ),
                        }

                    progress(0)
                    # ID is durable before create, so an ambiguous allocation is recoverable.
                    self.provider.create(disk["size_gib"], rf, resource=disk["resource"])
                    disk["phase"] = "copying"
                    disk["copy_live"] = bool(self.dom.isActive())
                    self.save(journal)
                    destination = self.device(disk)
                    if disk["copy_live"]:
                        self.live_copy(disk, destination, "raw", progress, journal, forward=True)
                    else:
                        self.driver._offline_copy(
                            disk["source"], disk["format"], destination, "block", progress
                        )
                        self.wait_ready(disk, rf)
                        disk["phase"] = "pivoting"
                        self.save(journal)
                    self.definition(disk, forward=True)
                    disk["phase"] = "pivoted"
                    self.save(journal)
                    progress(100)
                if not all(self.committed(disk) for disk in journal["disks"]):
                    raise InvalidState("Cannot confirm all disk pivots; retain original files")
                for disk in journal["disks"]:
                    self.archive(disk)
                journal.update(state="done", completed=self.clock())
                self.save(journal)
                return journal
            except BaseException as exc:
                journal["error"] = str(exc)
                self.save(journal)
                try:
                    self.rollback(journal)
                except Exception as recovery:
                    raise InvalidState(
                        f"Transfer interrupted: {exc}; recovery pending; "
                        f"retain resources: {recovery}"
                    ) from exc
                raise
            finally:
                self.driver._moves.pop(self.uuid, None)

    def preflight(self, journal=None):
        if self.dom.snapshotNum(0):
            raise InvalidState(
                "VM has snapshots; remove snapshots before moving to distributed storage"
            )
        if self.dom.isActive():
            if self.dom.jobInfo()[0] != self.lv.VIR_DOMAIN_JOB_NONE:
                raise InvalidState("VM has an active backup or domain job")
            for disk in ET.fromstring(self.dom.XMLDesc(0)).findall("devices/disk[@device='disk']"):
                dev = disk.find("target").get("dev")
                if self.dom.blockJobInfo(dev, 0):
                    mirror = disk.find("mirror/source")
                    owned = next(
                        (
                            d
                            for d in (journal or {}).get("disks", [])
                            if d["dev"] == dev
                            and d["phase"] in ("copying", "pivoting", "rolling-back")
                        ),
                        None,
                    )
                    if (
                        owned is None
                        or mirror is None
                        or not (
                            mirror.get("dev") == self.device(owned)
                            or mirror.get("file") == owned["source"]
                        )
                    ):
                        raise InvalidState("VM has an active disk job; finish or recover it first")
        if self.driver.linked_clones(self.uuid):
            raise InvalidState("Linked clones still use these disks")

    def plan(self, rf):
        root = ET.fromstring(self.dom.XMLDesc(self.lv.VIR_DOMAIN_XML_INACTIVE))
        pool = ET.fromstring(self.driver._pool("virtualstorage").XMLDesc(0))
        if pool.get("type") != "netfs" or pool.find("source/format[@type='nfs']") is None:
            raise InvalidState("Legacy virtualstorage must be an NFS pool")
        if self.dom.hasManagedSaveImage(0):
            raise InvalidState("VM has a managed saved state; resume or remove it first")
        disks = []
        for entry in root.findall("devices/disk[@device='disk']"):
            dev = entry.find("target").get("dev")
            meta = root.find(f"metadata/{{{META_NS}}}vm/{{{META_NS}}}disk[@dev='{dev}']")
            if meta is None or meta.get("pool") != "virtualstorage" or meta.get("resource"):
                continue
            volume = self.driver._volume(entry)
            source = Path(volume.path())
            if (
                source.is_symlink()
                or not source.is_file()
                or not source.resolve().is_relative_to(LEGACY)
            ):
                raise InvalidState("Only regular legacy virtualstorage NFS disk files can be moved")
            if self.dom.isActive():
                live_root = ET.fromstring(self.dom.XMLDesc(0))
                live_disk = live_root.find(f"devices/disk/target[@dev='{dev}']/..")
                if (
                    live_disk is None
                    or Path(self.driver._volume(live_disk).path()).resolve() != source.resolve()
                    or live_disk.find("driver").get("type") != entry.find("driver").get("type")
                ):
                    raise InvalidState(
                        "Live and persistent disk definitions differ; apply changes first"
                    )
            fmt = entry.find("driver").get("type", "raw")
            if fmt not in ("qcow2", "raw"):
                raise InvalidState("Only qcow2 and raw legacy disks are supported")
            done = subprocess.run(
                ["qemu-img", "info", "--output=json", "-U", str(source)],
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            )
            info = json.loads(done.stdout)
            if info.get("backing-filename") or info.get("snapshots"):
                raise InvalidState(
                    "Disk has snapshots or a backing chain; flatten/remove them first"
                )
            size = info["virtual-size"]
            if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
                raise InvalidState("Disk virtual size is unknown")
            resource = "ibvm-" + uuidlib.uuid4().hex
            disks.append(
                dict(
                    dev=dev,
                    source=str(source),
                    format=fmt,
                    size_gib=math.ceil(size / 1024**3),
                    virtual_size=size,
                    resource=resource,
                    cluster_id=self.provider.cluster_id,
                    phase="planned",
                    old_xml=ET.tostring(entry, encoding="unicode"),
                    old_meta=dict(meta.attrib),
                    retained=str(source) + f".migrated-{time.time_ns()}",
                )
            )
        if not disks:
            raise InvalidState("VM has no eligible legacy virtualstorage disks")
        need = sum(d["size_gib"] for d in disks)
        available = self.provider.capacity(rf)["available_gib"]
        if (
            not isinstance(available, (float, int))
            or not math.isfinite(available)
            or available < need
        ):
            raise InvalidState(f"Insufficient distributed capacity for RF{rf}: need {need} GiB")
        # Check distinct-node physical free space too, not only thin logical capacity.
        rows = [
            r
            for r in self.provider.command("storage-pool", "list", machine=True)
            if r.get("storage_pool_name") == "ibhv-virtualstorage"
        ]
        nodes = {r["node_name"] for r in rows}
        if len(nodes) != len(rows):
            raise InvalidState("Duplicate distributed capacity telemetry")
        free = [r.get("free_capacity") for r in rows]
        if any(
            isinstance(v, bool) or not isinstance(v, (float, int)) or not math.isfinite(v) or v < 0
            for v in free
        ):
            raise InvalidState("Distributed physical free capacity is unknown")
        if sum(v / 1024**2 >= need for v in free) < rf:
            raise InvalidState(f"Insufficient free space on {rf} distinct RF placement nodes")
        return dict(uuid=self.uuid, state="moving", rf=rf, disks=disks, created=self.clock())

    @staticmethod
    def device(disk):
        return f"/dev/drbd/by-res/{disk['resource']}/0"

    def uses(self, disk):
        roots = [ET.fromstring(self.dom.XMLDesc(self.lv.VIR_DOMAIN_XML_INACTIVE))]
        if self.dom.isActive():
            roots.append(ET.fromstring(self.dom.XMLDesc(0)))
        return any(
            s.get("dev") == self.device(disk)
            for root in roots
            for s in root.findall("devices/disk[@device='disk']/source")
        )

    def committed(self, disk):
        for flags in (
            {self.lv.VIR_DOMAIN_XML_INACTIVE, 0}
            if self.dom.isActive()
            else {self.lv.VIR_DOMAIN_XML_INACTIVE}
        ):
            root = ET.fromstring(self.dom.XMLDesc(flags))
            entry = root.find(f"devices/disk/target[@dev='{disk['dev']}']/..")
            meta = root.find(f"metadata/{{{META_NS}}}vm/{{{META_NS}}}disk[@dev='{disk['dev']}']")
            if (
                entry is None
                or entry.find("source") is None
                or not source_matches(entry, self.device(disk), disk.get("virtual_size"))
                or meta is None
                or meta.get("resource") != disk["resource"]
                or meta.get("cluster_id") != disk["cluster_id"]
                or (
                    disk.get("virtual_size") is not None
                    and meta.get("virtual_size") != str(disk["virtual_size"])
                )
            ):
                return False
        return True

    def wait_ready(self, disk, rf):
        deadline = time.monotonic() + TIMEOUT
        while True:
            try:
                self.provider.ready(disk["resource"], rf)
                return
            except ReplicasPending:
                if time.monotonic() >= deadline:
                    raise InvalidState("Timed out waiting for all UpToDate replicas") from None
                time.sleep(0.5)

    def live_copy(self, disk, destination, fmt, progress, journal, *, forward):
        dev = disk["dev"]
        xml = ET.Element("disk", type="block" if forward else "file")
        source = ET.SubElement(xml, "source", **{"dev" if forward else "file": destination})
        if forward:
            storage_slice(source, disk.get("virtual_size"))
        ET.SubElement(xml, "driver", type=fmt)
        # No SHALLOW flag: copy the complete disk, including any backing content.
        flags = (
            self.lv.VIR_DOMAIN_BLOCK_COPY_REUSE_EXT | self.lv.VIR_DOMAIN_BLOCK_COPY_TRANSIENT_JOB
        )
        started = False
        try:
            disk["phase"] = "copying" if forward else "rolling-back"
            self.save(journal)
            started = True  # also abort an ambiguously acknowledged blockCopy
            reset_error = getattr(self.lv, "resetLastError", None)
            if reset_error is not None:
                reset_error()
            self.dom.blockCopy(dev, ET.tostring(xml, encoding="unicode"), None, flags)
            deadline = time.monotonic() + TIMEOUT
            while time.monotonic() < deadline:
                info = self.dom.blockJobInfo(dev, 0)
                if not info:
                    raise InvalidState(self.copy_error(dev))
                if info.get("end"):
                    progress(min(99, 100 * info["cur"] / info["end"]))
                if info.get("end") and info["cur"] == info["end"]:
                    if forward:
                        try:
                            self.provider.ready(disk["resource"], journal["rf"])
                        except ReplicasPending:
                            time.sleep(0.5)
                            continue
                    disk["phase"] = "pivoting" if forward else "rolling-back"
                    self.save(journal)
                    try:
                        self.dom.blockJobAbort(dev, self.lv.VIR_DOMAIN_BLOCK_JOB_ABORT_PIVOT)
                        return
                    except self.lv.libvirtError:
                        # QEMU may still be switching into its ready state.
                        if not self.dom.blockJobInfo(dev, 0):
                            raise
                time.sleep(0.5)
            raise InvalidState("Disk copy timed out")
        except BaseException:
            if started and self.dom.blockJobInfo(dev, 0):
                self.dom.blockJobAbort(dev, 0)
                if self.dom.blockJobInfo(dev, 0):
                    raise InvalidState(
                        "Disk job abort is not confirmed; retain both copies"
                    ) from None
            raise

    def copy_error(self, dev):
        # Capture the thread-local error before further libvirt calls overwrite it.
        details = []
        try:
            error = self.lv.getLastError()
            if error and error[2]:
                details.append(str(error[2]))
        except (AttributeError, self.lv.libvirtError):
            pass
        try:
            _, stats = self.dom.jobStats(getattr(self.lv, "VIR_DOMAIN_JOB_STATS_COMPLETED", 0))
            message = stats.get("error-message")
            if message:
                details.append(str(message))
        except (AttributeError, self.lv.libvirtError):
            pass
        reason = "; ".join(dict.fromkeys(details)) or "libvirt supplied no failure details"
        return f"Disk copy failed for {dev} before pivot: {reason}"

    def definition(self, disk, *, forward):
        root = ET.fromstring(self.dom.XMLDesc(self.lv.VIR_DOMAIN_XML_INACTIVE))
        devices = root.find("devices")
        entry = next(
            d
            for d in devices.findall("disk[@device='disk']")
            if d.find("target").get("dev") == disk["dev"]
        )
        replacement = copy.deepcopy(ET.fromstring(disk["old_xml"]))
        meta = root.find(f"metadata/{{{META_NS}}}vm/{{{META_NS}}}disk[@dev='{disk['dev']}']")
        meta.attrib.clear()
        meta.attrib.update(disk["old_meta"])
        if forward:
            replacement.set("type", "block")
            for source in replacement.findall("source") + replacement.findall("backingStore"):
                replacement.remove(source)
            source = ET.SubElement(replacement, "source", dev=self.device(disk))
            storage_slice(source, disk.get("virtual_size"))
            replacement.find("driver").set("type", "raw")
            meta.set("resource", disk["resource"])
            meta.set("cluster_id", disk["cluster_id"])
            meta.set("volume", disk["resource"])
            if disk.get("virtual_size") is not None:
                meta.set("virtual_size", str(disk["virtual_size"]))
        devices.insert(list(devices).index(entry), replacement)
        devices.remove(entry)
        self.driver._conn.defineXML(ET.tostring(root, encoding="unicode"))
        if self.dom.isActive():
            vm_meta = root.find(f"metadata/{{{META_NS}}}vm")
            self.dom.setMetadata(
                self.lv.VIR_DOMAIN_METADATA_ELEMENT,
                metadata_payload(vm_meta),
                "ibhics",
                META_NS,
                self.lv.VIR_DOMAIN_AFFECT_LIVE,
            )

    def archive(self, disk):
        source, retained = Path(disk["source"]), Path(disk["retained"])
        if retained.exists() and source.exists():
            raise InvalidState("Old-copy filename collision; retain both copies for inspection")
        if source.exists():
            source.rename(retained)
        elif not retained.exists():
            raise InvalidState("Retained source file is missing")

    def rollback(self, journal):
        if journal["state"] == "rolled-back":
            return journal
        if journal["state"] == "cleaned":
            raise InvalidState("Old copies were cleaned up; rollback is unavailable")
        journal["state"] = "recovering"
        self.save(journal)
        for disk in reversed(journal["disks"]):
            dev = disk["dev"]
            if not self.dom.isActive() and (
                disk["phase"] == "rolling-back"
                or (disk.get("copy_live") and disk["phase"] == "pivoting" and not self.uses(disk))
            ):
                raise InvalidState(
                    "VM stopped during an ambiguous live pivot; retain both copies for inspection"
                )
            if self.dom.isActive() and self.dom.blockJobInfo(dev, 0):
                self.dom.blockJobAbort(dev, 0)
                if self.dom.blockJobInfo(dev, 0):
                    raise InvalidState("Cannot confirm disk job abort")
            source, retained = Path(disk["source"]), Path(disk["retained"])
            if (
                source.is_symlink()
                or retained.is_symlink()
                or not source.parent.resolve().is_relative_to(LEGACY)
                or retained.parent != source.parent
            ):
                raise InvalidState("Retained file path changed; rollback blocked")
            if retained.exists():
                if source.exists():
                    raise InvalidState("Original path is occupied; rollback blocked")
                retained.rename(source)
            if self.uses(disk):
                if not source.is_file() or source.is_symlink():
                    raise InvalidState("Rollback destination is missing or unsafe")
                live = self.dom.isActive() and any(
                    s.get("dev") == self.device(disk)
                    for s in ET.fromstring(self.dom.XMLDesc(0)).findall("devices/disk/source")
                )
                if live or not self.dom.isActive():
                    self.provider.attach(disk["resource"], disk["cluster_id"])
                    self.provider.ready(disk["resource"], journal["rf"])
                    # Reuse at the sliced guest size; legacy journals used a rounded size.
                    subprocess.run(
                        [
                            "qemu-img",
                            "resize",
                            "-f",
                            disk["format"],
                            str(source),
                            str(disk.get("virtual_size", disk["size_gib"] * 1024**3)),
                        ],
                        check=True,
                        capture_output=True,
                        timeout=30,
                    )
                if live:
                    self.live_copy(
                        disk,
                        str(source),
                        disk["format"],
                        lambda p, dev=dev: self.driver._moves.update(
                            {self.uuid: {"step": f"Rollback {dev}: {p:.1f}%", "percent": p}}
                        ),
                        journal,
                        forward=False,
                    )
                elif not self.dom.isActive():
                    self.convert_back(disk)
                self.definition(disk, forward=False)
            # Ownership and absence of references on both definitions are required.
            if self.uses(disk):
                raise InvalidState("Resource remains referenced; deletion blocked")
            rows = self.provider.command("resource-definition", "list", machine=True)
            if any(r.get("name") == disk["resource"] for r in rows):
                self.provider.lookup(disk["resource"], disk["cluster_id"])
                self.provider.delete(disk["resource"])
            disk["phase"] = "rolled-back"
            self.save(journal)
        journal["state"] = "rolled-back"
        self.save(journal)
        self.driver._moves.pop(self.uuid, None)
        return journal

    def convert_back(self, disk):
        source = self.device(disk)
        if disk.get("virtual_size") is not None:
            source = "json:" + json.dumps(
                {
                    "driver": "raw",
                    "offset": 0,
                    "size": disk["virtual_size"],
                    "file": {"driver": "host_device", "filename": source},
                }
            )
        subprocess.run(
            [
                "qemu-img",
                "convert",
                "-n",
                *([] if disk.get("virtual_size") is not None else ["-f", "raw"]),
                "-O",
                disk["format"],
                source,
                disk["source"],
            ],
            check=True,
            capture_output=True,
            timeout=TIMEOUT,
        )

    def cleanup(self, journal):
        if not journal or journal["state"] not in ("done", "cleaned"):
            raise InvalidState("Only a completed transfer can clean up old copies")
        for disk in journal["disks"]:
            if not self.committed(disk):
                raise InvalidState("VM disk identity changed; cleanup blocked")
            self.provider.ready(disk["resource"], journal["rf"])
        # Disable rollback durably before unlink; a crash must not offer partial rollback.
        journal["state"] = "cleaned"
        self.save(journal)
        for disk in journal["disks"]:
            Path(disk["retained"]).unlink(missing_ok=True)
        journal["cleanup_complete"] = True
        self.save(journal)
        return journal
