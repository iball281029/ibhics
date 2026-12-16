"""LINSTOR VM disks, discovered automatically through authenticated compute agents."""

from __future__ import annotations

import json
import re
import subprocess
import uuid
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from pathlib import Path

from .base import InvalidState
from .domain_xml import META_NS, source_matches

CONFIG = Path("/etc/ibhics/distributed-disks.json")
POOL = "ibhv-virtualstorage"
OWNER = "Aux/ibhics-cluster-id"
POLICY = {
    "DrbdOptions/auto-quorum": "io-error",
    "DrbdOptions/auto-add-quorum-tiebreaker": "true",
    "DrbdOptions/Resource/quorum": "majority",
    "DrbdOptions/Resource/auto-promote": "yes",
    "DrbdOptions/Resource/on-no-quorum": "io-error",
    "DrbdOptions/Resource/on-no-data-accessible": "io-error",
    "DrbdOptions/Net/protocol": "C",
    "DrbdOptions/Net/allow-two-primaries": "no",
}


class ReplicasPending(InvalidState):
    """Quorum is safe, but the requested number of data copies is still syncing."""


def valid_resource(name):
    if not re.fullmatch(r"ibvm-[0-9a-f]{32}", name):
        raise InvalidState("Invalid distributed disk resource ID")
    return name


def disks_from_xml(definition):
    root = ET.fromstring(definition) if isinstance(definition, str) else definition
    result = []
    for entry in root.findall(f"metadata/{{{META_NS}}}vm/{{{META_NS}}}disk"):
        resource = entry.get("resource", "")
        if not resource:
            continue
        valid_resource(resource)
        dev = entry.get("dev")
        disk = next(
            (
                d
                for d in root.findall("devices/disk[@device='disk']")
                if d.find("target") is not None and d.find("target").get("dev") == dev
            ),
            None,
        )
        size = entry.get("virtual_size")
        if size is not None and (not size.isdecimal() or int(size) <= 0):
            raise InvalidState("Invalid distributed disk virtual size")
        if (
            disk is None
            or disk.find("source") is None
            or not source_matches(
                disk, f"/dev/drbd/by-res/{resource}/0", int(size) if size else None
            )
            or entry.get("pool") != "virtualstorage"
            or not entry.get("cluster_id")
        ):
            raise InvalidState("Distributed disk XML identity mismatch")
        result.append((resource, entry.get("cluster_id")))
    # A DRBD path without ownership metadata must never fall through to file handling.
    paths = [d.get("dev", "") for d in root.findall("devices/disk[@device='disk']/source")]
    if sum(p.startswith("/dev/drbd") for p in paths) != len(result):
        raise InvalidState("DRBD disk is missing distributed ownership metadata")
    return result


