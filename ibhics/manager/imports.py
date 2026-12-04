"""ibHiCS Migrate in the manager: sources, what is on them, and import jobs."""

from __future__ import annotations

import itertools
import json
import os
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path

from ..cluster import Cluster, NodeUnavailable
from ..hypervisor import InvalidState, PoolNotFound, VMExists
from ..hypervisor.base import BLOCK_POOL_TYPES
from ..importer import Source, SourceNotFound, SourceType, SourceUnavailable, SourceVM, list_vms
from ..importer.diagnostics import test_source
from ..importer.logs import clean_v2v_log, parse_v2v_log
from ..importer.nics import validate_nics
from ..importer.sources import IMAGE_SUFFIXES
from .cluster_storage import same_storage, storage_identity
from .events import publish


@dataclass
class ImportJob:
    id: str
    source: str
    vm: str  # the source VM's ref
    name: str  # the VM's name in ibHiCS
    node: str
    created: str
    state: str = "queued"  # queued, running, done, failed, cancelled
    finished: str | None = None
    result: str | None = None  # the new VM's uuid
    error: str | None = None
    step: str = ""  # what the conversion is doing now
    percent: int | None = None
    pool: str = "default"
    nics: list[dict] | None = None
    disks: list[dict] | None = None
    warnings: list[str] = field(default_factory=list)
    via: str = ""  # the node that converted it, when the target could not reach the source


def source_ports(source: Source) -> list[int]:
    """The ports a node must reach on the source to convert from it; none for folders."""
    if source.type == SourceType.VMWARE:
        return [443] + ([22] if source.transport == "ssh" and not source.path else [])
    return {SourceType.KVM: [22], SourceType.SANGFOR: [443], SourceType.NUTANIX: [9440]}.get(
        source.type, []
    )


class NotEnoughSpace(ValueError):
    pass


def check_space(member, pool: str, vm: SourceVM) -> None:
    """Refuse an import that cannot fit: the VM's disks may grow to their full size, and
    the converted images wait on the same pool first. On an LVM pool that waiting room is a
    logical volume of the full size; on a directory pool the images are sparse.
    Sizes the source does not report (0) are not counted."""
    disks = sum(vm.disks_gb)
    if not disks:
        return
    info = next((p for p in member.driver.list_pools() if p.name == pool), None)
    if info is None:
        return
    needed = disks * 2 if info.type in BLOCK_POOL_TYPES else disks
    if info.available_gb >= needed:
        return
    room = f"{disks} GB of disks"
    if needed > disks:
        room = f"{needed} GB ({room} plus room to convert them)"
    raise NotEnoughSpace(
        f"{vm.name} needs {room}, but storage pool {pool!r} on {member.name} has "
        f"only {info.available_gb:.0f} GB free. Pick a larger pool (for example an NFS or "
        f"iSCSI pool under Storage) or free up space."
    )


UPLOAD_DIR = Path("/var/lib/ibhics/uploads")
UPLOADS = "uploads"
PHYSICAL = "physical"  # P2V: machines the agent copied to the manager's node
UPLOAD_SUFFIXES = (".ova", ".ovf", ".tar", ".tar.gz", ".tgz", ".zip", *IMAGE_SUFFIXES)


def upload_path(folder: Path, filename: str) -> Path:
    """Where an uploaded file goes; refuses names that could leave the folder."""
    name = Path(filename).name
    if name != filename or name.startswith(".") or not name:
        raise ValueError("file name must not contain a path")
    if not name.lower().endswith(UPLOAD_SUFFIXES):
        raise ValueError(f"upload an OVA or a disk image ({', '.join(UPLOAD_SUFFIXES)})")
    return folder / name


