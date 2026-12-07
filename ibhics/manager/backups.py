"""Backup targets, schedules and jobs, kept by the manager and run on the nodes."""

from __future__ import annotations

import itertools
import json
import os
import re
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable, Iterator
from concurrent.futures import Executor, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path

from ..backup import BackupCancelled, BackupInfo, BackupTarget, RepositoryBusy, TargetUnavailable
from ..backup.repository import parse_id
from ..backup.store import RepositoryLock
from ..backup.targets import LOCAL_ROOT, TargetType, repository_identity
from ..backup.upgrade_guard import GUARD_PATH, upgrade_guard
from ..cluster import Cluster, Member, NodeUnavailable
from ..hypervisor import VMExists
from .cluster_storage import storage_identity
from .events import publish

AT_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class TargetNotFound(LookupError):
    pass


class PolicyNotFound(LookupError):
    pass


@dataclass
class Policy:
    name: str
    target: str
    vms: list[str] = field(default_factory=list)  # empty: every VM in the cluster
    at: str | None = None  # "HH:MM", daily, in the manager's local time
    every_hours: int | None = None
    keep_last: int = 7
    enabled: bool = True
    last_run: str | None = None
    created: str | None = None
    mode: str = "incremental"
    full_weekday: int | None = None
    synthetic_weekday: int | None = None
    keep_weekly: int = 0
    keep_monthly: int = 0
    keep_yearly: int = 0
    copy_target: str | None = None
    copy_keep_last: int = 14
    archive_target: str | None = None
    archive_weekday: int = 6
    archive_keep_weekly: int = 4
    archive_keep_monthly: int = 12
    archive_keep_yearly: int = 3
    verify_after_backup: bool = False
    verify_pool: str | None = None
    verify_timeout: int = 300
    retries: int = 2
    retry_delay_minutes: int = 15
    rpo_hours: float | None = None

    entity_type: str = "vm"
    allow_stop: bool = False

    def validate(self) -> None:
        if self.entity_type not in ("vm", "container"):
            raise ValueError("Unknown backup entity type")
        if self.entity_type == "container" and self.verify_after_backup:
            raise ValueError("Container backups do not support VM boot verification")
        if type(self.retries) is not int or not 0 <= self.retries <= 10:
            raise ValueError("Retries must be 0 through 10")
        if type(self.retry_delay_minutes) is not int or not 1 <= self.retry_delay_minutes <= 1440:
            raise ValueError("Retry delay must be 1 through 1440 minutes")
        if self.rpo_hours is not None and self.rpo_hours <= 0:
            raise ValueError("RPO hours must be positive")
        if not 1 <= self.verify_timeout <= 3600:
            raise ValueError("Verification timeout must be 1 through 3600 seconds")
        if self.verify_after_backup and not self.verify_pool:
            raise ValueError("Choose a pool for isolated boot verification")
        if self.mode not in ("incremental", "active_full"):
            raise ValueError("Unknown backup mode")
        for day in (self.full_weekday, self.synthetic_weekday, self.archive_weekday):
            if day is not None and (not isinstance(day, int) or not 0 <= day <= 6):
                raise ValueError("Weekdays must be 0 (Monday) through 6 (Sunday)")
        if (
            any(
                n < 0
                for n in (
                    self.keep_weekly,
                    self.keep_monthly,
                    self.keep_yearly,
                    self.archive_keep_weekly,
                    self.archive_keep_monthly,
                    self.archive_keep_yearly,
                )
            )
            or self.copy_keep_last < 1
        ):
            raise ValueError("Invalid GFS/copy retention")
        if len({n for n in (self.target, self.copy_target, self.archive_target) if n}) != sum(
            bool(n) for n in (self.target, self.copy_target, self.archive_target)
        ):
            raise ValueError("Primary, copy and archive repositories must differ")
        if (self.at is None) == (self.every_hours is None):
            raise ValueError("a policy runs either daily 'at' a time or 'every_hours'")
        if self.at is not None and not AT_RE.match(self.at):
            raise ValueError("'at' must be HH:MM")
        if self.every_hours is not None and self.every_hours < 1:
            raise ValueError("every_hours must be at least 1")
        if self.keep_last < 1:
            raise ValueError("keep_last must be at least 1")

    def due(self, now: datetime) -> bool:
        if not self.enabled:
            return False
        last = datetime.fromisoformat(self.last_run) if self.last_run else None
        if self.every_hours is not None:
            return last is None or now - last >= timedelta(hours=self.every_hours)
        hour, minute = (int(x) for x in self.at.split(":"))
        slot = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now < slot:
            slot -= timedelta(days=1)
        created = datetime.fromisoformat(self.created) if self.created else None
        return (last is not None and last < slot) or (
            last is None and (slot.date() == now.date() or created is not None and created <= slot)
        )