class Provider:
    def __init__(self, config=None, run=None):
        try:
            if config is None:
                from ..storage_distributed import discover_config

                config = json.loads(CONFIG.read_text()) if CONFIG.exists() else discover_config()
            self.config = config
        except (OSError, ValueError) as exc:
            raise InvalidState("Distributed disks are not configured on this compute") from exc
        self.run = subprocess.run if run is None else run
        self.cluster_id = str(uuid.UUID(self.config["cluster_id"]))
        self.node = self.config["node"]
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,62}", self.node):
            raise InvalidState("Invalid LINSTOR satellite name")
        if self.config["controller"] not in (
            "http://127.0.0.1:3370",
            "http://localhost:3370",
            "http://[::1]:3370",
        ):
            raise InvalidState("LINSTOR REST must stay on loopback; use the authenticated agent")

    def command(self, *args, machine=False):
        if self.config.get("agent"):
            from ..cluster.remote import AgentClient

            client = AgentClient(self.config["agent"], self.config["token"], timeout=190)
            try:
                response = client.request(
                    "POST",
                    "/virtual-storage/linstor",
                    json={"args": list(args), "machine": machine},
                )
                if response.status_code != 200:
                    raise InvalidState(
                        f"LINSTOR controller refused command: {response.text[-2000:]}"
                    )
                return response.json()["result"]
            finally:
                client._http.close()
        cmd = ["linstor", "--controllers", self.config["controller"]]
        if machine:
            cmd += ["--machine-readable"]
        done = self.run([*cmd, *args], capture_output=True, text=True, check=False, timeout=180)
        if done.returncode:
            raise InvalidState(f"LINSTOR command failed: {(done.stderr or done.stdout)[-2000:]}")
        if not machine:
            return done.stdout
        # LINSTOR emits one JSON table per CLI output section (as phase-1 does).
        payload = json.loads(done.stdout)
        if not isinstance(payload, list) or not payload or not isinstance(payload[0], list):
            raise InvalidState("Unexpected LINSTOR machine-readable response")
        return payload[0]

    def lookup(self, resource, cluster_id=None):
        valid_resource(resource)
        if cluster_id is not None and cluster_id != self.cluster_id:
            raise InvalidState("LINSTOR cluster identity mismatch")
        rows = self.command("resource-definition", "list", machine=True)
        row = next((r for r in rows if r["name"] == resource), None)
        if row is None or row.get("props", {}).get(OWNER) != self.cluster_id:
            raise InvalidState("Distributed disk missing or owned by another cluster")
        return row

    def create(self, size_gb, rf, *, resource=None):
        if isinstance(rf, bool) or rf not in (2, 3) or size_gb < 1:
            raise ValueError("Distributed disks require positive capacity and RF2 or RF3")
        # Distinct immutable placement groups avoid concurrent RF2/RF3 creates racing.
        group = f"ibhics-vmdisks-rf{rf}"
        groups = self.command("resource-group", "list", machine=True)
        existing = next((g for g in groups if g["name"] == group), None)
        if existing:
            select = existing.get("select_filter", {})
            if (
                existing.get("props", {}).get(OWNER) != self.cluster_id
                or select.get("place_count") != rf
                or select.get("storage_pool_list") != [POOL]
            ):
                raise InvalidState("Distributed resource group ownership/placement mismatch")
        else:
            self.command(
                "resource-group",
                "create",
                group,
                "--place-count",
                str(rf),
                "--storage-pool",
                POOL,
                "--layer-list",
                "DRBD,STORAGE",
                "--peer-slots",
                "31",
            )
            self.command("resource-group", "set-property", group, OWNER, self.cluster_id)
        # Explicit per-resource policy below is independent of inherited defaults.
        resource = valid_resource(resource or "ibvm-" + uuid.uuid4().hex)
        try:
            self.command("resource-definition", "create", resource, "--resource-group", group)
            # Record ownership before allocating any backing storage. Failed creates remain
            # discoverable by ID; never delete a resource after an ambiguous CLI timeout.
            self.command("resource-definition", "set-property", resource, OWNER, self.cluster_id)
            for key, value in POLICY.items():
                self.command("resource-definition", "set-property", resource, key, value)
            self.command("volume-definition", "create", resource, f"{size_gb}G")
            self.command("resource-definition", "auto-place", resource)
            self.attach(resource, self.cluster_id)
        except Exception as exc:
            raise InvalidState(
                f"Distributed disk create incomplete ({resource}); inspect this resource "
                f"before retrying: {exc}"
            ) from exc
        return Volume(self, resource)

    def attach(self, resource, cluster_id):
        self.lookup(resource, cluster_id)
        rows = self.command("resource", "list", machine=True)
        if not any(r["name"] == resource and r["node_name"] == self.node for r in rows):
            self.command("resource", "create", self.node, resource, "--drbd-diskless")
        # CLI success alone does not mean the device exists yet.
        done = self.run(
            ["udevadm", "settle", "--timeout=30"],
            capture_output=True,
            text=True,
            check=False,
            timeout=35,
        )
        if done.returncode or not Path(f"/dev/drbd/by-res/{resource}/0").exists():
            raise InvalidState("Distributed device is not ready; retry after synchronization")

    def guard(self, resource, cluster_id):
        row = self.lookup(resource, cluster_id)
        if any(row.get("props", {}).get(k) != v for k, v in POLICY.items()):
            raise InvalidState("Distributed disk quorum/primary policy is unsafe")
        done = self.run(
            ["drbdsetup", "status", resource, "--json"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        if done.returncode:
            raise InvalidState("Cannot verify local DRBD quorum")
        rows = json.loads(done.stdout)
        if len(rows) != 1 or rows[0].get("name") != resource:
            raise InvalidState("Cannot verify local DRBD resource")
        status = rows[0]
        devices = status.get("devices", [])
        if not devices or any(d.get("quorum") is not True for d in devices):
            raise InvalidState("DRBD has no verified majority quorum; restart blocked")
        if any(c.get("peer-role") == "Primary" for c in status.get("connections", [])):
            raise InvalidState("Another DRBD primary exists; fence it before restart")
        if not (
            any(d.get("disk-state") == "UpToDate" for d in devices)
            or any(
                p.get("peer-disk-state") == "UpToDate" and c.get("connection-state") == "Connected"
                for c in status.get("connections", [])
                for p in c.get("peer_devices", [])
            )
        ):
            raise InvalidState("No accessible UpToDate replica; restart blocked")

    def ready(self, resource, rf):
        """Require all data copies, in addition to local quorum, before a pivot."""
        self.guard(resource, self.cluster_id)
        done = self.run(
            ["drbdsetup", "status", resource, "--json"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        if done.returncode:
            raise InvalidState("Cannot verify replicated disk readiness")
        rows = json.loads(done.stdout)
        if len(rows) != 1 or rows[0].get("name") != resource:
            raise InvalidState("Cannot verify replicated disk readiness")
        row = rows[0]
        copies = int(any(d.get("disk-state") == "UpToDate" for d in row.get("devices", [])))
        copies += len(
            {
                c["peer-node-id"]
                for c in row.get("connections", [])
                if c.get("connection-state") == "Connected"
                and "peer-node-id" in c
                and any(p.get("peer-disk-state") == "UpToDate" for p in c.get("peer_devices", []))
            }
        )
        if copies < rf:
            raise ReplicasPending(
                f"Distributed disk requires {rf} UpToDate replicas; found {copies}"
            )

    def volumes(self, resource):
        """Flatten LINSTOR's resource-definition rows for the requested disk."""
        valid_resource(resource)
        rows = self.command("volume-definition", "list", "-r", resource, machine=True)
        return [
            volume
            for row in rows
            if row["name"] == resource
            for volume in row.get("volume_definitions", [])
        ]

    def capacity(self, rf):
        """Logical thin-pool total after reserves and distinct-node replication."""
        import math

        from ..storage_create import replication_reserve_mib
        from ..storage_scaleout import capacity

        rows = self.command("storage-pool", "list", machine=True)
        nodes = {}
        for row in rows:
            if row.get("storage_pool_name") != POOL:
                continue
            total = row.get("total_capacity")
            if (
                isinstance(total, bool)
                or not isinstance(total, (int, float))
                or not math.isfinite(total)
                or total < 0
            ):
                raise InvalidState("LINSTOR total capacity is unknown")
            if row["node_name"] in nodes:
                raise InvalidState("Duplicate LINSTOR storage provider")
            thin_mib = total / 1024
            nodes[row["node_name"]] = max(0, thin_mib - replication_reserve_mib(thin_mib)) / 1024
        if self.config.get("nodes") and set(nodes) != set(self.config["nodes"]):
            raise InvalidState("LINSTOR storage provider telemetry is incomplete")
        total = capacity(list(nodes.values()), rf)
        allocated = 0
        for row in self.command("volume-definition", "list", machine=True):
            if row.get("props", {}).get(OWNER) != self.cluster_id:
                continue
            valid_resource(row["name"])
            allocated += sum(v["size_kib"] for v in row.get("volume_definitions", [])) / 1024**2
        return {
            "available_gib": max(0, total - allocated),
            "allocated_gib": allocated,
            "capacity_gib": total,
            "replicas": rf,
        }

    def resize(self, resource, size_bytes):
        self.lookup(resource)
        current = self.volumes(resource)
        if len(current) != 1 or size_bytes < current[0]["size_kib"] * 1024:
            raise InvalidState("Distributed disks cannot shrink")
        self.command("volume-definition", "set-size", resource, "0", f"{size_bytes // 1024}K")

    def _unused(self, resource):
        self.lookup(resource)
        rows = self.command("resource", "list", machine=True)
        copies = [r for r in rows if r["name"] == resource]
        if not copies or any(r.get("state", {}).get("in_use") is not False for r in copies):
            raise InvalidState("Distributed disk usage is active or unknown")
        return copies

    def detach(self, resource):
        self.lookup(resource)
        copies = self.command("resource", "list", machine=True)
        row = next(
            (r for r in copies if r["name"] == resource and r["node_name"] == self.node), None
        )
        if row and row.get("state", {}).get("in_use") is not False:
            raise InvalidState("Local distributed disk usage is active or unknown")
        if row and "TIE_BREAKER" in row.get("flags", []):
            raise InvalidState("Refusing to detach a quorum tiebreaker")
        if row and {"DISKLESS", "DRBD_DISKLESS"}.intersection(row.get("flags", [])):
            self.command("resource", "delete", self.node, resource)
        elif row:
            raise InvalidState("Refusing to detach a storage replica")

    def delete(self, resource):
        self._unused(resource)
        self.command("resource-definition", "delete", resource)

    @contextmanager
    def migration(self, identities):
        enabled = []
        try:
            for resource, cluster_id in identities:
                self.guard(resource, cluster_id)
                enabled.append(resource)  # reset also after an ambiguous command failure
                self.command(
                    "resource-definition",
                    "set-property",
                    resource,
                    "DrbdOptions/Net/allow-two-primaries",
                    "yes",
                )
            yield
        finally:
            errors = []
            for resource in reversed(enabled):
                try:
                    self.command(
                        "resource-definition",
                        "set-property",
                        resource,
                        "DrbdOptions/Net/allow-two-primaries",
                        "no",
                    )
                except Exception as exc:
                    errors.append(str(exc))
            if errors:
                raise InvalidState(
                    "Restore single-primary policy before further operations: " + "; ".join(errors)
                )


class ReadSizes:
    """Lazy inventory snapshot scoped to one list/get, including failed reads."""

    def __init__(self):
        self.loaded = False
        self.rows = {}
        self.cluster_id = None

    def size(self, resource, cluster_id):
        valid_resource(resource)
        if not self.loaded:
            self.loaded = True
            try:
                provider = Provider()
                self.cluster_id = provider.cluster_id
                self.rows = {
                    r["name"]: r
                    for r in provider.command("volume-definition", "list", machine=True)
                }
            except Exception:
                self.rows = {}
        row = self.rows.get(resource)
        if (
            row is None
            or cluster_id != self.cluster_id
            or row.get("props", {}).get(OWNER) != self.cluster_id
        ):
            raise InvalidState("Distributed disk size unavailable or cluster identity mismatch")
        try:
            return row["volume_definitions"][0]["size_kib"] * 1024
        except (KeyError, IndexError, TypeError) as exc:
            raise InvalidState("Distributed disk size unavailable") from exc


class Volume:
    def __init__(self, provider, resource):
        self.provider, self.resource = provider, resource

    def path(self):
        return f"/dev/drbd/by-res/{self.resource}/0"

    def info(self):
        self.provider.lookup(self.resource)
        rows = self.provider.volumes(self.resource)
        size = rows[0]["size_kib"] * 1024
        return 0, size, size

    def resize(self, size, flags=0):
        self.provider.resize(self.resource, size)

    def delete(self, flags=0):
        self.provider.delete(self.resource)
