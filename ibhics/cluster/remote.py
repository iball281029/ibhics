"""HTTP client for node agents, and a HypervisorDriver that runs through it."""

from __future__ import annotations

import base64
import threading
from dataclasses import asdict
from urllib.parse import quote

import httpx

from ..backup import BackupCancelled, BackupInfo, BackupNotFound, BackupTarget, TargetUnavailable
from ..hypervisor import (
    CloneSpec,
    GuestInfo,
    HostInfo,
    HypervisorDriver,
    InvalidState,
    MigrationFailed,
    NetworkInfo,
    NetworkSpec,
    PoolInfo,
    PoolNotFound,
    PoolSpec,
    SnapshotInfo,
    SnapshotNotFound,
    VMEdit,
    VMExists,
    VMInfo,
    VMNotFound,
    VMSpec,
    VMStats,
    host,
)
from ..hypervisor.serialize import (
    clone_to_json,
    edit_to_json,
    guest_from_json,
    info_from_json,
    spec_to_json,
)

TOKEN_HEADER = "X-Ibhics-Token"


class NodeUnavailable(RuntimeError):
    pass


class AgentClient:
    def __init__(
        self,
        address: str,
        token: str,
        http: httpx.Client | None = None,
        timeout: float = 5.0,
    ) -> None:
        self.address = address.rstrip("/")
        self._http = http or httpx.Client(base_url=self.address, timeout=timeout)
        self._headers = {TOKEN_HEADER: token}

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        try:
            resp = self._http.request(method, f"/agent/v1{path}", headers=self._headers, **kwargs)
        except httpx.HTTPError as exc:
            raise NodeUnavailable(f"{self.address}: {exc}") from exc
        if resp.status_code in (401, 403):
            raise NodeUnavailable(f"{self.address}: cluster token rejected")
        return resp

    def open_console(self, uuid: str):
        """Async context manager: a WebSocket to the agent's console relay for this VM."""
        from websockets.asyncio.client import connect

        scheme, rest = self.address.split("://", 1)
        url = f"{'wss' if scheme == 'https' else 'ws'}://{rest}/agent/v1/vms/{uuid}/console"
        return connect(url, additional_headers=self._headers, max_size=None, open_timeout=5)

    def health(self) -> dict:
        resp = self.request("GET", "/health")
        if resp.status_code != 200:
            raise NodeUnavailable(f"{self.address}: health check returned {resp.status_code}")
        return resp.json()


def _pool_info(data: dict) -> PoolInfo:
    data = {k: v for k, v in data.items() if k != "node"}
    return PoolInfo(**data)


