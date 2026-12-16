"""Automatic discovery and narrowly scoped authenticated LINSTOR commands."""

from __future__ import annotations

import json
import os
import re
import socket
import tempfile
import uuid
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from .hypervisor.base import InvalidState

SHARED_STATE = Path("/mnt/ibhics/virtualstorage/.ibhics-manager")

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
    if owner != node and (not address or not token):
        raise InvalidState("Controller agent address and token are required on this compute")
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
    paths = [
        path,
        Path(os.environ.get("IBHICS_SHARED_STATE") or SHARED_STATE) / "state/cluster.json",
    ]
    reasons = []
    for path in dict.fromkeys(paths):
        try:
            membership = json.loads(path.read_text())
            if not isinstance(membership, dict):
                raise ValueError("membership must be an object")
            members = membership["members"]
            if not isinstance(members, list):
                raise ValueError("members must be a list")
        except (OSError, ValueError, KeyError) as exc:
            reasons.append(f"{path}: {type(exc).__name__}")
            continue
        if not members:
            reasons.append(f"{path}: membership is empty")
        for member in members:
            if not isinstance(member, dict):
                reasons.append(f"{path}: invalid member entry")
                continue
            if member.get("name") == node or member.get("role") != "compute":
                continue
            token = member.get("agent_token") or os.environ.get("IBHICS_CLUSTER_TOKEN", "")
            if not token:
                reasons.append(f"{member.get('name')}: missing agent token")
                continue
            client = None
            try:
                client = AgentClient(member["address"], token)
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
                reasons.append(f"{member.get('name')}: no controller creation state")
            except InvalidState:
                raise
            except Exception as exc:
                # Never include exception text: transport errors may contain credentials.
                reasons.append(
                    f"{member.get('name')}: controller query failed ({type(exc).__name__})"
                )
            finally:
                if client is not None:
                    client._http.close()
    raise InvalidState(
        "Distributed disks are not configured on this compute; "
        "controller unavailable; " + "; ".join(reasons)
    )


class DistributedConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    controller: str
    cluster_id: str
    node: str
    nodes: list[str]
    agent: str | None = None
    token: str | None = None


def save_config(body: DistributedConfig, *, node: str):
    from .hypervisor.distributed import CONFIG, Provider

    config = body.model_dump(exclude_none=True)
    if body.node != node:
        raise ValueError("Distributed config is for a different compute")
    Provider(config)  # Validate identity and loopback controller before writing.
    if body.agent and not body.token:
        raise ValueError("Controller agent token is required")
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=CONFIG.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(config, stream)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            temporary.replace(CONFIG)
        finally:
            temporary.unlink(missing_ok=True)
    return {"configured": True}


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
            and kind
            in (
                "resource-group",
                "resource-definition",
                "volume-definition",
                "resource",
                "storage-pool",
            )
        ) or (
            kind == "volume-definition" and len(rest) == 2 and rest[0] == "-r" and resource(rest[1])
        )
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
