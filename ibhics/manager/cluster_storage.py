"""Pure cluster storage identities and ordered views of per-node attachments."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..hypervisor import PoolInfo, PoolType


def storage_identity(node: str, pool: PoolInfo) -> tuple[str, str]:
    """Recognize shared origins conservatively; device names alone are node-local."""
    source = (getattr(pool, "source", "") or "").strip()
    kind = getattr(pool, "type", None)
    if kind == PoolType.NFS:
        match = re.fullmatch(r"(\[[0-9a-fA-F:]+\]|[^\s:/]+):(/[^\s]*)", source)
        if match:
            host, export = match.groups()
            export = re.sub(r"/+", "/", export).rstrip("/")
            return f"nfs:{host.lower()}:{export}", "shared"
    elif kind == PoolType.ISCSI:
        # Both drivers also report portal + IQN + LUN/device descriptions.
        if re.search(r"(?:^|\s)(?:iqn\.\d{4}-\d{2}\.[^\s/]+|eui\.[0-9a-fA-F]+)", source):
            return f"iscsi:{source}", "shared"
    elif kind == PoolType.LVM:
        if re.fullmatch(
            r"/dev/(?:mapper/|disk/by-id/(?:wwn-|dm-uuid-mpath-|scsi-3))[A-Za-z0-9_.:+-]+",
            source,
        ):
            return f"lvm:{source}", "shared"
    return f"local:{node}:{getattr(pool, 'name', '')}", "local"


def disk_identity(disk) -> tuple[str, str]:
    """A distributed disk is shared by controller cluster UUID AND resource ID."""
    from ..hypervisor.distributed import valid_resource

    if disk.resource and disk.cluster_id:
        import uuid

        cluster = str(uuid.UUID(disk.cluster_id))
        return f"linstor:{cluster}:{valid_resource(disk.resource)}", "shared"
    return "", "local"


@dataclass
class StorageAttachment:
    node: str
    pool: str
    active: bool
    capacity_gb: float
    allocation_gb: float
    available_gb: float


@dataclass
class ClusterStorage:
    id: str
    scope: str
    name: str
    type: PoolType
    source: str
    display_name: str
    active: bool
    capacity_gb: float
    allocation_gb: float
    available_gb: float
    hybrid: bool
    attachments: list[StorageAttachment] = field(default_factory=list)


def group_pools(rows: list[tuple[str, PoolInfo]]) -> list[ClusterStorage]:
    """Keep encounter order and use the first active mount's capacity, never a sum.

    If no mount is active, retain the first mount's last reported values.
    """
    groups: dict[str, ClusterStorage] = {}
    for node, pool in rows:
        storage_id, scope = storage_identity(node, pool)
        group = groups.get(storage_id)
        if group is None:
            group = ClusterStorage(
                storage_id,
                scope,
                pool.name,
                pool.type,
                pool.source,
                pool.display_name,
                pool.active,
                pool.capacity_gb,
                pool.allocation_gb,
                pool.available_gb,
                pool.hybrid,
            )
            groups[storage_id] = group
        else:
            if not group.active and pool.active:
                group.capacity_gb = pool.capacity_gb
                group.allocation_gb = pool.allocation_gb
                group.available_gb = pool.available_gb
            group.active = group.active or pool.active
            group.display_name = group.display_name or pool.display_name
        group.attachments.append(
            StorageAttachment(
                node,
                pool.name,
                pool.active,
                pool.capacity_gb,
                pool.allocation_gb,
                pool.available_gb,
            )
        )
    return list(groups.values())


def same_storage(src_node: str, src: PoolInfo | None, dst_node: str, dst: PoolInfo) -> bool:
    if src is None:
        return False
    src_id, src_scope = storage_identity(src_node, src)
    dst_id, dst_scope = storage_identity(dst_node, dst)
    return src_scope == dst_scope == "shared" and src_id == dst_id