class RemoteDriver(HypervisorDriver):
    def __init__(self, client: AgentClient) -> None:
        self._client = client

    def fileshares(self, action: str, scope: str, body: dict | None = None):
        if action not in {"list", "usage", "apply", "users-apply"} or scope not in {
            "local",
            "virtualstorage",
        }:
            raise ValueError("unknown file service operation")
        path = f"/fileshares/{scope}" + ("" if action == "list" else f"/{action}")
        response = self._client.request(
            "GET" if action in {"list", "usage"} else "POST",
            path,
            **({} if body is None else {"json": body}),
            timeout=120,
        )
        if response.status_code in (400, 409, 422, 503):
            raise ValueError(response.json().get("detail", "file service unavailable"))
        return self._ok(response).json()

    def cache_guard_status(self) -> dict:
        response = self._client.request("GET", "/cache-guard")
        if response.status_code == 404:
            return super().cache_guard_status()
        return self._ok(response).json()

    def pci_inventory(self) -> dict:
        return self._ok(self._client.request("GET", "/pci")).json()

    def hardware_capabilities(self) -> dict:
        response = self._client.request("GET", "/hardware-capabilities")
        if response.status_code == 404:
            return super().hardware_capabilities()
        return self._ok(response).json()

    def host_info(self) -> HostInfo:
        return HostInfo(**self._ok(self._client.request("GET", "/host")).json())

    def list_vms(self) -> list[VMInfo]:
        return [info_from_json(vm) for vm in self._ok(self._client.request("GET", "/vms")).json()]

    def get_vm(self, uuid: str) -> VMInfo:
        return info_from_json(self._ok(self._client.request("GET", f"/vms/{uuid}"), uuid).json())

    def create_vm(self, spec: VMSpec) -> VMInfo:
        resp = self._client.request(
            "POST",
            "/vms",
            json=spec_to_json(spec),
            **({"timeout": None} if spec.distributed_disks else {}),
        )
        if resp.status_code == 409:
            raise VMExists(resp.json().get("detail", "VM already exists"))
        if resp.status_code == 422:
            raise ValueError(str(resp.json().get("detail")))
        if resp.status_code == 404:  # the only 404 on create is a missing pool
            detail = resp.json().get("detail", "")
            raise PoolNotFound(detail.removeprefix("storage pool not found: "))
        return info_from_json(self._ok(resp).json())

    def insert_cdrom(self, uuid: str, iso: str | None) -> VMInfo:
        resp = self._client.request("POST", f"/vms/{uuid}/cdrom", json={"iso": iso})
        return info_from_json(self._ok(resp, uuid).json())

    def update_vm(self, uuid: str, edit: VMEdit) -> VMInfo:
        distributed = any(d.distributed for d in edit.disks or [])
        resp = self._client.request(
            "PATCH",
            f"/vms/{uuid}",
            json=edit_to_json(edit),
            **({"timeout": None} if distributed else {}),
        )
        return info_from_json(self._ok(resp, uuid).json())

    def start_vm(self, uuid: str) -> VMInfo:
        return info_from_json(
            self._ok(self._client.request("POST", f"/vms/{uuid}/start"), uuid).json()
        )

    def stop_vm(self, uuid: str, force: bool = False) -> VMInfo:
        resp = self._client.request("POST", f"/vms/{uuid}/stop", json={"force": force})
        return info_from_json(self._ok(resp, uuid).json())

    def restart_vm(self, uuid: str, force: bool = False) -> VMInfo:
        resp = self._client.request(
            "POST", f"/vms/{uuid}/restart", json={"force": force}, timeout=None
        )
        return info_from_json(self._ok(resp, uuid).json())

    def delete_vm(self, uuid: str) -> None:
        self._ok(self._client.request("DELETE", f"/vms/{uuid}"), uuid)

    def list_snapshots(self, uuid: str) -> list[SnapshotInfo]:
        resp = self._client.request("GET", f"/vms/{uuid}/snapshots")
        return [SnapshotInfo(**s) for s in self._ok(resp, uuid).json()]

    def create_snapshot(
        self, uuid: str, name: str, description: str = "", restart: bool = False
    ) -> SnapshotInfo:
        # Saving a running VM's memory takes as long as writing it: no timeout.
        body = {"name": name, "description": description, "restart": restart}
        resp = self._client.request("POST", f"/vms/{uuid}/snapshots", json=body, timeout=None)
        if resp.status_code == 422:
            raise ValueError(str(resp.json().get("detail")))
        return SnapshotInfo(**self._ok(resp, uuid).json())

    def move_disks(self, uuid: str, moves: dict[int, str]) -> VMInfo:
        body = {"moves": [{"index": i, "pool": p} for i, p in moves.items()]}
        resp = self._client.request("POST", f"/vms/{uuid}/move-disks", json=body, timeout=None)
        return info_from_json(self._ok(resp, uuid).json())

    def distributed_transfer(self, uuid: str, action: str, rf: int = 2) -> dict:
        response = self._client.request(
            "POST", f"/vms/{uuid}/distributed-storage/{action}", json=rf, timeout=None
        )
        return self._ok(response, uuid).json()

    def distributed_transfer_status(self, uuid: str) -> dict:
        response = self._client.request("GET", f"/vms/{uuid}/distributed-storage")
        return self._ok(response, uuid).json()

    def disk_move_progress(self, uuid: str) -> dict:
        try:
            resp = self._client.request("GET", f"/vms/{uuid}/move-disks", timeout=10)
            return resp.json() if resp.status_code == 200 else {}
        except Exception:  # noqa: BLE001 - progress is best effort
            return {}

    def switch_to_virtio(self, uuid: str) -> VMInfo:
        resp = self._client.request("POST", f"/vms/{uuid}/to-virtio", timeout=None)
        return info_from_json(self._ok(resp, uuid).json())

    def sysprep_vm(self, uuid: str) -> None:
        self._ok(self._client.request("POST", f"/vms/{uuid}/sysprep", timeout=60), uuid)

    def rename_vm(self, uuid: str, name: str) -> VMInfo:
        resp = self._client.request("POST", f"/vms/{uuid}/rename", json={"name": name})
        if resp.status_code == 422:
            raise ValueError(str(resp.json().get("detail")))
        if resp.status_code == 409 and "already exists" in resp.json().get("detail", ""):
            raise VMExists(resp.json()["detail"])
        return info_from_json(self._ok(resp, uuid).json())

    def revert_snapshot(self, uuid: str, name: str) -> VMInfo:
        resp = self._client.request(
            "POST", f"/vms/{uuid}/snapshots/{quote(name)}/revert", timeout=None
        )
        return info_from_json(self._snap_ok(resp, uuid, name).json())

    def delete_snapshot(self, uuid: str, name: str) -> None:
        resp = self._client.request("DELETE", f"/vms/{uuid}/snapshots/{quote(name)}", timeout=None)
        self._snap_ok(resp, uuid, name)

    def _snap_ok(self, resp: httpx.Response, uuid: str, name: str) -> httpx.Response:
        if resp.status_code == 404 and "snapshot not found" in resp.json().get("detail", ""):
            raise SnapshotNotFound(name)
        return self._ok(resp, uuid)

    def set_recycled(self, uuid: str, at: str) -> VMInfo:
        resp = self._client.request("POST", f"/vms/{uuid}/recycled", json={"at": at})
        return info_from_json(self._ok(resp, uuid).json())

    def set_template(self, uuid: str, template: bool) -> VMInfo:
        resp = self._client.request("POST", f"/vms/{uuid}/template", json={"template": template})
        return info_from_json(self._ok(resp, uuid).json())

    def clone_vm(self, uuid: str, clone: CloneSpec) -> VMInfo:
        # A full clone copies every disk on the node: no timeout.
        resp = self._client.request(
            "POST", f"/vms/{uuid}/clone", json=clone_to_json(clone), timeout=None
        )
        if resp.status_code == 422:
            raise ValueError(str(resp.json().get("detail")))
        if resp.status_code == 404 and "storage pool" in resp.json().get("detail", ""):
            raise PoolNotFound(resp.json()["detail"].removeprefix("storage pool not found: "))
        return info_from_json(self._ok(resp, uuid).json())

    def abort_migration(self, uuid: str) -> bool:
        resp = self._client.request("POST", f"/vms/{uuid}/migrate/abort", timeout=30)
        return resp.status_code < 400 and bool(resp.json().get("aborted"))

    def prepare_distributed(self, definition: str) -> None:
        self._ok(
            self._client.request(
                "POST", "/vms/prepare-distributed", json={"definition": definition}, timeout=None
            )
        )

    def vm_definition(self, uuid: str) -> str:
        resp = self._client.request("GET", f"/vms/{uuid}/definition", timeout=30)
        return self._ok(resp, uuid).json()["definition"]

    def define_vm(self, definition: str) -> VMInfo:
        resp = self._client.request(
            "POST", "/vms/define", json={"definition": definition}, timeout=60
        )
        if resp.status_code == 404:
            detail = str(resp.json().get("detail", ""))
            if detail.startswith("storage pool not found: "):
                raise PoolNotFound(detail.removeprefix("storage pool not found: "))
        return info_from_json(self._ok(resp).json())

    def forget_vm(self, uuid: str) -> None:
        self._ok(self._client.request("POST", f"/vms/{uuid}/forget", timeout=120), uuid)

    def migration_files(self, uuid: str) -> dict[str, bytes]:
        resp = self._client.request("GET", f"/vms/{uuid}/migration-files", timeout=60)
        if resp.status_code == 404 and "VM not found" not in resp.text:
            return {}  # an agent from before file staging: libvirt alone moves the VM
        data = self._ok(resp, uuid).json()
        return {path: base64.b64decode(content) for path, content in data.items()}

    def stage_migration_files(self, files: dict[str, bytes]) -> list[str]:
        body = {"files": {p: base64.b64encode(d).decode() for p, d in files.items()}}
        resp = self._client.request("POST", "/migration-files", json=body, timeout=60)
        if resp.status_code == 404:
            raise InvalidState(
                f"{self._client.address} cannot receive UEFI/seed files; update that node first"
            )
        if resp.status_code == 422:
            raise ValueError(str(resp.json().get("detail")))
        return list(self._ok(resp).json()["staged"])

    def refresh_pools(self, names: list[str]) -> None:
        resp = self._client.request("POST", "/pools/refresh", json={"names": names}, timeout=120)
        if resp.status_code != 404:  # an older agent: the migration reports what is missing
            self._ok(resp)

    def remove_migration_files(self, paths: list[str]) -> list[str]:
        resp = self._client.request(
            "POST", "/migration-files/remove", json={"paths": paths}, timeout=60
        )
        if resp.status_code == 404:
            return []
        return list(self._ok(resp).json()["removed"])

    def migrate_vm(
        self,
        uuid: str,
        dest_uri: str,
        copy_storage: bool = False,
        bandwidth_mib: int | None = None,
        data_address: str = "",
    ) -> None:
        body = {
            "dest_uri": dest_uri,
            "copy_storage": copy_storage,
            "bandwidth_mib": bandwidth_mib,
            "data_address": data_address,
        }
        resp = self._client.request("POST", f"/vms/{uuid}/migrate", json=body, timeout=None)
        detail = str(resp.json().get("detail", "")) if resp.content else ""
        if resp.status_code == 502:
            raise MigrationFailed(detail.removeprefix("migration failed: "))
        if resp.status_code == 404 and detail.startswith("storage pool not found: "):
            raise PoolNotFound(detail.removeprefix("storage pool not found: "))
        if resp.status_code == 422:
            raise ValueError(detail)
        self._ok(resp, uuid)

    def guest_info(self, uuid: str) -> GuestInfo:
        return guest_from_json(
            self._ok(self._client.request("GET", f"/vms/{uuid}/guest"), uuid).json()
        )

    def list_guest_info(self) -> dict[str, GuestInfo]:
        data = self._ok(self._client.request("GET", "/guests")).json()
        return {uuid: guest_from_json(g) for uuid, g in data.items()}

    def list_vm_stats(self) -> dict[str, VMStats]:
        data = self._ok(self._client.request("GET", "/stats")).json()
        return {uuid: VMStats(**s) for uuid, s in data.items()}

    def list_networks(self) -> list[NetworkInfo]:
        return [NetworkInfo(**n) for n in self._ok(self._client.request("GET", "/networks")).json()]

    def create_network(self, spec: NetworkSpec) -> NetworkInfo:
        resp = self._client.request("POST", "/networks", json=asdict(spec))
        return NetworkInfo(**self._ok(resp).json())

    def retag_network(self, name: str, vlan: int) -> NetworkInfo:
        resp = self._client.request(
            "POST", f"/networks/{name}/retag", json={"vlan": vlan}, timeout=180
        )
        return NetworkInfo(**self._ok(resp).json())

    def rename_network(self, name: str, new_name: str) -> NetworkInfo:
        resp = self._client.request(
            "POST", f"/networks/{name}/rename", json={"name": new_name}, timeout=180
        )
        return NetworkInfo(**self._ok(resp).json())

    def delete_network(self, name: str) -> None:
        self._ok(self._client.request("DELETE", f"/networks/{name}"))

    def apply_edge(self, config: dict, router: bool) -> None:
        self._ok(self._client.request("PUT", "/edge", json={"config": config, "router": router}))

    def run_command(self, line: str) -> tuple[int, str]:
        resp = self._client.request("POST", "/terminal", json={"command": line}, timeout=90)
        if resp.status_code == 422:
            raise ValueError(str(resp.json().get("detail")))
        data = self._ok(resp).json()
        return data["code"], data["output"]

    def net_test(self, kind: str, target: str, network: str = "") -> tuple[bool, str]:
        body = {"kind": kind, "target": target, "network": network}
        data = self._ok(self._client.request("POST", "/net-test", json=body, timeout=90)).json()
        return data["ok"], data["output"]

    def host_system(self) -> RemoteHost:
        return RemoteHost(self._client)

    def containers(self):
        from ..hypervisor.containers import RemoteContainers

        return RemoteContainers(self._client)

    def list_local_disks(self):
        from ..hypervisor.disks import LocalDisk

        return [LocalDisk(**d) for d in self._ok(self._client.request("GET", "/disks")).json()]

    def list_pools(self) -> list[PoolInfo]:
        return [_pool_info(p) for p in self._ok(self._client.request("GET", "/pools")).json()]

    def staged_pool_path(self, name: str) -> str | None:
        """Remote root for conversion; pool_path still means manager-accessible files."""
        response = self._client.request("GET", f"/pools/{quote(name, safe='')}/path")
        if response.status_code in (404, 405):
            raise NotImplementedError("this agent does not report staged storage paths")
        return self._ok(response).json()["path"]

    def create_pool(self, spec: PoolSpec) -> PoolInfo:
        body = {k: str(v) if k == "type" else v for k, v in spec.__dict__.items()}
        resp = self._client.request("POST", "/pools", json=body)
        if resp.status_code == 422:
            raise ValueError(str(resp.json().get("detail")))
        return _pool_info(self._ok(resp).json())

    def pool_cache(
        self,
        name: str,
        action: str,
        devices: list[str] | None = None,
        mode: str = "writethrough",
        size_gb: int | None = None,
    ) -> PoolInfo:
        body = {"action": action, "devices": devices, "mode": mode, "size_gb": size_gb,
                "confirm_wipe": True}  # fmt: skip
        resp = self._client.request("POST", f"/pools/{name}/cache", json=body, timeout=None)
        if resp.status_code == 404:
            raise PoolNotFound(name)
        if resp.status_code == 422:
            raise ValueError(str(resp.json().get("detail")))
        return _pool_info(self._ok(resp).json())

    def delete_pool(self, name: str) -> None:
        resp = self._client.request("DELETE", f"/pools/{name}")
        if resp.status_code == 404:
            raise PoolNotFound(name)
        self._ok(resp)

    def _ok(self, resp: httpx.Response, uuid: str = "") -> httpx.Response:
        if resp.status_code == 404:
            raise VMNotFound(uuid)
        if resp.status_code == 409:
            raise InvalidState(resp.json().get("detail", "invalid state"))
        if resp.status_code >= 400:
            raise NodeUnavailable(f"{self._client.address}: HTTP {resp.status_code}")
        return resp


