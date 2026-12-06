"""Narrow, role-checked operations for a gateway's LINSTOR external file."""

from __future__ import annotations

import hashlib
import ipaddress
import re
import subprocess
import time
import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class GatewayACLIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$")
    address: str
    remove: bool = False
    action: str = Field(default="inspect", pattern=r"^(inspect|apply)$")
    digest: str = Field(default="", pattern=r"^([a-f0-9]{64})?$")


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


def edit_clients(content, address, remove=False):
    target = clientspec(address)
    rows = exports(content)
    matching = {i for i, match in rows if match[2] == target}
    lines = content.splitlines(keepends=True)
    if remove:
        if len(matching) == len(rows):
            raise ValueError("Cannot remove the last gateway client")
        return "".join(line for i, line in enumerate(lines) if i not in matching)
    if matching:
        return content
    first_index, first = rows[0]
    line = lines[first_index]
    new_id = max(int(match[1]) for _, match in rows) + 1
    # Replace only ID and client; preserve whitespace, quoting, CRLF and options.
    line = line[: first.start(2)] + target + line[first.end(2) :]
    line = line[: first.start(1)] + str(new_id) + line[first.end(1) :]
    if not line.rstrip().endswith(","):
        line = line.rstrip("\r\n") + "," + ("\r\n" if line.endswith("\r\n") else "\n")
    lines.insert(rows[-1][0] + 1, line)
    result = "".join(lines)
    exports(result)
    return result


def digest(content):
    return hashlib.sha256(content.encode()).hexdigest()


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
        return {"role": role(body.name)}
    if not body.digest:
        raise ValueError("Expected config digest is required")
    for attempt in range(11):
        try:
            # read_bytes preserves CRLF, so the controller's digest matches exactly.
            content = path.read_bytes().decode()
            if digest(content) == body.digest:
                break
        except FileNotFoundError:
            pass
        if attempt == 10:
            raise RuntimeError("Gateway config has not reached this satellite")
        time.sleep(0.2)
    rows = exports(content)
    matches = [match for _, match in rows if match[2] == target]
    if bool(matches) == body.remove:
        raise ValueError("Persisted gateway client does not match requested operation")
    current_role = role(body.name)
    if current_role == "Primary":
        # A removed entry is gone from the file; use the same export's remaining template.
        template = matches[0] if matches else rows[0][1]
        directory, fsid, options = template[3], template[4], template[5]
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
    # Recheck after file polling/parsing, immediately before invoking systemctl.
    if role(body.name) != "Secondary":
        raise RuntimeError("DRBD role changed before secondary reload; retry")
    run(["systemctl", "reload", "drbd-reactor"])
    return {"role": "Secondary", "reloaded": True}


class ACLPeer(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9.-]{0,62}$")
    address: str = Field(pattern=r"^https?://[^/]+$")
    token: str = Field(default="", repr=False)


class ACLUpdateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$")
    address: str
    remove: bool = False
    nodes: list[ACLPeer] = Field(min_length=2, max_length=2)