PROGRESS_POLL = 2.0  # s between looks at a long task's progress


@dataclass
class Job:
    id: str
    kind: str  # "backup" or "restore"
    target: str
    vm: str
    node: str | None
    policy: str | None
    created: str
    state: str = "queued"  # queued, running, done, failed
    finished: str | None = None
    result: str | None = None  # backup id, or the restored VM's uuid
    error: str | None = None
    step: str = ""  # long tasks: what runs now, and how far (move-disks)
    percent: float | None = None
    report: dict = field(default_factory=dict)
    progress: dict = field(default_factory=dict)
    cancel_requested: bool = False
    attempt: int = 0
    retry_at: str | None = None
    vm_uuid: str | None = None
    scheduled: bool = False
    entity_type: str = "vm"


class BackupManager:
    def __init__(
        self,
        cluster: Cluster,
        state_path: Path | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now().astimezone(),
        executor: Executor | None = None,
    ) -> None:
        self.notify = lambda *args, **kwargs: None
        self.record_backup = lambda job: None
        self.guard_path = GUARD_PATH
        self._cluster = cluster
        self._state_path = state_path
        self._clock = clock
        self._executor = executor or ThreadPoolExecutor(max_workers=2, thread_name_prefix="backup")
        self._targets: dict[str, BackupTarget] = {}
        self._policies: dict[str, Policy] = {}
        self._jobs: deque[Job] = deque(maxlen=200)
        self._ids = itertools.count(1)
        self._lock = threading.RLock()
        self._maintenance: dict[str, str] = {}
        self._verify_lock = threading.Lock()
        # One backup or snapshot task at a time per VM: QEMU takes one state change at a time.
        self._vm_locks: dict[str, threading.Lock] = {}
        # Shared repositories allow two backups; maintenance holds an exclusive lock.
        # SAN/USB ordinary filesystems still require one mounted node at a time.
        self._target_locks: defaultdict[str, RepositoryLock] = defaultdict(RepositoryLock)

    # Targets

    def targets(self) -> list[BackupTarget]:
        with self._lock:
            return list(self._targets.values())

    def target(self, name: str) -> BackupTarget:
        with self._lock:
            try:
                return self._targets[name]
            except KeyError:
                raise TargetNotFound(name) from None

    def repository_storage(self, target: BackupTarget) -> list[tuple[Member, str, str]]:
        """Runtime attachments only; never change the persisted target or agent payload.

        Paths use each node's mount, not the manager's filesystem. The deepest
        containing pool wins, so a nested local mount cannot inherit a shared parent.
        """
        if target.type not in (TargetType.LOCAL, TargetType.USB):
            return []
        attachments = []
        path = Path(os.path.normpath(target.path or f"{LOCAL_ROOT}/{target.name}"))
        for member in self._cluster.compute_members():
            try:
                matches = []
                for pool in member.driver.list_pools():
                    if not pool.active:
                        continue
                    root = member.driver.pool_path(pool.name)
                    under = root and path.is_relative_to(Path(os.path.normpath(root)))
                    if under or target.pool == pool.name:
                        matches.append((len(Path(root).parts) if under else 0, pool))
                if matches:
                    _, pool = max(matches, key=lambda row: row[0])
                    identity, scope = storage_identity(member.name, pool)
                    attachments.append((member, identity, scope))
            except (NodeUnavailable, NotImplementedError, OSError):
                continue
        return attachments

    def effective_shared(self, target: BackupTarget) -> bool:
        return target.shared or any(
            scope == "shared" for _, _, scope in self.repository_storage(target)
        )

    def _repository_members(self, target: BackupTarget) -> list[Member]:
        attachments = self.repository_storage(target)
        shared_id = next((sid for _, sid, scope in attachments if scope == "shared"), None)
        if shared_id:
            return [m for m, sid, _ in attachments if sid == shared_id]
        return self._cluster.compute_members()

    def _restore_member(self, target: BackupTarget, node: str | None) -> Member:
        members = self._repository_members(target)
        if node:
            member = next((m for m in members if m.name == node), None)
            if member is None:
                raise ValueError(f"node {node!r} cannot access this shared repository")
            return member
        if not members:
            raise NodeUnavailable("no compute node is available")
        return members[0]

    def add_target(self, target: BackupTarget) -> BackupTarget:
        target.validate()
        with self._lock:
            if target.name in self._targets:
                raise VMExists(f"a backup target named {target.name!r} already exists")
            self._targets[target.name] = target
            self._save()
        return target

    def set_immutability(self, name: str, days: int) -> BackupTarget:
        """Lock period for new restore points; points already locked keep their date."""
        if type(days) is not int or not 0 <= days <= 36500:
            raise ValueError("immutability days must be 0-36500")
        with self._lock:
            target = self.target(name)
            target.immutability_days = days
            self._save()
        return target

    def remove_target(self, name: str) -> None:
        """Forget the target. Backups already on it stay where they are."""
        with self._lock:
            self.target(name)
            users = [
                p.name
                for p in self._policies.values()
                if name in (p.target, p.copy_target, p.archive_target)
            ]
            if users:
                raise ValueError(f"backup policies {users} still use target {name!r}")
            del self._targets[name]
            self._save()

    # Policies

    def policies(self) -> list[Policy]:
        with self._lock:
            return list(self._policies.values())

    def add_policy(self, policy: Policy) -> Policy:
        policy.validate()
        with self._lock:
            self._validate_policy_targets(policy)
            if policy.name in self._policies:
                raise VMExists(f"a backup policy named {policy.name!r} already exists")
            policy.created = policy.created or self._clock().isoformat()
            self._policies[policy.name] = policy
            self._save()
        return policy

    def _validate_policy_targets(self, policy: Policy) -> None:
        self.target(policy.target)
        for name in (policy.copy_target, policy.archive_target):
            if name:
                self.target(name)
        identities = [
            repository_identity(self.target(n))
            for n in (policy.target, policy.copy_target, policy.archive_target)
            if n
        ]
        if len(set(identities)) != len(identities):
            raise ValueError("Primary, copy and archive cannot alias the same repository")

    def update_policy(self, name: str, policy: Policy) -> Policy:
        """Replace future-run settings while retaining schedule identity and history."""
        with self._lock:
            current = self._policies.get(name)
            if current is None:
                raise PolicyNotFound(name)
            if policy.name != name:
                raise ValueError("The schedule name cannot be changed")
            policy.validate()
            self._validate_policy_targets(policy)
            updated = replace(policy, last_run=current.last_run, created=current.created)
            self._policies[name] = updated
            try:
                self._save()
            except Exception:
                self._policies[name] = current
                raise
            return updated

    def rename_vm(self, old: str, new: str) -> None:
        """Policies that name the VM follow its new name."""
        with self._lock:
            changed = False
            for policy in self._policies.values():
                if old in policy.vms:
                    policy.vms = [new if v == old else v for v in policy.vms]
                    changed = True
            if changed:
                self._save()

    def remove_policy(self, name: str) -> None:
        with self._lock:
            if name not in self._policies:
                raise PolicyNotFound(name)
            del self._policies[name]
            self._save()

    def tick(self) -> list[Job]:
        """Start the jobs of every policy that is due. The manager calls this every minute."""
        if os.path.exists("/opt/ibhics/.backup-upgrade-in-progress"):
            return []
        now = self._clock()
        jobs = []
        for job in self.jobs():
            if (
                job.state != "retry_wait"
                or not job.retry_at
                or now < datetime.fromisoformat(job.retry_at)
            ):
                continue
            policy = self._policies.get(job.policy)
            if not policy or not policy.enabled:
                job.state, job.retry_at = "cancelled", None
                with self._lock:
                    self._save()
                continue
            job.attempt += 1
            try:
                if job.entity_type == "container":
                    member = self._cluster.member(job.node)
                    vm = member.driver.containers().get(job.vm_uuid.removeprefix("ct:"))
                    entity_id = job.vm_uuid
                else:
                    member, vm = self._cluster.find_vm(job.vm_uuid)
                    entity_id = vm.uuid
            except Exception:
                self._retry_failed(job, policy)
                continue
            job.retry_at = None
            self._backup_job(
                member,
                entity_id,
                vm.spec.name,
                policy.target,
                policy.keep_last,
                policy.name,
                settings=policy,
                existing=job,
            )
            jobs.append(job)
        for policy in self.policies():
            if policy.due(now) and not any(
                j.policy == policy.name and j.state in ("queued", "running", "retry_wait")
                for j in self.jobs()
            ):
                jobs.extend(self.run_policy(policy.name, now, scheduled=True))
        return jobs

    def run_policy(self, name: str, now: datetime | None = None, scheduled=False) -> list[Job]:
        with self._lock:
            policy = self._policies.get(name)
            if policy is None:
                raise PolicyNotFound(name)
            policy.last_run = (now or self._clock()).isoformat()
            self._save()
        jobs = []
        if policy.entity_type == "container":
            found = set()
            for member in self._cluster.compute_members():
                for ct in member.driver.containers().list():
                    if policy.vms and ct.spec.name not in policy.vms:
                        continue
                    if ct.spec.name in found:
                        raise ValueError("Ambiguous container ownership; refresh inventory first")
                    found.add(ct.spec.name)
                    jobs.append(
                        self._backup_job(
                            member,
                            f"ct:{ct.spec.name}",
                            ct.spec.name,
                            policy.target,
                            policy.keep_last,
                            policy.name,
                            settings=policy,
                            scheduled=scheduled,
                        )
                    )
            return jobs
        for member, vm in self._cluster.all_vms():
            if vm.spec.recycled or vm.spec.template:
                continue  # deleted, or never changes
            if not policy.vms or vm.spec.name in policy.vms:
                if any(d.resource for d in vm.spec.disks):
                    raise ValueError(f"{vm.spec.name}: distributed disk backup: not supported yet")
                jobs.append(
                    self._backup_job(
                        member,
                        vm.uuid,
                        vm.spec.name,
                        policy.target,
                        policy.keep_last,
                        policy.name,
                        settings=policy,
                        scheduled=scheduled,
                    )
                )
        return jobs

    @contextmanager
    def _using(self, target: BackupTarget, wait: bool) -> Iterator[None]:
        lock = self._target_locks[target.name]
        if not lock.acquire(blocking=wait):
            raise RepositoryBusy(f"a job is using target {target.name!r}; try again when it ends")
        try:
            yield
        finally:
            lock.release()

    # Jobs

    def jobs(self) -> list[Job]:
        with self._lock:
            return list(reversed(self._jobs))

    def cancel(self, job_id: str) -> Job:
        with self._lock:
            job = next((j for j in self._jobs if j.id == job_id), None)
            if job is None:
                raise ValueError("Backup job not found")
            if job.kind != "backup" or job.state not in ("queued", "running", "retry_wait"):
                raise ValueError("Only queued, running or retrying backups can be cancelled")
            if job.report or job.progress.get("phase") in ("committing", "complete"):
                raise ValueError("Restore point is already being saved; wait for completion")
            job.cancel_requested, job.retry_at = True, None
            job.step = "Cancellation requested; waiting for safe cleanup"
            if job.state in ("queued", "retry_wait"):
                job.state, job.finished, job.error = "cancelled", self._clock().isoformat(), None
                job.step = "Cancelled by operator"
            self._save()
        if job.state == "running" and job.vm_uuid:
            try:
                self._cluster.member(job.node).backups.cancel_backup(job.vm_uuid, job.target)
            except Exception:
                # Keep the request pending; the observer retries until the worker acknowledges.
                pass
        return job

    @contextmanager
    def _backup_lock(self, job, lock):
        while not lock.acquire(timeout=0.25):
            if job.cancel_requested:
                raise BackupCancelled("Cancelled by operator")
        try:
            if job.cancel_requested:
                raise BackupCancelled("Cancelled by operator")
            yield
        finally:
            lock.release()

    def start_backup(
        self, uuid: str, target_name: str, keep_last: int | None = None, mode="incremental"
    ) -> Job:
        self.target(target_name)
        member, vm = self._cluster.find_vm(uuid)
        if any(d.resource for d in vm.spec.disks):
            raise ValueError("Distributed disk backup: not supported yet")
        return self._backup_job(member, uuid, vm.spec.name, target_name, keep_last, None, mode)

    def start_container_backup(self, member, name, target, allow_stop=False, keep_last=None):
        self.target(target)
        return self._backup_job(
            member,
            f"ct:{name}",
            name,
            target,
            keep_last,
            None,
            "container_stop" if allow_stop else "active_full",
        )

    def start_container_restore(
        self, target_name, backup_id, name, node=None, pool=None, source_node=None
    ):
        self._cluster.require_quorum()
        target = self.target(target_name)
        if self.effective_shared(target):
            member = self._restore_member(target, node)
        else:
            if not source_node or (node and node != source_node):
                raise ValueError("A local repository must be restored on its source node")
            member = self._cluster.member(source_node)
        self._cluster.require_in_service(member)
        job = self._new_job("restore", target_name, name, member.name, None)
        job.entity_type = "container"

        def work():
            with self._using(target, wait=True), self.vm_busy(f"ct:{name}"):
                job.step = "Restoring container filesystem into destination pool"
                restored = member.backups.restore_container(target, backup_id, name, pool)
                job.report = {
                    "entity_type": "container",
                    "reason": "Restored stopped; review network settings before starting",
                }
                job.step, job.percent = "Container restored stopped", 100
                return restored.spec.name

        self._submit(job, work)
        return job

    def _backup_job(
        self,
        member: Member,
        uuid: str,
        vm_name: str,
        target_name: str,
        keep_last: int | None,
        policy: str | None,
        mode="incremental",
        settings: Policy | None = None,
        scheduled=False,
        existing: Job | None = None,
    ) -> Job:
        job = existing or self._new_job("backup", target_name, vm_name, member.name, policy)
        job.node, job.target = member.name, target_name
        job.vm_uuid = uuid
        job.entity_type = "container" if uuid.startswith("ct:") else "vm"
        job.scheduled = scheduled or job.scheduled

        def work() -> str:
            target = self.target(target_name)
            p = settings
            now = self._clock()
            date = now.date().isoformat()

            def due(kind, day):
                return (
                    day == now.weekday()
                    and self._maintenance.get(f"{policy}/{uuid}/{kind}") != date
                )

            full = bool(p and due("full", p.full_weekday))
            targets = (
                [target] + [self.target(n) for n in (p.copy_target, p.archive_target) if n]
                if p
                else [target]
            )
            job.step = "Waiting for repository or VM lock"
            with ExitStack() as stack:
                stack.enter_context(self._backup_lock(job, self.vm_busy(uuid)))
                job.step = "Waiting for node backup worker"
                selected = "active_full" if full else p.mode if p else mode
                if uuid.startswith("ct:") and p:
                    selected = "container_stop" if p.allow_stop else "active_full"
                done = threading.Event()
                requested_at = time.time()

                def watch():
                    while not done.wait(PROGRESS_POLL):
                        try:
                            if job.cancel_requested:
                                member.backups.cancel_backup(uuid, target.name)
                            status = member.backups.backup_progress(uuid, target.name)
                            if (
                                not status
                                or status.get("started_at", 0) < requested_at - 1
                                or status.get("state") != "running"
                            ):
                                continue
                            job.progress = status
                            job.step = (
                                "Cancellation requested; waiting for safe cleanup"
                                if job.cancel_requested
                                else status.get("step", job.step)
                            )
                            job.percent = status.get("percent")
                        except Exception:
                            # Progress is observational; losing it must not abort a backup.
                            continue

                watcher = threading.Thread(
                    target=watch, daemon=True, name=f"backup-progress-{job.id}"
                )
                watcher.start()
                try:
                    if job.cancel_requested:
                        raise BackupCancelled("Cancelled by operator")
                    with self._backup_lock(
                        job,
                        self._target_locks[target.name]
                        if target.exclusive
                        else self._target_locks[target.name].backup,
                    ):
                        info = member.backups.backup(uuid, target, selected)
                finally:
                    done.set()
                # Release shared admission before acquiring maintenance locks: never
                # upgrade while another backup may be doing the same thing.
                if p or keep_last:
                    for t in sorted(targets, key=lambda t: t.name):
                        stack.enter_context(self._using(t, wait=True))
                job.report = asdict(info)
                if full:
                    self._maintenance[f"{policy}/{uuid}/full"] = date
                if p and due("synthetic", p.synthetic_weekday):
                    job.step = "Building independent synthetic full"
                    synthetic = self._new_job(
                        "synthetic_full", target.name, vm_name, member.name, policy
                    )
                    synthetic.state = "running"
                    try:
                        info = member.backups.synthetic_full(target, info.id)
                        synthetic.report = asdict(info)
                        synthetic.result, synthetic.state, synthetic.percent = info.id, "done", 100
                        job.report["synthetic_full_id"] = info.id
                    except Exception as exc:
                        synthetic.state, synthetic.error = "failed", str(exc)
                        raise
                    finally:
                        synthetic.finished = self._clock().isoformat()
                    self._maintenance[f"{policy}/{uuid}/synthetic"] = date
                if p and p.copy_target:
                    job.step = "Copying restore point to secondary repository"
                    destination = self.target(p.copy_target)
                    self._followup(job, "backup_copy", member, target, destination, info)
                    member.backups.prune(destination, vm_name, p.copy_keep_last)
                if p and p.archive_target and due("archive", p.archive_weekday):
                    job.step = "Archiving independent full restore point"
                    destination = self.target(p.archive_target)
                    self._followup(job, "archive", member, target, destination, info)
                    member.backups.prune(
                        destination,
                        vm_name,
                        1,
                        p.archive_keep_weekly,
                        p.archive_keep_monthly,
                        p.archive_keep_yearly,
                    )
                    self._maintenance[f"{policy}/{uuid}/archive"] = date
                if keep_last:
                    member.backups.prune(
                        target,
                        vm_name,
                        keep_last,
                        p.keep_weekly if p else 0,
                        p.keep_monthly if p else 0,
                        p.keep_yearly if p else 0,
                    )
                if p and p.verify_after_backup:
                    job.step = "Waiting for isolated boot verification"
                    with self._verify_lock:
                        verification = self._new_job(
                            "verify", target.name, vm_name, member.name, policy
                        )
                        verification.state = "running"
                        try:
                            result = member.backups.verify(
                                target, info.id, p.verify_pool, p.verify_timeout
                            )
                            job.report["verification"] = result
                            job.report["verified"] = result["verified"]
                            verification.report = result
                            verification.state = {
                                "passed": "done",
                                "failed": "failed",
                                "skipped": "skipped",
                            }[result["verified"]]
                            verification.error = (
                                None if verification.state == "done" else result["reason"]
                            )
                            verification.result = info.id
                        except Exception as exc:
                            verification.state, verification.error = "failed", str(exc)
                            job.report["verification"] = {"verified": "failed", "reason": str(exc)}
                        finally:
                            verification.finished = self._clock().isoformat()
                            if verification.state == "failed":
                                self.notify(
                                    "critical",
                                    "verify",
                                    f"Verification failed: {vm_name}",
                                    f"verify:{target_name}:{vm_name}",
                                )
                job.step = (
                    "Complete — suspicious data change; review restore point"
                    if info.suspicious
                    else "Complete"
                )
                if info.suspicious:
                    self.notify(
                        "warning",
                        "anomaly",
                        f"Suspicious restore point: {vm_name}",
                        f"anomaly:{target_name}:{vm_name}",
                    )
                job.percent = 100
                with self._lock:
                    self._save()
            return info.id

        self._submit(job, work)
        return job

    def _followup(self, parent, kind, member, source, destination, info):
        child = self._new_job(kind, destination.name, info.vm_name, member.name, parent.policy)
        child.state = "running"
        try:
            copied = member.backups.copy(source, destination, info.id, kind == "archive")
            child.state, child.result, child.percent = "done", copied.id, 100
            child.report = asdict(copied)
            return copied
        except Exception as exc:
            child.state, child.error = "failed", str(exc)
            raise
        finally:
            child.finished = self._clock().isoformat()

    def start_repository_job(
        self, target_name, backup_id, node=None, destination=None, archive=False
    ):
        target = self.target(target_name)
        dest = self.target(destination) if destination else None
        if dest and dest.name == target.name:
            raise ValueError("Choose a different destination repository")
        if not self.effective_shared(target) and not node:
            raise ValueError("Specify the node holding this local backup")
        member = self._restore_member(target, node)
        vm_name, _ = parse_id(backup_id)
        kind = "archive" if archive else "backup_copy" if dest else "synthetic_full"
        job = self._new_job(kind, destination or target_name, vm_name, member.name, None)

        def work():
            with ExitStack() as stack:
                for t in sorted([target, dest] if dest else [target], key=lambda t: t.name):
                    stack.enter_context(self._using(t, wait=True))
                job.step = "Verifying backup chunks"
                info = (
                    member.backups.copy(target, dest, backup_id, archive)
                    if dest
                    else (member.backups.synthetic_full(target, backup_id))
                )
                job.step = (
                    "Complete — suspicious data change; review restore point"
                    if info.suspicious
                    else "Complete"
                )
                job.percent = 100
                job.report = asdict(info)
                return info.id

        self._submit(job, work)
        return job

    def start_restore(
        self,
        target_name: str,
        backup_id: str,
        name: str | None = None,
        node: str | None = None,
        pool: str | None = None,
        source_node: str | None = None,
        *,
        recovery: bool = False,
    ) -> Job:
        target = self.target(target_name)
        vm_name, _ = parse_id(backup_id)
        new_name = name or vm_name
        if any(vm.spec.name == new_name for _, vm in self._cluster.all_vms()):
            raise VMExists(
                f"VM named {new_name!r} already exists; restore under another name or delete it"
            )
        if self.effective_shared(target):
            member = self._restore_member(target, node)
        else:
            # A local target lives on one node's disk, so the VM comes back on that node.
            if not source_node:
                raise ValueError("say which node holds this backup (source_node)")
            member = self._cluster.member(source_node)
        job = self._new_job(
            "recovery" if recovery else "restore", target_name, new_name, member.name, None
        )

        def work() -> str:
            with self._using(target, wait=True):
                started = time.monotonic()
                job.step = "Reconstructing deduplicated disks into pool"
                vm = member.backups.restore(target, backup_id, name, pool)
                if recovery:
                    member.driver.start_vm(vm.uuid)
                    job.report = {
                        "recovery_mode": "full_restore_then_boot",
                        "instant": False,
                        "finalize_required": False,
                        "elapsed_seconds": round(time.monotonic() - started, 3),
                        "reason": "Chunk repository requires full reconstruction before boot",
                    }
                return vm.uuid

        self._submit(job, work)
        return job

    def vm_busy(self, uuid: str) -> threading.Lock:
        with self._lock:
            return self._vm_locks.setdefault(uuid, threading.Lock())

    def run_task(self, kind: str, detail: str, vm_name: str, node: str, uuid: str, work,
                 progress: Callable[[], dict] | None = None):  # fmt: skip
        """Run a short VM task (snapshot, restore, delete snapshot) now, in this request,
        after any backup or snapshot of the same VM; it is listed in Tasks like a job.
        With `progress` (returns {"step", "percent"}), the job shows how far it got."""
        job = self._new_job(kind, detail, vm_name, node, None)
        job.state = "running"
        done = threading.Event()
        if progress is not None:

            def watch() -> None:
                while not done.wait(PROGRESS_POLL):
                    try:
                        now = progress() or {}
                    except Exception:  # noqa: BLE001 - progress is best effort
                        continue
                    job.step = str(now.get("step", job.step))
                    job.percent = now.get("percent", job.percent)

            threading.Thread(target=watch, daemon=True).start()
        try:
            with self.upgrade_guard(), self.vm_busy(uuid):
                result = work()
            if kind == "ct-migrate" and isinstance(result, dict):
                job.result = result.get("result", "")
            job.state = "done"
            return result
        except Exception as exc:
            job.error = f"{type(exc).__name__}: {exc}"
            job.state = "failed"
            raise
        finally:
            done.set()
            job.finished = self._clock().isoformat()

    def _new_job(self, kind, target, vm, node, policy) -> Job:
        job = Job(
            id=str(next(self._ids)),
            kind=kind,
            target=target,
            vm=vm,
            node=node,
            policy=policy,
            created=self._clock().isoformat(),
        )
        with self._lock:
            self._jobs.append(job)
        return job

    def upgrade_guard(self):
        return upgrade_guard(self.guard_path)

    def _notice_details(self, job):
        finished = job.finished or self._clock().isoformat()
        elapsed = max(
            0,
            (
                datetime.fromisoformat(finished) - datetime.fromisoformat(job.created)
            ).total_seconds(),
        )
        return {
            "vm": job.vm,
            "entity_type": job.entity_type,
            "node": job.node,
            "target": job.target,
            "policy": job.policy,
            "started": job.created,
            "finished": finished,
            "duration": f"{int(elapsed // 60)}m {int(elapsed % 60)}s",
            "error": job.error,
            "report": job.report,
        }

    def _retry_failed(self, job, policy):
        if job.scheduled and policy and job.attempt < policy.retries:
            when = self._clock() + timedelta(minutes=policy.retry_delay_minutes)
            job.state, job.retry_at = "retry_wait", when.isoformat()
            job.step = f"Retry {job.attempt + 1}/{policy.retries} at {when:%H:%M}"
        else:
            job.state, job.retry_at = "failed", None
            job.finished = self._clock().isoformat()
            self.record_backup(job)
            self.notify(
                "critical",
                "backup",
                f"Backup failed: {job.vm}",
                f"backup:{job.target}:{job.vm}",
                details=self._notice_details(job),
            )
        with self._lock:
            self._save()

    def _submit(self, job: Job, work: Callable[[], str]) -> None:
        with self._lock:
            job.state, job.finished = "queued", None
            self._save()

        def run() -> None:
            if job.cancel_requested:
                return
            job.state = "running"
            previous = next(
                (
                    j
                    for j in self.jobs()
                    if j is not job
                    and j.kind == "backup"
                    and j.vm == job.vm
                    and j.target == job.target
                ),
                None,
            )
            recovered = job.attempt > 0 or (previous is not None and previous.state == "failed")
            try:
                with self._lock:
                    self._save()
                with self.upgrade_guard():
                    job.result = work()
                job.state, job.error, job.retry_at = "done", None, None
                if job.kind in ("backup", "restore", "recovery"):
                    publish(
                        self,
                        "backup.succeeded" if job.kind == "backup" else "restore.succeeded",
                        f"{job.kind.title()} completed: {job.vm}",
                        f"{job.kind}:{job.id}",
                        details=self._notice_details(job),
                    )
                if job.kind == "backup" and recovered:
                    self.notify(
                        "info",
                        "backup",
                        f"Backup recovered: {job.vm}",
                        f"backup:{job.target}:{job.vm}",
                        details=self._notice_details(job),
                    )
            except BackupCancelled:
                job.state, job.retry_at, job.error = "cancelled", None, None
                job.step = "Cancelled by operator"
                job.percent = None
                self.record_backup(job)
            except Exception as exc:
                job.error = f"{type(exc).__name__}: {exc}"
                job.state = "failed"
                if job.kind == "backup":
                    self._retry_failed(job, self._policies.get(job.policy))
                elif job.kind in ("restore", "recovery"):
                    publish(
                        self,
                        "restore.failed",
                        f"Restore failed: {job.vm}",
                        f"restore:{job.id}",
                        details=self._notice_details(job),
                    )
                elif job.kind == "verify":
                    self.notify(
                        "critical",
                        "verify",
                        f"Verification failed: {job.vm}",
                        f"verify:{job.target}:{job.vm}",
                    )
            job.finished = self._clock().isoformat()
            if job.kind == "backup" and job.state == "done":
                self.record_backup(job)
            with self._lock:
                self._save()

        self._executor.submit(run)

    def check_rpo(self):
        now = self._clock()
        for policy in self.policies():
            if not policy.enabled:
                continue
            limit = timedelta(hours=policy.rpo_hours or 2 * (policy.every_hours or 24))
            try:
                points = [point for _, point in self.list_backups(policy.target)]
                names = policy.vms or sorted(
                    {
                        vm.spec.name
                        for _, vm in self._cluster.all_vms()
                        if not vm.spec.recycled and not vm.spec.template
                    }
                    | {point.vm_name for point in points}
                )
            except Exception:
                self.notify(
                    "critical",
                    "rpo",
                    f"Cannot check restore points: {policy.name}",
                    f"rpo-check:{policy.name}",
                )
                continue
            for name in names:
                recent = [
                    point
                    for point in points
                    if point.vm_name == name
                    and not point.suspicious
                    and getattr(point, "verified", "skipped") != "failed"
                    and now - datetime.fromisoformat(point.created) < limit
                ]
                if not recent:
                    self.notify(
                        "critical",
                        "rpo",
                        f"RPO exceeded: {name} ({policy.name})",
                        f"rpo:{policy.name}:{name}",
                    )

    # Backups on a target

    def list_backups(self, target_name: str) -> list[tuple[str | None, BackupInfo]]:
        target = self.target(target_name)
        if self.effective_shared(target):
            last_error = None
            with self._using(target, wait=False):
                for member in self._repository_members(target):
                    try:
                        return [
                            (None, b)
                            for b in {b.id: b for b in member.backups.list(target)}.values()
                        ]
                    except (NodeUnavailable, TargetUnavailable, OSError) as exc:
                        last_error = exc
            raise last_error or NodeUnavailable("no compute node is available")
        result, errors = [], []
        with self._using(target, wait=False):
            for member in self._cluster.compute_members():
                try:
                    result.extend((member.name, b) for b in member.backups.list(target))
                except NodeUnavailable as exc:
                    member.last_error = str(exc)
                except TargetUnavailable as exc:
                    errors.append(exc)  # e.g. the USB disk is plugged into another node
        if errors and not result:
            raise errors[0]
        return result

    def usage(self, target_name):
        target = self.target(target_name)
        shared = self.effective_shared(target)
        identities = {
            m.name: sid for m, sid, scope in self.repository_storage(target) if scope == "shared"
        }
        results = []
        for member in self._repository_members(target):
            try:
                row = {"node": member.name, **member.backups.usage(target)}
                if member.name in identities:
                    row["storage_id"] = identities[member.name]
                    path = Path(os.path.normpath(target.path or f"{LOCAL_ROOT}/{target.name}"))
                    roots = [
                        Path(root)
                        for p in member.driver.list_pools()
                        if (root := member.driver.pool_path(p.name))
                        and path.is_relative_to(Path(root))
                    ]
                    relative = (
                        path.relative_to(max(roots, key=lambda r: len(r.parts))) if roots else path
                    )
                    row["repository_id"] = f"{row['storage_id']}:{relative}"
                results.append(row)
                if shared:
                    return [row]
            except (NodeUnavailable, TargetUnavailable, OSError) as exc:
                results.append({"node": member.name, "error": str(exc)})
        return results[:1] if shared else results

    def evidence(self, target_name, backup_id, node=None):
        target = self.target(target_name)
        if self.effective_shared(target):
            members = self._repository_members(target)
            if not members:
                raise NodeUnavailable("no compute node is available")
            member = members[0]
        else:
            if not node:
                raise ValueError("say which node holds this backup (node)")
            member = self._cluster.member(node)
        return member.backups.evidence(target, backup_id)

    def delete_backup(self, target_name: str, backup_id: str, node: str | None = None) -> None:
        target = self.target(target_name)
        if self.effective_shared(target):
            members = self._repository_members(target)
            if not members:
                raise NodeUnavailable("no compute node is available")
            member = members[0]
        else:
            if not node:
                raise ValueError("say which node holds this backup (node)")
            member = self._cluster.member(node)
        with self._using(target, wait=False):
            member.backups.delete(target, backup_id)

    # Persistence: targets hold credentials, so the file is readable by root only.

    def load(self) -> None:
        if not self._state_path or not self._state_path.exists():
            return
        data = json.loads(self._state_path.read_text())
        with self._lock:
            self._maintenance = data.get("maintenance", {})
            self._jobs.clear()
            for entry in data.get("jobs", []):
                job = Job(**entry)
                if job.state in ("running", "queued"):
                    job.state = "failed"
                    job.error = "Manager restarted; verify the node before retrying this job"
                self._jobs.append(job)
            self._ids = itertools.count(1 + max((int(j.id) for j in self._jobs), default=0))
            for entry in data.get("targets", []):
                target = BackupTarget.from_dict(entry)
                self._targets[target.name] = target
            for entry in data.get("policies", []):
                policy = Policy(**entry)
                self._policies[policy.name] = policy

    def _save(self) -> None:
        if not self._state_path:
            return
        data = {
            "targets": [t.to_dict() for t in self._targets.values()],
            "policies": [asdict(p) for p in self._policies.values()],
            "maintenance": self._maintenance,
            "jobs": [asdict(j) for j in self._jobs],
        }
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
        tmp.replace(self._state_path)
