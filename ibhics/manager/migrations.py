"""Live migration: checks before a VM moves, the jobs that move it, and node evacuation."""

from __future__ import annotations

import ipaddress
import itertools
import socket
import threading
from collections import deque
from collections.abc import Callable
from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlparse

from ..cluster import Cluster, Member, NodeUnavailable
from ..hypervisor import InvalidState, PoolInfo, VMInfo, VMState
from .cluster_storage import same_storage
from .events import publish

# How the source node's libvirtd reaches the destination's. TLS needs the cluster's
# libvirt certificates on every node; SSH needs root keys; plain TCP is for labs only.
TRANSPORTS = {
    "tls": "qemu+tls://{host}/system",
    "ssh": "qemu+ssh://root@{host}/system",
    "tcp": "qemu+tcp://{host}/system",
}


@dataclass
class Migration:
    id: str
    vm: str
    uuid: str
    source: str
    target: str | None
    copy_storage: bool
    live: bool
    created: str
    state: str = "queued"  # queued, running, done, failed, cancelled
    finished: str | None = None
    error: str | None = None
    step: str = ""
    # Change host and storage: after the move, these disks (by order) go to these pools
    # on the new node.
    disk_pools: dict[int, str] | None = None
    cancel_requested: bool = False
    reason: str | None = None


@dataclass
class Plan:
    source: Member
    vm: VMInfo
    target: Member
    copy_storage: bool


