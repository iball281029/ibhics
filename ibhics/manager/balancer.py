"""Conservative, shared-storage VM balancing, using the normal migration checks."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import threading
import time
import uuid as ids
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from ..cluster import NodeUnavailable
from ..hypervisor import InvalidState, VMState
from .events import publish

THRESHOLDS = {"low": 30, "medium": 20, "high": 12}
WINDOW = 600
WARMUP = 300
MAX_GAP = 90  # Missing heartbeats must not turn an old observation into a trend.


class LoadBalancer:
    def __init__(
        self,
        cluster,
        migrations,
        ha=None,
        state_path: Path | None = None,
        clock: Callable[[], float] | None = None,
        wall: Callable[[], datetime] = lambda: datetime.now().astimezone(),
    ):
        self._cluster, self._migrations = cluster, migrations
        self._path = state_path
        self._clock = clock or getattr(cluster, "_clock", time.monotonic)
        self._wall = wall
        self._lock = threading.RLock()
        self.mode, self.sensitivity = "off", "medium"
        self.no_move: set[str] = set()
        self.keep_apart: list[dict] = []
        self.events: list[dict] = []
        self._history: dict[str, list[tuple[float, float]]] = {}
        self._nodes: dict[str, dict] = {}
        self._cooldown: dict[str, float] = {}
        self._next_move = 0.0
        self._pending: dict[str, dict] = {}
        self.recommendation = None
        self.reason = "Collecting five minutes of load data"
        self._load()
        self._publish_snapshot()
        if ha is not None:
            ha.avoid = self.conflicts

    def configure(self, mode=None, sensitivity=None):
        with self._lock:
            if mode is not None and mode not in ("off", "suggest", "auto"):
                raise ValueError("mode must be off, suggest or auto")
            if sensitivity is not None and (
                not isinstance(sensitivity, str) or sensitivity not in THRESHOLDS
            ):
                raise ValueError("sensitivity must be low, medium or high")
            self._cluster.require_quorum()
            self.mode = mode if mode is not None else self.mode
            self.sensitivity = sensitivity if sensitivity is not None else self.sensitivity
            self._invalidate()
            self._save()

    def set_no_move(self, uuid, enabled):
        if not isinstance(enabled, bool):
            raise ValueError("no_move must be a boolean")
        self._cluster.require_quorum()
        self._cluster.find_vm(uuid)
        with self._lock:
            (self.no_move.add if enabled else self.no_move.discard)(uuid)
            self._invalidate()
            self._save()

    def add_rule(self, name, vms):
        if not isinstance(name, str) or not name.strip() or len(name) > 80:
            raise ValueError("rule name must be 1–80 characters")
        if not isinstance(vms, list) or not all(isinstance(u, str) for u in vms):
            raise ValueError("vms must be a list of VM UUIDs")
        vms = list(dict.fromkeys(vms))
        if len(vms) < 2:
            raise ValueError("choose at least two different VMs")
        self._cluster.require_quorum()
        for u in vms:
            self._cluster.find_vm(u)
        with self._lock:
            rule = {"id": ids.uuid4().hex, "name": name.strip(), "vms": vms}
            self.keep_apart.append(rule)
            self._invalidate()
            self._save()
            return dict(rule)

    def remove_rule(self, rule_id):
        self._cluster.require_quorum()
        with self._lock:
            if not any(r["id"] == rule_id for r in self.keep_apart):
                raise ValueError("no such keep-apart rule")
            self.keep_apart = [r for r in self.keep_apart if r["id"] != rule_id]
            self._invalidate()
            self._save()

    def conflicts(self, uuid, node):
        """Fail closed on unreadable destinations; HA can still use its fallback."""
        with self._lock:
            peers = {u for r in self.keep_apart if uuid in r["vms"] for u in r["vms"]} - {uuid}
        if not peers:
            return False
        try:
            return any(v.uuid in peers for v in self._cluster.member(node).driver.list_vms())
        except Exception:
            return True

    def sample(self):
        with self._lock:
            now, nodes = self._clock(), {}
            for m in self._cluster.compute_members():
                if m.maintenance:
                    continue
                try:
                    summary = m.driver.host_system().summary()
                    if (
                        not math.isfinite(summary.cpu_percent)
                        or not 0 <= summary.cpu_percent <= 100
                        or summary.memory_mb <= 0
                        or summary.threads <= 0
                    ):
                        raise ValueError("incomplete host load")
                    vms = m.driver.list_vms()
                    used = sum(
                        v.spec.memory_mb
                        for v in vms
                        if v.state in (VMState.RUNNING, VMState.PAUSED)
                    )
                except Exception:
                    self._history.pop(m.name, None)
                    continue
                history = self._history.setdefault(m.name, [])
                if history and now - history[-1][0] > MAX_GAP:
                    history.clear()
                history[:] = [(at, cpu) for at, cpu in history if at >= now - WINDOW]
                if history and history[-1][0] == now:
                    history[-1] = (now, summary.cpu_percent)
                else:
                    history.append((now, summary.cpu_percent))
                cpu = sum(c for _, c in history) / len(history)
                mem = 100 * used / summary.memory_mb
                nodes[m.name] = {
                    "cpu": cpu,
                    "mem": mem,
                    "load": max(cpu, mem),
                    "samples": len(history),
                    "seconds": now - history[0][0],
                    "at": now,
                    "memory_mb": summary.memory_mb,
                    "threads": summary.threads,
                }
            self._history = {n: h for n, h in self._history.items() if n in nodes}
            self._nodes = nodes
            self._publish_snapshot()

    def _ready(self, nodes=None):
        nodes = self._nodes if nodes is None else nodes
        if not self._cluster.has_quorum():
            return "No quorum: balancing is paused"
        usable = [m for m in self._cluster.compute_members() if not m.maintenance]
        if len(usable) < 2:
            return "At least two healthy compute nodes are needed"
        now = self._clock()
        if any(
            m.name not in nodes
            or now - nodes[m.name]["at"] > MAX_GAP
            or nodes[m.name]["seconds"] < WARMUP
            for m in usable
        ):
            return "Collecting five minutes of complete load data"
        # A node entering maintenance must disappear even before the next sample.
        return None

    def _candidates(self):
        nodes = {
            m.name: self._nodes[m.name]
            for m in self._cluster.compute_members()
            if not m.maintenance
        }
        before = {n: d["load"] for n, d in nodes.items()}
        spread = max(before.values()) - min(before.values())
        candidates, violations = [], False
        for source in sorted(nodes):
            member = self._cluster.member(source)
            try:
                vms = member.driver.list_vms()
            except Exception:
                return [], "VM inventory is unavailable"
            try:
                stats = member.driver.list_vm_stats()
            except Exception:
                stats = {}
            for vm in vms:
                broken = self.conflicts(vm.uuid, source)
                violations |= broken
                if (
                    vm.state != VMState.RUNNING
                    or vm.spec.template
                    or vm.uuid in self.no_move
                    or self._clock() < self._cooldown.get(vm.uuid, 0)
                ):
                    continue
                if not broken and spread <= THRESHOLDS[self.sensitivity]:
                    continue
                for target in sorted(nodes):
                    if target == source or self.conflicts(vm.uuid, target):
                        continue
                    if not broken and before[source] <= before[target]:
                        continue
                    try:
                        self._migrations.plan(vm.uuid, target, copy_storage=False)
                    except (InvalidState, NodeUnavailable):
                        continue
                    cpu = getattr(stats.get(vm.uuid), "cpu_pct", None)
                    # cpu_pct is normalized by the guest's vCPU count. With no stats,
                    # claim no CPU improvement, but allow a measurable RAM improvement.
                    cores = (
                        cpu * vm.spec.vcpus
                        if cpu is not None and math.isfinite(cpu) and cpu >= 0
                        else 0
                    )
                    after = dict(before)
                    for n, sign in ((source, -1), (target, 1)):
                        d = nodes[n]
                        after[n] = max(
                            max(0, d["cpu"] + sign * cores / d["threads"]),
                            max(0, d["mem"] + sign * 100 * vm.spec.memory_mb / d["memory_mb"]),
                        )
                    gap = max(after.values()) - min(after.values())
                    improvement = spread - gap
                    if not broken and improvement < 5:
                        continue
                    reason = (
                        f"Keep apart: moving {vm.spec.name} from {source} to {target} "
                        "separates VMs in the same rule."
                        if broken
                        else f"{source} is busier (CPU {nodes[source]['cpu']:.0f}%, "
                        f"memory {nodes[source]['mem']:.0f}%) than {target} "
                        f"({before[target]:.0f}%). Moving {vm.spec.name} "
                        f"({vm.spec.memory_mb / 1024:g} GB) evens them out to about "
                        f"{gap:.0f}% apart."
                    )
                    rec = {
                        "uuid": vm.uuid,
                        "vm": vm.spec.name,
                        "from": source,
                        "to": target,
                        "reason": reason,
                        "before": before,
                        "after": after,
                    }
                    rec["id"] = hashlib.sha256(f"{vm.uuid}:{source}:{target}".encode()).hexdigest()[
                        :24
                    ]
                    candidates.append((broken, improvement, rec))
        candidates.sort(key=lambda c: (c[0], c[1]), reverse=True)
        reason = (
            "Keep-apart violation: no safe shared-storage move is available"
            if violations
            else f"Balanced: nodes are within {THRESHOLDS[self.sensitivity]} points"
            if spread <= THRESHOLDS[self.sensitivity]
            else "No eligible move improves the load difference by at least 5 points"
        )
        return [r for _, _, r in candidates], reason

    def recommend(self):
        with self._lock:
            self.reason = self._ready()
            self.recommendation = None
            if self.reason:
                self._publish_snapshot()
                return None
            candidates, self.reason = self._candidates()
            if candidates:
                self.recommendation = candidates[0]
                self.reason = ""
            self._publish_snapshot()
            return self.recommendation

    def _finish(self):
        jobs = {j.id: j for j in self._migrations.jobs()}
        for job_id, rec in list(self._pending.items()):
            job = jobs.get(job_id)
            if job is not None and job.state in ("queued", "running"):
                continue
            ok = job is not None and job.state == "done"
            event = {
                **rec,
                "job": job_id,
                "at": self._wall().isoformat(timespec="seconds"),
                "ok": ok,
                "error": job.error if job else "Migration job is no longer available",
            }
            self.events.append(event)
            del self.events[:-50]
            del self._pending[job_id]
            self._save()
            if ok:
                publish(
                    self,
                    "balance.moved",
                    f"Auto balance moved {rec['vm']} to {rec['to']}",
                    f"balance:{job_id}:{job.created}",
                )

    def tick(self):
        with self._lock:
            self.sample()
            self._finish()
            if self.mode == "off":
                self.recommendation, self.reason = None, "Auto balance is off"
                self._publish_snapshot()
                return
            rec = self.recommend()
            if (
                self.mode == "auto"
                and rec
                and not self._pending
                and self._clock() >= self._next_move
            ):
                self.apply(rec["id"])

    def apply(self, rec_id=None, uuid=None, node=None):
        with self._lock:
            self._finish()
            if self._pending:
                raise InvalidState("An Auto balance migration is still running")
            self.sample()
            reason = self._ready()
            if reason:
                raise InvalidState(reason)
            candidates, reason = self._candidates()
            rec = next(
                (
                    r
                    for r in candidates
                    if (r["id"] == rec_id if rec_id else r["uuid"] == uuid and r["to"] == node)
                ),
                None,
            )
            if rec is None:
                raise InvalidState("Recommendation is no longer valid: " + reason)
            job = self._migrations.start(
                rec["uuid"], rec["to"], copy_storage=False, reason="Auto balance"
            )
            now = self._clock()
            self._cooldown[rec["uuid"]] = now + 3600
            self._next_move = now + 600
            self._pending[job.id] = rec
            self.recommendation = None
            # Start a new observation period after a move; old source CPU measurements
            # cannot predict the load on its new host.
            self._history.clear()
            self._nodes.clear()
            self._save()
            self._finish()
            return job

    def _invalidate(self):
        self.recommendation = None
        self.reason = "Balance settings changed; waiting for the next load sample"
        self._publish_snapshot()

    def _publish_snapshot(self):
        # Writers hold _lock; readers only observe a complete, detached publication.
        self._snapshot = copy.deepcopy(
            {
                "settings": {
                    "mode": self.mode,
                    "sensitivity": self.sensitivity,
                    "no_move": sorted(self.no_move),
                    "keep_apart": self.keep_apart,
                },
                "nodes": self._nodes,
                "recommendation": self.recommendation,
                "reason": "Auto balance is off" if self.mode == "off" else self.reason,
                "events": list(reversed(self.events[-50:])),
            }
        )

    def status(self):
        snapshot = copy.deepcopy(self._snapshot)
        reason = self._ready(snapshot["nodes"]) if snapshot["settings"]["mode"] != "off" else None
        if reason:
            snapshot["recommendation"], snapshot["reason"] = None, reason
        return snapshot

    def _load(self):
        if not self._path or not self._path.exists():
            return
        data = json.loads(self._path.read_text())
        settings = data.get("settings", {})
        self.mode = settings.get("mode", "off")
        self.sensitivity = settings.get("sensitivity", "medium")
        if self.mode not in ("off", "suggest", "auto") or self.sensitivity not in THRESHOLDS:
            self.mode, self.sensitivity = "off", "medium"
        self.no_move = set(settings.get("no_move", []))
        self.keep_apart = settings.get("keep_apart", [])
        self.events = data.get("events", [])[-50:]
        now, wall = self._clock(), self._wall().timestamp()
        self._cooldown = {
            u: now + expiry - wall
            for u, expiry in data.get("cooldown", {}).items()
            if expiry > wall
        }
        self._next_move = now + max(0, data.get("next_move", 0) - wall)

    def _save(self):
        self._publish_snapshot()
        if not self._path:
            return
        now, wall = self._clock(), self._wall().timestamp()
        data = {
            "settings": {
                "mode": self.mode,
                "sensitivity": self.sensitivity,
                "no_move": sorted(self.no_move),
                "keep_apart": self.keep_apart,
            },
            "events": self.events[-50:],
            "cooldown": {
                u: wall + expiry - now for u, expiry in self._cooldown.items() if expiry > now
            },
            "next_move": wall + max(0, self._next_move - now),
        }
        tmp = self._path.with_suffix(".tmp")
        # Set permissions at creation: do not expose the temporary file before chmod.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as out:
            os.fchmod(out.fileno(), 0o600)
            json.dump(data, out)
        tmp.replace(self._path)