def _backup_info(data: dict) -> BackupInfo:
    return BackupInfo(**{k: v for k, v in data.items() if k != "node"})


class RemoteBackup:
    """NodeBackup on another node, through its agent. Jobs can take hours, so no timeout."""

    def __init__(self, client: AgentClient) -> None:
        self._client = client

    def backup(self, uuid: str, target: BackupTarget, mode="incremental") -> BackupInfo:
        body = {"uuid": uuid, "target": target.to_dict(), "mode": mode}
        return _backup_info(self._call("/backups/run", body, uuid).json())

    def cancel_backup(self, uuid: str, target: str) -> bool:
        response = self._client.request(
            "POST", f"/backups/cancel/{uuid}", params={"target": target}, timeout=3
        )
        response.raise_for_status()
        return bool(response.json().get("accepted"))

    def backup_progress(self, uuid: str, target: str = "") -> dict:
        response = self._client.request(
            "GET", f"/backups/progress/{uuid}", params={"target": target}, timeout=3
        )
        if response.status_code == 404:
            return {}  # rolling upgrades: old agent has no progress endpoint
        response.raise_for_status()
        return response.json()

    def synthetic_full(self, target, backup_id):
        return _backup_info(
            self._call(
                "/backups/synthetic", {"target": target.to_dict(), "backup_id": backup_id}
            ).json()
        )

    def copy(self, source, destination, backup_id, archive=False):
        return _backup_info(
            self._call(
                "/backups/copy",
                {
                    "target": source.to_dict(),
                    "destination": destination.to_dict(),
                    "backup_id": backup_id,
                    "archive": archive,
                },
            ).json()
        )

    def list(self, target: BackupTarget, vm_name: str | None = None) -> list[BackupInfo]:
        body = {"target": target.to_dict(), "vm_name": vm_name}
        return [_backup_info(b) for b in self._call("/backups/list", body).json()]

    def restore(
        self,
        target: BackupTarget,
        backup_id: str,
        name: str | None = None,
        pool: str | None = None,
    ) -> VMInfo:
        body = {"target": target.to_dict(), "backup_id": backup_id, "name": name, "pool": pool}
        return info_from_json(self._call("/backups/restore", body).json())

    def verify(self, target, backup_id, pool, timeout=300):
        return self._call(
            "/backups/verify",
            {"target": target.to_dict(), "backup_id": backup_id, "pool": pool, "timeout": timeout},
        ).json()

    def restore_container(self, target, backup_id, name=None, pool=None):
        from ..hypervisor.containers import info_from_dict

        body = {"target": target.to_dict(), "backup_id": backup_id, "name": name, "pool": pool}
        return info_from_dict(self._call("/backups/restore-container", body).json())

    def usage(self, target):
        return self._call("/backups/usage", {"target": target.to_dict()}).json()

    def evidence(self, target, backup_id):
        return self._call(
            "/backups/evidence", {"target": target.to_dict(), "backup_id": backup_id}
        ).json()

    def delete(self, target: BackupTarget, backup_id: str) -> int:
        body = {"target": target.to_dict(), "backup_id": backup_id}
        return self._call("/backups/delete", body).json()["freed_chunks"]

    def prune(
        self, target: BackupTarget, vm_name: str, keep_last: int, weekly=0, monthly=0, yearly=0
    ) -> list[str]:
        body = {
            "target": target.to_dict(),
            "vm_name": vm_name,
            "keep_last": keep_last,
            "weekly": weekly,
            "monthly": monthly,
            "yearly": yearly,
        }
        return self._call("/backups/prune", body).json()["removed"]

    def _call(self, path: str, body: dict, uuid: str = "") -> httpx.Response:
        resp = self._client.request("POST", path, json=body, timeout=None)
        if resp.status_code < 400:
            return resp
        try:
            detail = str(resp.json().get("detail", "")) if resp.content else ""
        except ValueError:
            detail = "Agent returned a non-JSON error response"
        if resp.status_code == 409 and detail.startswith("backup cancelled: "):
            raise BackupCancelled(detail.removeprefix("backup cancelled: "))
        if resp.status_code == 404:
            if detail.startswith("backup not found: "):
                raise BackupNotFound(detail.removeprefix("backup not found: "))
            if detail.startswith("storage pool not found: "):
                raise PoolNotFound(detail.removeprefix("storage pool not found: "))
            raise VMNotFound(uuid)
        if resp.status_code == 409:
            raise InvalidState(detail)
        if resp.status_code == 422:
            raise ValueError(detail)
        if resp.status_code == 502:
            raise TargetUnavailable(detail.removeprefix("backup target unavailable: "))
        raise NodeUnavailable(f"{self._client.address}: HTTP {resp.status_code} {detail}")