class MigrationManager:
    def __init__(
        self,
        cluster: Cluster,
        transport: str = "tls",
        local_host: str | None = None,
        busy: Callable[[str], bool] = lambda _vm_name: False,
        clock: Callable[[], datetime] = lambda: datetime.now().astimezone(),
        executor: Executor | None = None,
        certificate_status: Callable[[Member], dict] | None = None,
    ) -> None:
        if transport not in TRANSPORTS:
            raise ValueError(f"migration transport must be one of {', '.join(TRANSPORTS)}")
        self.certificate_status = certificate_status
        self._cluster = cluster
        self._transport = transport
        self._local_host = local_host or socket.getfqdn()
        self._busy = busy  # true while another job (a backup) works on the VM
        self._clock = clock
        self._executor = executor or ThreadPoolExecutor(max_workers=2, thread_name_prefix="migrate")
        self._jobs: deque[Migration] = deque(maxlen=200)
        self._moving: set[str] = set()
        self._ids = itertools.count(1)
        self._lock = threading.Lock()

    def jobs(self) -> list[Migration]:
        with self._lock:
            return list(reversed(self._jobs))

    def uri(self, member: Member) -> str:
        host = self._local_host if member.local else urlparse(member.address).hostname
        return TRANSPORTS[self._transport].format(host=host)

    def migration_address(self, member: Member) -> str:
        """Prefer a migration interface; otherwise use the reachable management address."""
        fallback = self._local_host if member.local else urlparse(member.address).hostname or ""
        try:
            fallback = str(ipaddress.IPv4Address(fallback))
        except ValueError:
            fallback = ""  # Existing DNS-based installations retain libvirt's own resolution.
        try:
            net = member.driver.host_system().network()
        except Exception:
            return fallback
        for iface in net.interfaces:
            if "migration" in iface.roles and iface.method == "static" and iface.address:
                return iface.address.split("/")[0]
        return fallback

    # Planning

    def plan(self, uuid: str, node: str | None = None, copy_storage: bool | None = None) -> Plan:
        """Check that the VM can move and choose where; raises with the reason if not."""
        self._cluster.require_quorum()
        source, vm = self._cluster.find_vm(uuid)
        if vm.state not in (VMState.RUNNING, VMState.PAUSED, VMState.STOPPED):
            raise InvalidState(f"VM {vm.spec.name!r} is {vm.state}; wait for it to settle")
        if self._busy(vm.spec.name):
            raise InvalidState(f"a backup of {vm.spec.name!r} is running; try again after it")
        with self._lock:
            if uuid in self._moving:
                raise InvalidState(f"VM {vm.spec.name!r} is already being migrated")
        certificate_cache = {}
        if node is not None:
            target = self._cluster.member(node)
            if target.name == source.name:
                raise InvalidState(f"VM {vm.spec.name!r} is already on {node}")
            self._cluster.require_in_service(target)
            return Plan(
                source, vm, target, self._check(source, vm, target, copy_storage, certificate_cache)
            )

        reasons = []
        best = None
        for target in self._cluster.compute_members():
            if target.name == source.name or target.maintenance:
                continue
            try:
                copy = self._check(source, vm, target, copy_storage, certificate_cache)
                free = self._free_memory(target)
            except (InvalidState, NodeUnavailable) as exc:
                reasons.append(str(exc))
                continue
            if best is None or free > best[0]:
                best = (free, Plan(source, vm, target, copy))
        if best is None:
            detail = "; ".join(reasons) or "there is no other healthy compute node"
            raise InvalidState(f"no node can take {vm.spec.name!r}: {detail}")
        return best[1]

    def _check(
        self,
        source: Member,
        vm: VMInfo,
        target: Member,
        copy_storage: bool | None,
        certificate_cache: dict | None = None,
    ) -> bool:
        """Raise if `target` cannot take the VM; return whether its disks must be copied."""
        if self._transport == "tls" and vm.state != VMState.STOPPED and self.certificate_status:
            cache = certificate_cache if certificate_cache is not None else {}
            for member in (source, target):
                if member.name not in cache:
                    try:
                        cache[member.name] = self.certificate_status(member)
                    except Exception:
                        cache[member.name] = None
                status = cache[member.name]
                if isinstance(status, dict) and "error" not in status:
                    missing = [p for p in ("control", "migration") if p in status and not status[p]]
                    if missing:
                        raise InvalidState(
                            f"Migration certificate missing on node {member.name}: "
                            f"{', '.join(missing)}. Start the original CA node, then press "
                            "Fix it to issue certificates before live migration"
                        )
        if vm.spec.hostdevs:
            raise InvalidState(
                f"VM uses a passthrough device on {source.name}; it cannot move live. "
                "Remove the device or power off and move"
            )
        name = target.name
        src_pools = {p.name: p for p in source.driver.list_pools()}
        dst_pools = {p.name: p for p in target.driver.list_pools()}
        needs_copy: dict[str, int] = {}
        for disk in vm.spec.disks:
            if disk.resource:
                # Provider checks the target's configured cluster before any move.
                from .cluster_storage import disk_identity

                if disk_identity(disk)[1] != "shared":
                    raise InvalidState("Distributed disk is missing cluster identity")
                continue
            dst = dst_pools.get(disk.pool)
            if dst is None or not dst.active:
                raise InvalidState(
                    f"{name} has no storage pool {disk.pool!r}; add it there under the same name"
                )
            if not _shared(src_pools.get(disk.pool), dst):
                needs_copy[disk.pool] = needs_copy.get(disk.pool, 0) + disk.size_gb
        if needs_copy:
            pools = ", ".join(sorted(needs_copy))
            if copy_storage is False:
                raise InvalidState(f"disks in {pools} are local to {source.name}; allow copying")
            if vm.state == VMState.STOPPED:
                raise InvalidState(
                    f"disks in {pools} are local to {source.name}; a stopped VM can only move "
                    "on shared storage, so start it first"
                )
            for pool, size_gb in needs_copy.items():
                if dst_pools[pool].available_gb < size_gb:
                    raise InvalidState(f"pool {pool!r} on {name} has no room for {size_gb} GB")
        if vm.state != VMState.STOPPED and self._free_memory(target) < vm.spec.memory_mb:
            raise InvalidState(f"{name} has not enough free memory for {vm.spec.memory_mb} MB")
        return bool(needs_copy)

    @staticmethod
    def _free_memory(member: Member) -> int:
        host = member.driver.host_info()
        used = sum(v.spec.memory_mb for v in member.driver.list_vms() if v.state != VMState.STOPPED)
        return host.memory_mb - used

    # Jobs

    def start(
        self,
        uuid: str,
        node: str | None = None,
        copy_storage: bool | None = None,
        bandwidth_mib: int | None = None,
        disk_pools: dict[int, str] | None = None,
        reason: str | None = None,
    ) -> Migration:
        plan = self.plan(uuid, node, copy_storage)
        if disk_pools:
            disks = plan.vm.spec.disks
            pools = {p.name: p for p in plan.target.driver.list_pools()}
            for i, pool in disk_pools.items():
                if not 0 <= i < len(disks):
                    raise ValueError(f"{plan.vm.spec.name} has no disk {i + 1}")
                if pool not in pools or not pools[pool].active:
                    raise InvalidState(f"{plan.target.name} has no active storage pool {pool!r}")
            moving = any(disks[i].pool != p for i, p in disk_pools.items())
            if moving and any(d.resource for d in disks):
                raise InvalidState("Distributed disk moves: not supported yet")
            if moving and plan.source.driver.list_snapshots(uuid):
                raise InvalidState(
                    f"{plan.vm.spec.name} has snapshots: delete them before moving its disks"
                )
        with self._lock:
            if uuid in self._moving:
                raise InvalidState(f"VM {plan.vm.spec.name!r} is already being migrated")
            self._moving.add(uuid)
            job = self._new(plan.vm, plan.source.name, plan.target.name, plan.copy_storage)
            job.reason = reason
            job.disk_pools = dict(disk_pools) if disk_pools else None
        self._executor.submit(self._run, job, plan, bandwidth_mib)
        return job

    def evacuate(self, node: str) -> list[Migration]:
        """Move every VM off a node before maintenance. VMs that cannot move get a failed
        job saying why, so nothing is skipped silently."""
        source = self._cluster.member(node)
        jobs = []
        for vm in source.driver.list_vms():
            try:
                jobs.append(self.start(vm.uuid))
            except (InvalidState, NodeUnavailable) as exc:
                with self._lock:
                    job = self._new(vm, node, None, False)
                job.state, job.error, job.finished = "failed", str(exc), self._now()
                jobs.append(job)
        return jobs

    def _new(self, vm: VMInfo, source: str, target: str | None, copy: bool) -> Migration:
        job = Migration(
            id=str(next(self._ids)),
            vm=vm.spec.name,
            uuid=vm.uuid,
            source=source,
            target=target,
            copy_storage=copy,
            live=vm.state != VMState.STOPPED,
            created=self._now(),
        )
        self._jobs.append(job)
        return job

    def cancel(self, job_id: str) -> Migration:
        job = next((j for j in self._jobs if j.id == job_id), None)
        if job is None:
            raise KeyError(job_id)
        if job.state == "queued":
            job.state, job.error, job.finished = "cancelled", "cancelled", self._now()
        elif job.state == "running":
            job.cancel_requested = True
            source = self._cluster.member(job.source)
            if not source.driver.abort_migration(job.uuid):
                raise InvalidState("the migration could not be stopped; it may be finishing")
        else:
            raise InvalidState(f"this migration is already {job.state}")
        return job

    def _run(self, job: Migration, plan: Plan, bandwidth_mib: int | None) -> None:
        if job.state == "cancelled":
            with self._lock:
                self._moving.discard(job.uuid)
            return
        job.state = "running"
        try:
            if any(d.resource for d in plan.vm.spec.disks):
                plan.target.driver.prepare_distributed(plan.source.driver.vm_definition(job.uuid))
            job.step = "Preparing UEFI and seed files"
            files = plan.source.driver.migration_files(job.uuid)
            staged = plan.target.driver.stage_migration_files(files) if files else []
            # A shared pool on the target lists a disk made on another node only after a
            # refresh, and the target's libvirt looks the VM's disks up in that list.
            plan.target.driver.refresh_pools(sorted({d.pool for d in plan.vm.spec.disks}))
            job.step = f"Moving to {plan.target.name}"
            try:
                plan.source.driver.migrate_vm(
                    job.uuid,
                    self.uri(plan.target),
                    plan.copy_storage,
                    bandwidth_mib,
                    self.migration_address(plan.target),
                )
            except Exception:
                _quietly(plan.target.driver.remove_migration_files, staged)
                raise
            # The source no longer defines the VM; drop its now unused copies.
            _quietly(plan.source.driver.remove_migration_files, list(files))
            disks = plan.vm.spec.disks
            moves = {i: p for i, p in (job.disk_pools or {}).items() if disks[i].pool != p}
            if moves:
                # Then onto the pools picked on the new node (the VM keeps running).
                job.step = "Moving disks to " + ", ".join(sorted(set(moves.values())))
                plan.target.driver.move_disks(job.uuid, moves)
            job.step = ""
        except Exception as exc:  # the job records every failure; nothing else is waiting
            job.state, job.error = "failed", str(exc) or type(exc).__name__
            if getattr(job, "cancel_requested", False):
                job.state, job.error = "cancelled", "cancelled by the operator; the VM stayed"
        else:
            job.state = "done"
            publish(self, "vm.migrated", f"VM migrated: {job.vm}", f"migration:{job.id}")
        finally:
            job.finished = self._now()
            with self._lock:
                self._moving.discard(job.uuid)

    def _now(self) -> str:
        return self._clock().isoformat(timespec="seconds")


def _quietly(remove: Callable[[list[str]], list[str]], paths: list[str]) -> None:
    """Best-effort cleanup that must not hide the migration's own result."""
    if paths:
        try:
            remove(paths)
        except Exception:
            pass


def _shared(src: PoolInfo | None, dst: PoolInfo) -> bool:
    """Shared identities do not depend on the node name."""
    return same_storage("", src, "", dst)
