"""Persist gateway clients separately and apply live ACLs only on DRBD Primary."""

from __future__ import annotations

import ipaddress
import os
import re
import subprocess
import tempfile
import threading
import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class GatewayACLIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$")
    address: str
    remove: bool = False
    action: str = Field(default="inspect", pattern=r"^(inspect|persist|apply)$")


def config_path(name):
    # Validate before constructing a filesystem path or a drbdadm argument.
    GatewayACLIn(name=name, address="127.0.0.1")
    return Path(f"/etc/drbd-reactor.d/linstor-gateway-nfs-{name}.toml")


def clientspec(address):
    ip = ipaddress.ip_address(address)
    return f"{ip}/{ip.max_prefixlen}"


def exports(content):
    """Read export commands while retaining each physical TOML line verbatim."""
    tomllib.loads(content)
    rows = []
    pattern = re.compile(
        r'^\s*"ocf:heartbeat:exportfs export_1_(\d+) clientspec=(\S+) '
        r"directory=(\S+) fsid=(\S+) options='([^']+)'\",?\s*$"
    )
    for index, line in enumerate(content.splitlines(keepends=True)):
        match = pattern.match(line)
        if match:
            rows.append((index, match))
        elif "ocf:heartbeat:exportfs " in line:
            raise ValueError("Unsupported gateway exportfs format")
    if not rows:
        raise ValueError("Gateway config has no exportfs entries")
    if len({match.group(3, 4, 5) for _, match in rows}) != 1:
        raise ValueError("Gateway config contains different exports; inspect before changing ACL")
    return rows


_persist_lock = threading.Lock()


def clients_path(name):
    GatewayACLIn(name=name, address="127.0.0.1")
    return Path(f"/etc/exports.d/ibhics-{name}-clients.exports")


def persist_clients(name, target, directory, fsid, options, remove):
    """Update only our managed file, publishing complete contents atomically."""
    path = clients_path(name)
    with _persist_lock:
        clients = set()
        if path.exists():
            for line in path.read_text().splitlines():
                match = re.fullmatch(r"\S+ (\S+)\([^\s]+\)", line)
                if not match:
                    raise ValueError("Unsupported managed clients export format")
                clients.add(match[1])
        if remove:
            clients.discard(target)
        else:
            clients.add(target)
        content = "".join(
            f"{directory} {client}({options},fsid={fsid})\n" for client in sorted(clients)
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(content)
                stream.flush()
                os.fchmod(stream.fileno(), 0o644)
                os.fsync(stream.fileno())
            temporary.replace(path)
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()


def run(args):
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=10).stdout


def role(name):
    value = run(["drbdadm", "role", name]).strip()
    if value not in {"Primary", "Secondary"}:
        raise RuntimeError(f"Ambiguous DRBD role: {value}")
    return value


def node_acl(body: GatewayACLIn):
    """Authenticated agents expose only this operation, never arbitrary commands."""
    target = clientspec(body.address)
    path = config_path(body.name)
    if body.action == "inspect":
        # A satellite or diskless client can have a DRBD role without hosting a
        # gateway promoter. Only gateway holders may participate in ACL writes.
        exports(path.read_bytes().decode())
        return {"role": role(body.name)}
    rows = exports(path.read_bytes().decode())
    template = rows[0][1]
    directory, fsid, options = template[3], template[4], template[5]
    in_reactor = any(match[2] == target for _, match in rows)
    pending = (
        [{"error": "Client remains in reactor TOML; removal requires a maintenance window"}]
        if body.remove and in_reactor
        else []
    )
    if body.action == "persist":
        persist_clients(body.name, target, directory, fsid, options, body.remove)
        return {"persisted": True, "pending": pending}
    if pending:
        return {"live_applied": False, "pending": pending}
    current_role = role(body.name)
    if current_role == "Primary":
        if body.remove:
            command = ["exportfs", "-u", f"{target}:{directory}"]
        else:
            command = ["exportfs", "-o", f"{options},fsid={fsid}", f"{target}:{directory}"]
        if role(body.name) != "Primary":
            raise RuntimeError("DRBD role changed before live ACL apply; retry")
        try:
            run(command)
        except subprocess.CalledProcessError:
            if not body.remove:
                raise
            # exportfs may report an error for an already absent export. Confirm
            # absence instead of treating a failed live removal as success.
            live = run(["exportfs", "-s"])
            host, prefix = target.rsplit("/", 1)
            entry = re.compile(
                rf"^{re.escape(directory)}\s+{re.escape(host)}(?:/{prefix})?\(", re.MULTILINE
            )
            if entry.search(live) or role(body.name) != "Primary":
                raise
        return {"role": "Primary", "live_applied": True}
    raise RuntimeError("Node is no longer DRBD Primary; retry")


class ACLPeer(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9.-]{0,62}$")
    address: str = Field(pattern=r"^https?://[^/]+$")
    token: str = Field(default="", repr=False)


class ACLUpdateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$")
    address: str
    remove: bool = False
    nodes: list[ACLPeer] = Field(min_length=2, max_length=64)
