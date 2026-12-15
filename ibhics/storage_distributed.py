"""Automatic discovery and narrowly scoped authenticated LINSTOR commands."""

from __future__ import annotations

import json
import os
import re
import socket
import uuid
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from .hypervisor.base import InvalidState

RUNTIME = Path("/var/lib/ibhics/virtual-storage-runtime")


def cluster_identity(created):
    # The immutable creation specification is identical in every controller view.
    spec = created["spec"]
    return (
        str(uuid.UUID(spec["cluster_id"]))
        if spec.get("cluster_id")
        else str(
            uuid.uuid5(uuid.NAMESPACE_URL, "ibhics-storage:" + json.dumps(spec, sort_keys=True))
        )
    )


def storage_nodes(created, catalog):
    return {n["node"] for n in created["spec"]["nodes"]} | set(catalog.get("nodes", {}))


def provider_config(created, catalog, *, node, owner, address="", token=""):
    if node not in storage_nodes(created, catalog):
        raise InvalidState("This compute is not a Virtual Storage data node")
    return dict(
        controller="http://127.0.0.1:3370",
        cluster_id=cluster_identity(created),
        node=node,
        nodes=sorted(storage_nodes(created, catalog)),
        **({"agent": address, "token": token} if owner != node else {}),
    )


def discover_config():
    from .cluster.remote import AgentClient

    node = os.environ.get("IBHICS_NODE_NAME", socket.gethostname())
    path = Path(os.environ.get("IBHICS_STATE_FILE", "/var/lib/ibhics/cluster.json"))
    membership = json.loads(path.read_text()) if path.exists() else {"members": []}
    local = RUNTIME / "created.json"
    if local.exists():
        return provider_config(
            json.loads(local.read_text()),
            json.loads((RUNTIME / "scaleout.json").read_text())
            if (RUNTIME / "scaleout.json").exists()
            else {},
            node=node,
            owner=node,
        )
    for member in membership["members"]:
        if member["name"] == node or member["role"] != "compute":
            continue
        token = member.get("agent_token") or os.environ.get("IBHICS_CLUSTER_TOKEN", "")
        client = AgentClient(member["address"], token)
        try:
            response = client.request("GET", "/virtual-storage/manager-status")
            response.raise_for_status()
            state = response.json()
            if state.get("created"):
                return provider_config(
                    state["created"],
                    state.get("scaleout", {}),
                    node=node,
                    owner=member["name"],
                    address=member["address"],
                    token=token,
                )
        except Exception:
            continue
        finally:
            client._http.close()
    raise InvalidState(
        "Distributed disks are not configured on this compute; controller unavailable"
    )


class LinstorCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    args: list[str] = Field(min_length=2, max_length=14)
    machine: bool = False


def validate_command(args, machine, *, cluster_id, nodes):
    from .hypervisor.distributed import OWNER, POLICY, POOL

    def resource(value):
        return re.fullmatch(r"ibvm-[0-9a-f]{32}", value) is not None

    def group(value):
        return value in ("ibhics-vmdisks-rf2", "ibhics-vmdisks-rf3")

    def size(value, unit):
        return re.fullmatch(r"[1-9][0-9]{0,14}" + unit, value) is not None

    kind, action, *rest = args
    allowed = False
    if action == "list" and machine:
        allowed = (
            not rest
            and kind in ("resource-group", "resource-definition", "resource", "storage-pool")
        ) or (kind == "volume-definition" and len(rest) == 1 and resource(rest[0]))
    elif not machine:
        if kind == "resource-group" and action == "create" and len(rest) == 9:
            allowed = group(rest[0]) and rest[1:] == [
                "--place-count",
                rest[0][-1],
                "--storage-pool",
                POOL,
                "--layer-list",
                "DRBD,STORAGE",
                "--peer-slots",
                "31",
            ]
        elif kind == "resource-definition" and action == "create" and len(rest) == 3:
            allowed = resource(rest[0]) and rest[1] == "--resource-group" and group(rest[2])
        elif (
            kind in ("resource-definition", "resource-group")
            and action == "set-property"
            and len(rest) == 3
        ):
            name, key, value = rest
            allowed = (resource(name) if kind == "resource-definition" else group(name)) and (
                (key == OWNER and value == cluster_id)
                or (
                    kind == "resource-definition"
                    and key in POLICY
                    and (
                        value == POLICY[key]
                        or (key == "DrbdOptions/Net/allow-two-primaries" and value == "yes")
                    )
                )
            )
        elif kind == "volume-definition" and action == "create" and len(rest) == 2:
            allowed = resource(rest[0]) and size(rest[1], "G")
        elif kind == "volume-definition" and action == "set-size" and len(rest) == 3:
            allowed = resource(rest[0]) and rest[1] == "0" and size(rest[2], "K")
        elif kind == "resource-definition" and action == "auto-place" and len(rest) == 1:
            allowed = resource(rest[0])
        elif kind == "resource" and action in ("create", "delete"):
            allowed = (
                len(rest) == (3 if action == "create" else 2)
                and rest[0] in nodes
                and resource(rest[1])
            )
            if action == "create":
                allowed = allowed and rest[2] == "--drbd-diskless"
        elif kind == "resource-definition" and action == "delete" and len(rest) == 1:
            allowed = resource(rest[0])
    if not allowed:
        raise ValueError("LINSTOR command is outside the distributed disk whitelist")


def execute_command(body, *, root, node, run=None):
    from .hypervisor.distributed import OWNER, Provider

    path = root / "created.json"
    if not path.exists():
        raise ValueError("This node is not the LINSTOR controller")
    created = json.loads(path.read_text())
    catalog_path = root / "scaleout.json"
    catalog = json.loads(catalog_path.read_text()) if catalog_path.exists() else {}
    config = provider_config(created, catalog, node=node, owner=node)
    validate_command(
        body.args,
        body.machine,
        cluster_id=config["cluster_id"],
        nodes=storage_nodes(created, catalog),
    )
    provider = Provider(config, run=run)
    kind, action, *rest = body.args
    if kind == "resource-group" and action == "set-property":
        groups = provider.command("resource-group", "list", machine=True)
        group = next((g for g in groups if g["name"] == rest[0]), None)
        if group is None or group.get("props", {}).get(OWNER) not in (None, config["cluster_id"]):
            raise InvalidState("Distributed resource group ownership mismatch")
    # Every mutation of existing disks must preserve cluster ownership.
    if action not in ("list", "create"):
        target = rest[1] if kind == "resource" and action == "delete" else rest[0]
        if target.startswith("ibvm-"):
            if action == "set-property" and rest[1] == OWNER:
                rows = provider.command("resource-definition", "list", machine=True)
                row = next((r for r in rows if r["name"] == target), None)
                if row is None or row.get("props", {}).get(OWNER) not in (
                    None,
                    config["cluster_id"],
                ):
                    raise InvalidState("Distributed disk ownership mismatch")
            else:
                provider.lookup(target)
    elif action == "create" and kind in ("volume-definition", "resource"):
        provider.lookup(rest[1] if kind == "resource" else rest[0])
    return {"result": provider.command(*body.args, machine=body.machine)}