class RemoteImport:
    """NodeImport on another node, through its agent. Conversions take long: no timeout."""

    def __init__(self, client: AgentClient) -> None:
        self._client = client

    def _source_query(self, path: str, source):
        from ..importer import SourceUnavailable

        resp = self._client.request("POST", path, json=source.to_dict(), timeout=90)
        if resp.status_code == 404:
            raise SourceUnavailable(
                f"{self._client.address}: this node agent does not support source queries; "
                "upgrade the agent and retry"
            )
        if resp.status_code >= 400:
            raise SourceUnavailable(
                f"{self._client.address}: source query failed (HTTP {resp.status_code})"
            )
        return resp.json()

    def source_vms(self, source):
        from ..importer import SourceVM

        return [SourceVM.from_dict(vm) for vm in self._source_query("/imports/source-vms", source)]

    def test_source(self, source) -> dict:
        return self._source_query("/imports/test-source", source)

    def cancel(self, name: str) -> bool:
        resp = self._client.request("POST", f"/imports/{name}/cancel", timeout=30)
        return resp.status_code < 400 and bool(resp.json().get("stopped"))

    def log(self, name: str) -> str:
        resp = self._client.request("GET", f"/imports/{name}/log")
        return resp.json().get("log", "") if resp.status_code < 400 else ""

    def run(
        self,
        source,
        vm,
        name: str,
        pool: str = "default",
        network: str | list[str] = "default",
        vcpus: int | None = None,
        memory_mb: int | None = None,
        start: bool = False,
        progress=None,
        clear_hibernation: bool = False,
        disks: list[dict] | None = None,
        nics: list[dict] | None = None,
        cpu_sockets: int | None = None,
        cpu_cores: int | None = None,
        optimize_drivers: bool = True,
    ) -> VMInfo:
        body = {
            "source": source.to_dict(),
            "vm": vm.to_dict(),
            "name": name,
            "pool": pool,
            "network": network,
            "vcpus": vcpus,
            "memory_mb": memory_mb,
            "start": start,
            "clear_hibernation": clear_hibernation,
        }
        if not optimize_drivers:
            body["optimize_drivers"] = False
        body["vm"].pop("sockets", None)
        body["vm"].pop("cores_per_socket", None)
        if cpu_sockets is not None or cpu_cores is not None:
            capabilities = self._client.request("GET", "/imports/capabilities")
            if capabilities.status_code != 200 or not capabilities.json().get("cpu_topology"):
                raise InvalidState(
                    "this node agent does not support CPU topology; upgrade the node agent"
                )
            body.update(cpu_sockets=cpu_sockets, cpu_cores=cpu_cores)
        if nics is None:
            body["vm"].pop("macs", None)  # older agents do not know this discovery field
        if nics is not None:
            capabilities = self._client.request("GET", "/imports/capabilities")
            if capabilities.status_code != 200 or not capabilities.json().get("nic_targets"):
                raise InvalidState(
                    f"{self._client.address}: this node agent does not support NIC targets; "
                    "upgrade the node agent and retry"
                )
            body["nics"] = nics
        if disks is not None:
            nondefault = len(disks) != len(vm.disks_gb) or any(
                (d.get("pool") or pool) != pool
                or (d.get("size_gb") is not None and d["size_gb"] != size)
                for d, size in zip(disks, vm.disks_gb, strict=False)
            )
            if nondefault:
                capabilities = self._client.request("GET", "/imports/capabilities")
                if capabilities.status_code != 200 or not capabilities.json().get("disk_targets"):
                    raise InvalidState(
                        f"{self._client.address}: this node agent does not support disk targets; "
                        "upgrade the node agent and retry"
                    )
                body["disks"] = disks
        done = threading.Event()
        if progress:
            # The conversion is one long request; ask the node how far along it is meanwhile.
            def poll() -> None:
                while not done.wait(3):
                    try:
                        got = self._client.request("GET", "/imports/progress").json().get(name)
                    except Exception:  # noqa: BLE001 - progress is best effort
                        continue
                    if got:
                        progress(*got)

            threading.Thread(target=poll, daemon=True).start()
        try:
            resp = self._client.request("POST", "/imports/run", json=body, timeout=None)
        finally:
            done.set()
        if resp.status_code < 400:
            info = info_from_json(resp.json())
            info.import_warnings = resp.json().get("import_warnings", [])
            return info
        detail = str(resp.json().get("detail", "")) if resp.content else ""
        if resp.status_code == 404 and detail.startswith("storage pool not found: "):
            raise PoolNotFound(detail.removeprefix("storage pool not found: "))
        if resp.status_code == 409:
            raise (VMExists if "already exists" in detail else InvalidState)(detail)
        if resp.status_code == 422:
            raise ValueError(detail)
        if resp.status_code == 502:
            from ..importer import ConversionFailed

            raise ConversionFailed(detail.removeprefix("conversion failed: "))
        raise NodeUnavailable(f"{self._client.address}: HTTP {resp.status_code} {detail}")