class ImportManager:
    def __init__(
        self,
        cluster: Cluster,
        state_path: Path | None = None,
        discover: Callable[[Source], list[SourceVM]] = list_vms,
        clock: Callable[[], datetime] = lambda: datetime.now().astimezone(),
        executor: Executor | None = None,
        upload_dir: Path | None = None,
        tester: Callable[[Source], dict] = test_source,
    ) -> None:
        self._cluster = cluster
        self.upload_dir = Path(upload_dir or os.environ.get("IBHICS_UPLOAD_DIR", UPLOAD_DIR))
        self._state_path = state_path
        self._tester = tester
        self._discover = discover
        self._clock = clock
        # Conversions are disk- and CPU-heavy; two at a time across the cluster.
        self._executor = executor or ThreadPoolExecutor(max_workers=2, thread_name_prefix="import")
        self._sources: dict[str, Source] = {}
        self._jobs: deque[ImportJob] = deque(maxlen=200)
        self._ids = itertools.count(1)
        self._lock = threading.RLock()
        self._nic_macs: dict[str, list[str]] = {}
        self._space_reservations: dict[str, tuple[ImportJob, dict[str, float]]] = {}
        self.p2v = None  # P2VSessions, set by the app
        self.migrations = None  # MigrationManager, set by the app: moves relayed imports
        self._sleep = time.sleep

    # Sources

    @property
    def uploads_source(self) -> Source:
        return Source(UPLOADS, SourceType.UPLOAD, path=str(self.upload_dir))

    @property
    def physical_source(self) -> Source:
        return Source(PHYSICAL, SourceType.P2V)

    def sources(self) -> list[Source]:
        with self._lock:
            builtin = [self.uploads_source] + ([self.physical_source] if self.p2v else [])
            return [*builtin, *self._sources.values()]

    def require_data_storage(self, directory: Path, **kwargs) -> Path:
        from ..hypervisor.fake import FakeDriver
        from ..storage_paths import require_data_storage

        local = next((m for m in self._cluster.compute_members() if m.local), None)
        if local is None or not isinstance(local.driver, FakeDriver):
            return require_data_storage(directory, **kwargs)
        return Path(directory)

    def source(self, name: str) -> Source:
        if name == PHYSICAL and self.p2v is not None:
            return self.physical_source
        if name == UPLOADS:
            self.require_data_storage(self.upload_dir)
            self.upload_dir.mkdir(parents=True, exist_ok=True)
            return self.uploads_source
        with self._lock:
            try:
                return self._sources[name]
            except KeyError:
                raise SourceNotFound(name) from None

    def add_source(self, source: Source) -> Source:
        source.validate()
        if source.type == SourceType.UPLOAD:
            raise ValueError("uploaded files have their own built-in source")
        with self._lock:
            if source.name in self._sources or source.name in (UPLOADS, PHYSICAL):
                raise VMExists(f"a migrate source named {source.name!r} already exists")
            self._sources[source.name] = source
            self._save()
        return source

    def remove_source(self, name: str) -> None:
        if name == UPLOADS:
            raise ValueError("the uploads source is built in; delete the files instead")
        with self._lock:
            self.source(name)
            del self._sources[name]
            self._save()

    def test_source(self, source: Source | str) -> dict:
        """Diagnose without saving configuration or creating the uploads folder."""
        if isinstance(source, str):
            source = self.uploads_source if source == UPLOADS else self.source(source)
        try:
            member = self._source_query_node(source)
        except SourceUnavailable:
            member = None  # nobody reaches it: the local test shows which step fails
        if member is not None:
            return member.imports.test_source(source)
        return self._tester(source)

    def source_vms(self, name: str) -> list[SourceVM]:
        """What is on a source. Folders are read on the manager's node, which mounts the
        same share as the node that will run the conversion."""
        source = self.source(name)
        if source.type == SourceType.P2V:
            from .p2v import source_vm

            return [source_vm(s) for s in self.p2v.ready()]
        member = self._source_query_node(source)
        if member is not None:
            return member.imports.source_vms(source)
        return self._discover(source)

    def _source_query_node(self, source: Source):
        """Use another compute agent only when the manager cannot reach a network source."""
        if not source_ports(source):
            return None
        source.validate()
        members = self._cluster.compute_members()
        local = next((m for m in members if m.local), None)
        if local is None or self._reaches(local, source)[0]:
            return None
        failed = [local.name]
        for member in members:
            if member.local or member.maintenance or not getattr(member, "healthy", True):
                continue  # an offline node cannot answer for the source
            if self._reaches(member, source)[0]:
                return member
            failed.append(member.name)
        ports = ", ".join(str(port) for port in source_ports(source))
        raise SourceUnavailable(
            f"No compute node can reach source {source.host} on required TCP ports {ports}. "
            f"Cannot reach from nodes: {', '.join(failed)}. Check routing and firewall rules."
        )

    # Jobs

    def cancel(self, job_id: str) -> ImportJob:
        with self._lock:
            job = next((j for j in self._jobs if j.id == job_id), None)
        if job is None:
            raise KeyError(job_id)
        if job.state == "queued":
            job.state, job.error, job.finished = "cancelled", "cancelled", self._now()
            self._nic_macs.pop(job.id, None)
        elif job.state == "running":
            member = self._cluster.member(job.via or job.node)
            if not member.imports.cancel(job.name):
                raise InvalidState("this step cannot be stopped yet; try again in a moment")
        else:
            raise InvalidState(f"this import is already {job.state}")
        return job

    def jobs(self) -> list[ImportJob]:
        with self._lock:
            return list(reversed(self._jobs))

    def start(
        self,
        source_name: str,
        vm_ref: str,
        name: str | None = None,
        node: str | None = None,
        pool: str = "default",
        network: str | list[str] = "default",
        vcpus: int | None = None,
        memory_mb: int | None = None,
        start: bool = False,
        clear_hibernation: bool = False,
        disks: list[dict] | None = None,
        nics: list[dict] | None = None,
        cpu_sockets: int | None = None,
        cpu_cores: int | None = None,
        optimize_drivers: bool = True,
    ) -> ImportJob:
        if cpu_sockets is not None or cpu_cores is not None:
            from ..hypervisor import VMSpec

            VMSpec(
                name=name or "import",
                vcpus=vcpus or (cpu_sockets or 1) * (cpu_cores or 1),
                cpu_sockets=cpu_sockets,
                cpu_cores=cpu_cores,
            ).validate()
        self._cluster.require_quorum()
        source = self.source(source_name)
        vm = next((v for v in self.source_vms(source_name) if v.ref == vm_ref), None)
        if vm is None:
            raise SourceNotFound(f"{source_name}: no VM {vm_ref!r}")
        name = name or vm.name
        with self._lock:
            current_vms = self._cluster.all_vms()
            occupied = [n.mac for _, v in current_vms for n in v.spec.nics]
            occupied += [
                n.get("mac")
                for j in self._jobs
                if j.state in ("queued", "running")
                for n in j.nics or []
            ]
            occupied += [
                mac
                for j in self._jobs
                if j.state in ("queued", "running")
                for mac in self._nic_macs.get(j.id, [])
            ]
            validate_nics(nics, vm, occupied)
            if nics is not None:
                nics = [dict(n) for n in nics]
            taken = {v.spec.name for _, v in current_vms}
            taken |= {j.name for j in self._jobs if j.state in ("queued", "running")}
            if name in taken:
                raise VMExists(f"a VM named {name!r} already exists; choose another name")

            def path_mapper(path):
                return path

            if source.type in (SourceType.UPLOAD, SourceType.P2V):
                member, path_mapper = self._staged_target(
                    source,
                    vm,
                    node,
                    memory_mb or vm.memory_mb,
                    {pool} | {d.get("pool") or pool for d in disks or []},
                )
                source = replace(source, path=path_mapper(source.path) if source.path else None)
            else:
                member = (
                    self._cluster.member(node)
                    if node
                    else self._cluster.pick_node(memory_mb or vm.memory_mb)
                )
            if disks is not None and len(disks) != len(vm.disks_gb):
                raise ValueError("disks must have one entry per source disk, in source order")
            pools = {pool} | {d.get("pool") or pool for d in disks or []}
            available = {p.name for p in member.driver.list_pools() if p.active}
            for selected in pools:
                if selected not in available:
                    raise PoolNotFound(selected)
            via = member
            if source_ports(source):
                reached, why = self._reaches(member, source)
                if not reached:
                    via = self._relay(member, source, pools, why)
                    if not node:
                        member = via  # no node was asked for: put it where it converts
            pool_infos = {p.name: p for p in via.driver.list_pools()}
            if disks is None:
                check_space(via, pool, vm)
                info = pool_infos.get(pool)
                required = {
                    pool: sum(vm.disks_gb) * (2 if info and info.type in BLOCK_POOL_TYPES else 1)
                }
            else:
                # Raw conversion and an optional shrink working copy coexist in scratch.
                required = {
                    pool: sum(
                        max(d.get("size_gb") or g, g)
                        for d, g in zip(disks, vm.disks_gb, strict=True)
                    )
                    * (
                        3
                        if any(
                            d.get("size_gb") and d["size_gb"] < size
                            for d, size in zip(disks, vm.disks_gb, strict=False)
                        )
                        else 1
                    )
                }
                for d, size in zip(disks, vm.disks_gb, strict=False):
                    selected = d.get("pool") or pool
                    required[selected] = required.get(selected, 0) + (d.get("size_gb") or size)
                for info in via.driver.list_pools():
                    if required.get(info.name, 0) > info.available_gb:
                        raise NotEnoughSpace(
                            f"Insufficient space in pool {info.name!r}, including conversion files"
                        )
            # The lock covers checking and reserving, including queued conversions.
            # Sizes are known from discovery even when disk overrides were omitted.
            demands: dict[str, float] = {}
            capacities = {}
            shared_storage = set()
            for selected, size in required.items():
                info = pool_infos.get(selected)
                if info is None or size <= 0:
                    continue
                sid, scope = storage_identity(via.name, info)
                if scope == "shared":
                    shared_storage.add(sid)
                demands[sid] = demands.get(sid, 0) + size
                capacities[sid] = min(capacities.get(sid, info.available_gb), info.available_gb)
            self._space_reservations = {
                key: value
                for key, value in self._space_reservations.items()
                if value[0].state in ("queued", "running")
            }
            for sid, size in demands.items():
                reserved = sum(r.get(sid, 0) for _, r in self._space_reservations.values())
                if size + reserved > capacities[sid]:
                    raise NotEnoughSpace(
                        f"Insufficient space in storage {sid!r}, including queued/running imports"
                    )
            job = ImportJob(
                id=str(next(self._ids)),
                source=source_name,
                vm=vm_ref,
                name=name,
                node=member.name,
                created=self._now(),
                pool=pool,
                disks=disks,
                nics=nics,
                via=via.name if via is not member else "",
            )
            self._nic_macs[job.id] = [
                vm.macs[i]
                for i, n in enumerate(nics or [])
                if n["mac_mode"] == "keep" and i < len(vm.macs)
            ]
            self._jobs.append(job)
            # Preserve existing local admission, including single-node hybrid pools.
            # Cross-node reservations apply only to identities proven shared.
            self._space_reservations[job.id] = (
                job,
                {sid: size for sid, size in demands.items() if sid in shared_storage},
            )

        def run() -> None:
            if job.state == "cancelled":
                return
            job.state = "running"
            p2v_claimed = False

            def progress(step: str, percent: int | None) -> None:
                if via is not member and step:
                    step = f"{step} (on {via.name})"
                job.step, job.percent = step, percent

            try:
                import_vm = vm
                if source.type == SourceType.P2V and self.p2v is not None:
                    import_vm = self.p2v.claim_import(vm.ref)
                    p2v_claimed = True
                import_vm = replace(
                    import_vm,
                    ref=path_mapper(import_vm.ref)
                    if source.type == SourceType.UPLOAD
                    else import_vm.ref,
                    disk_paths=[path_mapper(path) for path in import_vm.disk_paths],
                )
                extra = {"clear_hibernation": True} if clear_hibernation else {}
                if not optimize_drivers:
                    extra["optimize_drivers"] = False
                if disks is not None:
                    extra["disks"] = disks
                if nics is not None:
                    extra["nics"] = nics
                if cpu_sockets is not None or cpu_cores is not None:
                    extra.update(cpu_sockets=cpu_sockets, cpu_cores=cpu_cores)
                info = via.imports.run(
                    source,
                    import_vm,
                    name,
                    pool,
                    network,
                    vcpus,
                    memory_mb,
                    start and via is member,
                    progress=progress,
                    **extra,
                )
                job.warnings = getattr(info, "import_warnings", [])
                if via is not member:
                    job.step, job.percent = f"Moving {name} to {member.name}", 99
                    self._move(info.uuid, via, member)
                    if start:
                        member.driver.start_vm(info.uuid)
                job.result, job.state, job.step, job.percent = info.uuid, "done", "", 100
                if source.type == SourceType.P2V and self.p2v is not None:
                    self.p2v.delete(vm.ref)  # the VM has its converted copies now
            except Exception as exc:  # recorded on the job; nobody else is waiting
                if p2v_claimed:
                    self.p2v.mark(vm.ref, "ready")
                job.error, job.state = f"{type(exc).__name__}: {exc}", "failed"
                if "cancelled by the operator" in str(exc):
                    job.state = "cancelled"
            if job.state in ("done", "failed"):
                kind = "p2v" if source.type == SourceType.P2V else "import"
                publish(
                    self,
                    f"{kind}.{job.state}",
                    f"{kind.upper()} {job.state}: {job.name}",
                    f"{kind}:{job.id}",
                )
            job.finished = self._now()
            self._nic_macs.pop(job.id, None)

        self._executor.submit(run)
        return job

    def staged_nodes(self, source_name, vm):
        source = self.source(source_name)
        if source.type not in (SourceType.UPLOAD, SourceType.P2V):
            return None
        nodes = []
        for member in self._cluster.compute_members():
            try:
                target, _ = self._staged_target(source, vm, member.name, vm.memory_mb, set())
                if target.name == member.name:
                    nodes.append(member.name)
            except (ValueError, InvalidState, NodeUnavailable):
                continue
        return nodes

    def _staged_target(self, source, vm, node, memory_mb, destination_pools):
        """Place staged files only where every file's shared attachment is visible."""
        local = next((m for m in self._cluster.compute_members() if m.local), None)
        legacy = "uploaded files are imported on the node that runs the web console"
        if local is None:
            raise ValueError(legacy)
        paths = [source.path, vm.ref] if source.type == SourceType.UPLOAD else vm.disk_paths
        roots = []
        for pool in local.driver.list_pools():
            root = local.driver.pool_path(pool.name) if pool.active else None
            if root:
                roots.append((Path(root).resolve(), pool))
        roots.sort(key=lambda entry: len(entry[0].parts), reverse=True)
        staged = []
        for path in paths:
            if not path:
                continue
            absolute = Path(path).resolve()
            match = next(
                ((root, pool) for root, pool in roots if absolute.is_relative_to(root)), None
            )
            if match is None or storage_identity(local.name, match[1])[1] != "shared":
                if node and node != local.name:
                    raise ValueError(legacy)
                return local, lambda path: path
            staged.append(match)
        if not staged:
            if node and node != local.name:
                raise ValueError(legacy)
            return local, lambda path: path

        def mapping(target):
            if target.name == local.name:
                return lambda path: path
            mounts = [p for p in target.driver.list_pools() if p.active]
            translations = []
            for root, pool in staged:
                mount = next(
                    (p for p in mounts if same_storage(local.name, pool, target.name, p)), None
                )
                path_reader = getattr(target.driver, "staged_pool_path", target.driver.pool_path)
                target_root = path_reader(mount.name) if mount else None
                if not target_root:
                    raise ValueError(f"{target.name} cannot access the shared staged files")
                translations.append((root, Path(target_root)))
            for name in destination_pools:
                if not any(p.name == name for p in mounts):
                    raise ValueError(f"{target.name} cannot access destination storage {name!r}")

            def translate(path):
                absolute = Path(path).resolve()
                for root, target_root in translations:
                    if absolute.is_relative_to(root):
                        return str(target_root / absolute.relative_to(root))
                raise ValueError(f"staged file {path!r} is outside the shared storage")

            return translate

        if node:
            target = self._cluster.member(node)
            self._cluster.require_in_service(target)
            try:
                return target, mapping(target)
            except NotImplementedError:
                return local, lambda path: path  # rolling upgrade: keep the old conversion node
        candidates = []
        for target in self._cluster.compute_members():
            if target.maintenance:
                continue
            try:
                mapping(target)
                candidates.append(target)
            except (ValueError, NodeUnavailable, NotImplementedError):
                continue
        target = self._cluster.pick_node(memory_mb, candidates=candidates)
        return target, mapping(target)

    # Relay: a node the target cannot reach the source from converts for it

    def _reaches(self, member, source: Source) -> tuple[bool, str]:
        host = (source.host or "").rpartition("@")[2]
        for port in source_ports(source):
            try:
                ok, detail = member.driver.net_test("tcp", f"{host}:{port}")
            except Exception:
                return True, ""  # an older node cannot test: let the import try
            if not ok:
                return False, detail
        return True, ""

    def _relay(self, target, source: Source, pools: set[str], why: str):
        """A node that reaches the source and sees the target's pool, to convert there."""
        from .migrations import _shared

        destinations = {p.name: p for p in target.driver.list_pools()}
        for member in self._cluster.compute_members():
            if member.name == target.name or member.maintenance:
                continue
            try:
                sources = {p.name: p for p in member.driver.list_pools()}
                if any(
                    p not in destinations
                    or p not in sources
                    or not _shared(sources[p], destinations[p])
                    for p in pools
                ):
                    continue
                if self._reaches(member, source)[0]:
                    return member
            except Exception:
                continue  # a node that does not answer cannot help
        raise InvalidState(
            f"{target.name} cannot reach the source {source.host} ({why}), and no other node "
            f"that can reach it shares every storage pool {sorted(pools)!r}. "
            "Open the firewall from "
            f"{target.name} to {source.host}, or import onto shared storage."
        )

    def _move(self, uuid: str, via, target) -> None:
        if self.migrations is None:
            raise InvalidState(f"the VM was converted on {via.name}; move it to {target.name}")
        move = self.migrations.start(uuid, node=target.name)
        while move.state in ("queued", "running"):
            self._sleep(2)
        if move.state != "done":
            raise InvalidState(
                f"the VM was converted on {via.name} but could not move to {target.name}: "
                f"{move.error}. It is on {via.name}; migrate it from there."
            )

    def job_log(self, job_id: str) -> str:
        job = next((j for j in self._jobs if j.id == job_id), None)
        if job is None:
            raise SourceNotFound(f"no import job {job_id}")
        return self._cluster.member(job.via or job.node).imports.log(job.name)

    def job_log_summary(self, job_id: str) -> dict:
        text = self.job_log(job_id)
        job = next(j for j in self._jobs if j.id == job_id)
        data = parse_v2v_log(text)
        end = datetime.fromisoformat(job.finished) if job.finished else self._clock()
        elapsed = max(0, (end - datetime.fromisoformat(job.created)).total_seconds())
        data.update(job=asdict(job), duration=elapsed, raw=clean_v2v_log(text))
        if job.error and job.error not in data["errors"]:
            data["errors"].append(job.error)
        return data

    # Persistence: VMware passwords are kept, so the file is readable by root only.

    def load(self) -> None:
        if not self._state_path or not self._state_path.exists():
            return
        data = json.loads(self._state_path.read_text())
        with self._lock:
            for entry in data["sources"]:
                source = Source.from_dict(entry)
                self._sources[source.name] = source

    def _save(self) -> None:
        if not self._state_path:
            return
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"sources": [s.to_dict() for s in self._sources.values()]}, f, indent=2)
        tmp.replace(self._state_path)

    def _now(self) -> str:
        return self._clock().isoformat(timespec="seconds")


__all__ = ["ImportJob", "ImportManager", "SourceType"]