class RemoteHost:
    """A remote node's host.HostSystem, through its agent."""

    def __init__(self, client: AgentClient) -> None:
        self._client = client

    def _call(self, method: str, path: str, **kwargs):
        resp = self._client.request(method, f"/host{path}", **kwargs)
        if resp.status_code == 409:
            raise InvalidState(resp.json().get("detail", "invalid state"))
        if resp.status_code == 422:
            raise ValueError(str(resp.json().get("detail")))
        if resp.status_code >= 400:
            raise NodeUnavailable(f"{self._client.address}: HTTP {resp.status_code}")
        return resp.json() if resp.content else None

    def summary(self) -> host.NodeSummary:
        return host.NodeSummary(**self._call("GET", "/summary"))

    def hardware_health(self) -> dict:
        resp = self._client.request("GET", "/host/hardware")
        if resp.status_code == 404:
            return {
                "items": [],
                "events": [],
                "collected_at": None,
                "collecting": False,
                "note": "Upgrade this node agent to enable hardware monitoring",
            }
        if resp.status_code >= 400:
            raise NodeUnavailable(f"Hardware query: HTTP {resp.status_code}")
        return resp.json()

    def nics(self) -> list[host.HostNic]:
        return [host.HostNic(**n) for n in self._call("GET", "/nics")]

    def lldp(self) -> list[dict]:
        try:
            return list(self._call("GET", "/lldp"))
        except Exception:
            return []  # an older agent, or the node is away

    def network(self) -> host.HostNetwork:
        data = self._call("GET", "/network")
        return host.HostNetwork([host.IfaceConfig(**i) for i in data["interfaces"]])

    def apply_network(self, net: host.HostNetwork, node: str = "") -> host.NetworkState:
        return host.NetworkState(**self._call("PUT", "/network", json=asdict(net)))

    def network_state(self) -> host.NetworkState:
        return host.NetworkState(**self._call("GET", "/network/state"))

    def confirm_network(self) -> host.NetworkState:
        return host.NetworkState(**self._call("POST", "/network/confirm"))

    def undo_network(self) -> host.NetworkState:
        return host.NetworkState(**self._call("POST", "/network/undo"))

    def settings(self) -> host.HostSettings:
        return host.HostSettings(**self._call("GET", "/settings"))

    def update_settings(self, edit: host.SettingsEdit) -> host.HostSettings:
        return host.HostSettings(**self._call("PUT", "/settings", json=asdict(edit)))

    def timezones(self) -> list[str]:
        return self._call("GET", "/timezones")

    def power(self, action: str) -> None:
        self._call("POST", f"/power/{action}")
