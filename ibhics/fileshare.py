"""Node-owned file services. Never rewrite gateway exports or reactor configuration.

Only the mounted gateway primary may open shared state. Linux/Samba credentials are
node-local projections of the private state, never returned by the public API.
"""

from __future__ import annotations

import argparse
import copy
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

NAME = r"^[a-z][a-z0-9-]{0,30}$"
VIRTUAL_ROOT = Path("/srv/gateway-exports/virtualstorage")
SHARED_STATE = Path("/srv/ha/internal/virtualstorage/ibhics-shares.json")
LOCAL_STATE = Path("/var/lib/ibhics/shares.json")


class ShareIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=NAME)
    pool: str = Field(min_length=1, max_length=150)
    protocols: list[Literal["smb", "nfs"]] = Field(min_length=1, max_length=2)
    smb_users: list[str] = Field(default_factory=list, max_length=100)
    nfs_clients: list[str] = Field(default_factory=list, max_length=100)
    read_only: bool = False
    soft_limit_gb: float | None = Field(default=None, gt=0, le=1048576, allow_inf_nan=False)
    description: str = Field(default="", max_length=500)
    allow_any: bool = False

    @model_validator(mode="after")
    def validate_access(self):
        if len(set(self.protocols)) != len(self.protocols):
            raise ValueError("duplicate protocols")
        if self.name in {"global", "homes", "printers", "print", "ipc", "iso"}:
            raise ValueError("reserved Samba share name")
        if any(not re.fullmatch(NAME, n) for n in self.smb_users):
            raise ValueError("invalid share user")
        if "smb" in self.protocols and not self.smb_users:
            raise ValueError("SMB needs at least one share user")
        if "nfs" in self.protocols and not self.nfs_clients:
            raise ValueError("NFS needs at least one client network")
        self.nfs_clients = list(
            dict.fromkeys(str(ipaddress.ip_network(c, strict=True)) for c in self.nfs_clients)
        )
        if not self.allow_any and any(
            ipaddress.ip_network(c).prefixlen == 0 for c in self.nfs_clients
        ):
            raise ValueError("all-network access requires administrator allow_any")
        return self


class UserIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=NAME, max_length=27)
    password: SecretStr = Field(min_length=8, max_length=256)


def nt_hash(password: str) -> str:
    """MD4 of UTF-16LE, independent of OpenSSL's optional legacy provider."""
    data = password.encode("utf-16le")
    length = len(data) * 8
    data += b"\x80" + b"\0" * ((55 - len(data)) % 64) + struct.pack("<Q", length)
    state = [0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476]
    for offset in range(0, len(data), 64):
        words = struct.unpack("<16I", data[offset : offset + 64])
        a, b, c, d = state
        for round_no in range(3):
            for i in range(16):
                if round_no == 0:
                    k, shift, constant = i, (3, 7, 11, 19)[i % 4], 0
                    value = (b & c) | (~b & d)
                elif round_no == 1:
                    k, shift, constant = (i % 4) * 4 + i // 4, (3, 5, 9, 13)[i % 4], 0x5A827999
                    value = (b & c) | (b & d) | (c & d)
                else:
                    k = (0, 8, 4, 12, 2, 10, 6, 14, 1, 9, 5, 13, 3, 11, 7, 15)[i]
                    shift, constant, value = (3, 9, 11, 15)[i % 4], 0x6ED9EBA1, b ^ c ^ d
                v = (a + value + words[k] + constant) & 0xFFFFFFFF
                a, b, c, d = d, ((v << shift) | (v >> (32 - shift))) & 0xFFFFFFFF, b, c
        state = [(x + y) & 0xFFFFFFFF for x, y in zip(state, (a, b, c, d), strict=True)]
    return struct.pack("<4I", *state).hex().upper()


def private_write(path: Path, text: str, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".ibhics-", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class FileShares:
    def __init__(self, *, base=Path("/"), run=subprocess.run, mounted=os.path.ismount):
        self.base, self.run, self.mounted = Path(base), run, mounted

    def path(self, path):
        return self.base / str(path).lstrip("/")

    def command(self, args, *, check=True, input=None, timeout=20):
        result = self.run(
            args, input=input, capture_output=True, text=True, timeout=timeout, check=False
        )
        if check and result.returncode:
            # Command output can contain credentials. Never interpolate it or argv.
            raise ValueError(f"File service command failed: {args[0]}; inspect node service logs")
        return result

    def state_path(self, scope):
        if scope not in ("local", "virtualstorage"):
            raise ValueError("unknown file service scope")
        if scope == "virtualstorage":
            if not all(self.mounted(self.path(p)) for p in (VIRTUAL_ROOT, SHARED_STATE.parent)):
                raise ValueError("Virtual Storage is not mounted on this storage primary")
            return self.path(SHARED_STATE)
        return self.path(LOCAL_STATE)

    def read(self, scope):
        path = self.state_path(scope)
        return json.loads(path.read_text()) if path.exists() else {"shares": {}, "users": {}}

    @contextmanager
    def locked(self):
        path = self.path("/run/lock/ibhics-fileshares.lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def save(self, scope, state):
        private_write(self.state_path(scope), json.dumps(state, indent=2))

    def list(self, scope):
        state = self.read(scope)
        return {
            "shares": list(state["shares"].values()),
            "users": [
                {"name": name, "username": "ibs-" + name, "uid": u["uid"]}
                for name, u in state["users"].items()
            ],
        }

    def usage(self, scope):
        result = []
        deadline = time.monotonic() + 5
        for share in self.read(scope)["shares"].values():
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError("usage measurement budget exhausted")
                done = self.command(
                    ["du", "-sx", "-B1", "--", share["path"]], timeout=min(3, remaining)
                )
                used = int(done.stdout.split()[0])
            except (ValueError, IndexError, subprocess.TimeoutExpired):
                used = None
            limit = share.get("soft_limit_gb")
            ratio = used / (limit * 1024**3) if used is not None and limit else None
            result.append(
                {
                    "name": share["name"],
                    "used_bytes": used,
                    "warning": "100%"
                    if ratio is not None and ratio >= 1
                    else "90%"
                    if ratio is not None and ratio >= 0.9
                    else None,
                }
            )
        return result

    def samba_available(self):
        if self.command(
            ["which", "smbd", "testparm", "pdbedit", "smbcontrol"], check=False
        ).returncode:
            raise ValueError("Samba is unavailable on this node; run: apt install samba")

    def _passdb(self):
        out = self.command(
            ["testparm", "-s", "--parameter-name=passdb backend"], check=False
        ).stdout.strip()
        return out.split()[0] if out else "tdbsam"

    def apply_users(self, users):
        if not users:
            return
        self.samba_available()
        for name, entry in users.items():
            if (
                not re.fullmatch(NAME, name)
                or len(name) > 27
                or not 62000 <= entry["uid"] < 65000
                or not re.fullmatch(r"[A-F0-9]{32}", entry["nt_hash"])
            ):
                raise ValueError("invalid private share user state")
            account = "ibs-" + name
            uid = str(entry["uid"])
            group = self.command(["getent", "group", account], check=False)
            if group.returncode:
                if not self.command(["getent", "group", uid], check=False).returncode:
                    raise ValueError("share GID collision; choose another user name")
                self.command(["groupadd", "-g", uid, account])
            elif group.stdout.split(":")[2] != uid:
                raise ValueError("existing Linux account has a different share GID")
            current = self.command(["getent", "passwd", account], check=False)
            if current.returncode:
                if not self.command(["getent", "passwd", uid], check=False).returncode:
                    raise ValueError("share UID collision; choose another user name")
                self.command(
                    [
                        "useradd",
                        "-r",
                        "-M",
                        "-u",
                        uid,
                        "-g",
                        uid,
                        "-s",
                        "/usr/sbin/nologin",
                        account,
                    ]
                )
            elif current.stdout.split(":")[2:4] != [uid, uid]:
                raise ValueError("existing Linux account has a different share UID")
            # [UX]: normal account, password never expires; LCT now, so Samba does not
            # demand a password change. pdbedit cannot import from a pipe (it imports
            # nothing and exits 0), so use a private temporary file.
            record = (
                f"{account}:{uid}:XXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX:"
                f"{entry['nt_hash']}:[UX         ]:LCT-{int(time.time()):08X}:\n"
            )
            run_dir = self.path("/run")
            run_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile("w", dir=run_dir, prefix="ibhics-smb-") as f:
                f.write(record)
                f.flush()
                self.command(["pdbedit", "-i", f"smbpasswd:{f.name}", "-e", self._passdb()])
            found = self.command(["pdbedit", "-L", "-u", account], check=False)
            if found.returncode or not found.stdout.startswith(account + ":"):
                raise ValueError(f"Samba did not accept share user {name}")

    def _combined(self, scope, state):
        other = "local" if scope == "virtualstorage" else "virtualstorage"
        try:
            peer = self.read(other)
        except ValueError:
            peer = {"shares": {}, "users": {}}
        overlap = set(peer["shares"]) & set(state["shares"])
        if overlap:
            raise ValueError("share name already used in another storage scope")
        return {**peer["shares"], **state["shares"]}

    def _samba(self, shares):
        conf = self.path("/etc/samba/smb.conf")
        include = self.path("/etc/samba/ibhics-shares.conf")
        old = conf.read_text() if conf.exists() else "[global]\n"
        old_mode = conf.stat().st_mode & 0o777 if conf.exists() else 0o644
        generated = include.read_text() if include.exists() else None
        smb = [s for s in shares.values() if "smb" in s["protocols"]]
        sections = {n.lower() for n in re.findall(r"^\s*\[([^]]+)\]", old, re.M)}
        if sections & set(shares):
            raise ValueError("name conflicts with an existing Samba share")
        if not smb and generated is None:
            return  # No SMB share has ever been configured: no Samba changes.
        self.samba_available()
        # testparm expands other includes, so user-maintained shares there are protected too.
        expanded = self.command(["testparm", "-s", str(conf)]).stdout
        ours = set(re.findall(r"^\[([^]]+)\]", generated or "", re.M))
        external = set(re.findall(r"^\s*\[([^]]+)\]", expanded, re.M)) - ours
        if {n.lower() for n in external} & {s["name"] for s in smb}:
            raise ValueError("name conflicts with an included Samba share")
        line = "include = /etc/samba/ibhics-shares.conf"
        updated = old
        if not re.search(r"^\s*include\s*=\s*/etc/samba/ibhics-shares\.conf\s*$", old, re.M):
            global_section = re.search(r"^\s*\[global\]\s*$", old, re.M | re.I)
            if not global_section:
                raise ValueError("smb.conf needs an existing [global] section")
            following = re.search(r"^\s*\[", old[global_section.end() :], re.M)
            end = global_section.end() + following.start() if following else len(old)
            updated = old[:end].rstrip("\n") + "\n    " + line + "\n" + old[end:]
        text = "# Managed by ibHiCS File shares\n"
        for share in smb:
            text += (
                f"[{share['name']}]\n    path = {share['path']}\n"
                f"    valid users = {' '.join('ibs-' + u for u in share['smb_users'])}\n"
                f"    read only = {'yes' if share['read_only'] else 'no'}\n"
                "    browseable = yes\n    create mask = 0660\n    directory mask = 0770\n"
            )
        backup = conf.with_name("smb.conf.pre-ibhics-shares")
        if updated != old and not backup.exists():
            private_write(backup, old)
        private_write(include, text, 0o644)
        if updated != old:
            private_write(conf, updated, conf.stat().st_mode & 0o777 if conf.exists() else 0o644)
        try:
            self.command(["testparm", "-s", str(conf)])
            if self.command(["systemctl", "is-active", "--quiet", "smbd"], check=False).returncode:
                self.command(["systemctl", "start", "smbd"])
            else:
                self.command(["smbcontrol", "smbd", "reload-config"])
        except Exception:
            private_write(conf, old, old_mode)
            if generated is None:
                include.unlink(missing_ok=True)
            else:
                private_write(include, generated, 0o644)
            raise

    def _export(self, share, remove=False):
        if "nfs" not in share["protocols"]:
            return
        for cidr in share["nfs_clients"]:
            client = f"[{cidr}]" if ipaddress.ip_network(cidr).version == 6 else cidr
            target = f"{client}:{share['path']}"
            if remove:
                self.command(["exportfs", "-u", target])
            else:
                fsid = int(uuid.UUID(share["uuid"])) % (2**31 - 1) + 1
                options = (
                    f"{'ro' if share['read_only'] else 'rw'},root_squash,sync,"
                    f"no_subtree_check,fsid={fsid}"
                )
                self.command(["exportfs", "-o", options, target])

    def _apply(self, scope, state, old):
        shares = self._combined(scope, state)
        for share in state["shares"].values():
            if "smb" in share["protocols"]:
                self.samba_available()
            target = self.path(share["path"])
            root = self.path(share["root"]).resolve()
            if target.is_symlink() or target.resolve() != root / ".ibhics-shares" / share["name"]:
                raise ValueError("share path escapes its pool")
            if share.get("require_mount") and not self.mounted(root):
                raise ValueError("storage filesystem pool is not mounted")
            if not root.is_dir():
                raise ValueError("storage pool is unavailable")
            target.mkdir(parents=True, exist_ok=True, mode=0o770)
            # A stable group per share grants its SMB users access without making
            # unrelated shares world-writable. NFS clients use the same numeric GID.
            gid = str(100000 + int(hashlib.sha256(share["name"].encode()).hexdigest()[:7], 16))
            group = "ibs-s-" + hashlib.sha256(share["name"].encode()).hexdigest()[:16]
            current = self.command(["getent", "group", group], check=False)
            if current.returncode:
                if not self.command(["getent", "group", gid], check=False).returncode:
                    raise ValueError("share GID collision")
                self.command(["groupadd", "-g", gid, group])
            elif current.stdout.split(":")[2] != gid:
                raise ValueError("existing share group has a different GID")
            prior = old["shares"].get(share["name"], {})
            for user in set(prior.get("smb_users", [])) - set(share["smb_users"]):
                self.command(["gpasswd", "-d", "ibs-" + user, group])
            for user in share["smb_users"]:
                self.command(["usermod", "-a", "-G", group, "ibs-" + user])
            self.command(["chown", ":" + gid, str(target)])
            self.command(["chmod", "2770", str(target)])
        self._samba(shares)
        if scope == "local" and any("nfs" in s["protocols"] for s in state["shares"].values()):
            self.command(["systemctl", "start", "nfs-server"])
        try:
            for share in old["shares"].values():
                self._export(share, remove=True)
            for share in state["shares"].values():
                self._export(share)
        except Exception:
            self._samba(self._combined(scope, old))
            for share in state["shares"].values():
                self._export(share, remove=True)
            for share in old["shares"].values():
                self._export(share)
            raise

    def install_unit(self):
        unit = self.path("/etc/systemd/system/ibhics-fileshare@.service")
        text = (
            "[Unit]\nDescription=ibHiCS File shares (%i)\n"
            "DefaultDependencies=no\nPartOf=drbd-services@%i.target\n"
            "After=drbd-services@%i.target\nBefore=shutdown.target\nConflicts=shutdown.target\n"
            "[Service]\nType=oneshot\nRemainAfterExit=yes\n"
            "ExecStart=/opt/ibhics/venv/bin/python -m ibhics.fileshare start %i\n"
            "ExecStop=/opt/ibhics/venv/bin/python -m ibhics.fileshare stop %i\n"
            "[Install]\nWantedBy=drbd-services@%i.target\n"
        )
        local = self.path("/etc/systemd/system/ibhics-fileshare-local.service")
        local_text = (
            "[Unit]\nDescription=ibHiCS local File shares\nAfter=local-fs.target\n"
            "[Service]\nType=oneshot\nRemainAfterExit=yes\nRestart=on-failure\nRestartSec=15\n"
            "ExecStart=/opt/ibhics/venv/bin/python -m ibhics.fileshare start local\n"
            "ExecStop=/opt/ibhics/venv/bin/python -m ibhics.fileshare stop local\n"
            "[Install]\nWantedBy=multi-user.target\n"
        )
        if not local.exists() or local.read_text() != local_text:
            private_write(local, local_text, 0o644)
        local_wants = self.path("/etc/systemd/system/multi-user.target.wants")
        local_wants.mkdir(parents=True, exist_ok=True)
        if not (local_wants / local.name).is_symlink():
            (local_wants / local.name).symlink_to("../" + local.name)
        wants = self.path("/etc/systemd/system/drbd-services@virtualstorage.target.wants")
        link = wants / "ibhics-fileshare@virtualstorage.service"
        changed = not unit.exists() or unit.read_text() != text or not link.is_symlink()
        if changed:
            private_write(unit, text, 0o644)
            wants.mkdir(parents=True, exist_ok=True)
            if not link.is_symlink():
                link.symlink_to("../ibhics-fileshare@.service")
            self.command(["systemctl", "daemon-reload"])

    def lifecycle(self, scope, start):
        with self.locked():
            state = self.read(scope)
            if not self.state_path(scope).exists():
                return
            if start:
                if scope == "virtualstorage":
                    # Refresh the local replica before any subsequent local service
                    # restart, so failover cannot restore an obsolete NT hash.
                    local = self.read("local")
                    local["users"] = copy.deepcopy(state["users"])
                    self.save("local", local)
                else:
                    try:
                        shared = self.read("virtualstorage")
                        if self.state_path("virtualstorage").exists():
                            state["users"] = shared["users"]
                    except ValueError:
                        pass
                self.apply_users(state["users"])
            self._apply(
                scope,
                state if start else {"shares": {}, "users": {}},
                {"shares": {}, "users": {}} if start else state,
            )

    def mutate(self, scope, operation, body, *, root=None, require_mount=False):
        from pydantic import ValidationError

        try:
            result = self._mutate(scope, operation, body, root=root, require_mount=require_mount)
        except ValidationError:
            raise ValueError(
                "invalid file share details; check names, access rules and password length"
            ) from None
        if result["shares"]:
            self.install_unit()
            unit = (
                "ibhics-fileshare@virtualstorage"
                if scope == "virtualstorage"
                else "ibhics-fileshare-local"
            )
            self.command(["systemctl", "start", unit])
        return result

    def _mutate(self, scope, operation, body, *, root=None, require_mount=False):
        with self.locked():
            old = self.read(scope)
            state = copy.deepcopy(old)
            name = body.get("name", "")
            if operation == "put":
                data = ShareIn.model_validate(body)
                if not root or not Path(root).is_absolute() or re.search(r"[\s\x00-\x1f;#%]", root):
                    raise ValueError("pool needs an absolute safe filesystem path")
                if scope == "virtualstorage" and Path(root) != VIRTUAL_ROOT:
                    raise ValueError("invalid gateway storage root")
                if not set(data.smb_users) <= state["users"].keys():
                    raise ValueError("unknown share users")
                previous = state["shares"].get(name)
                if previous and previous["pool"] != data.pool:
                    raise ValueError("moving a share between pools is unsupported")
                record = data.model_dump()
                record["require_mount"] = require_mount
                record["nfs_gid"] = 100000 + int(hashlib.sha256(name.encode()).hexdigest()[:7], 16)
                record.update(
                    uuid=previous["uuid"] if previous else str(uuid.uuid4()),
                    root=root,
                    path=str(Path(root) / ".ibhics-shares" / name),
                )
                state["shares"][name] = record
            elif operation == "delete":
                if body.get("delete_data") and body.get("confirm_name") != name:
                    raise ValueError("data deletion requires confirmation matching the share name")
                if name not in state["shares"]:
                    raise ValueError("share not found")
                del state["shares"][name]
            elif operation == "user-put":
                data = UserIn.model_validate(body)
                uid = 62000 + int(hashlib.sha256(data.name.encode()).hexdigest()[:8], 16) % 3000
                if any(u["uid"] == uid and n != data.name for n, u in state["users"].items()):
                    raise ValueError("share UID collision; choose another user name")
                state["users"][data.name] = {
                    "uid": uid,
                    "nt_hash": nt_hash(data.password.get_secret_value()),
                }
            elif operation == "user-delete":
                if any(name in s["smb_users"] for s in state["shares"].values()):
                    raise ValueError("share user is still in use")
                if name not in state["users"]:
                    raise ValueError("share user not found")
                del state["users"][name]
            else:
                raise ValueError("unknown file service operation")
            self.apply_users(state["users"])
            self._apply(scope, state, old)
            if operation == "user-delete":
                account = "ibs-" + name
                existing = self.command(["pdbedit", "-L", "-u", account], check=False)
                if any(line.startswith(account + ":") for line in existing.stdout.splitlines()):
                    self.command(["pdbedit", "-x", account])
            try:
                self.save(scope, state)
            except Exception:
                if operation == "user-delete":
                    self.apply_users(old["users"])
                self._apply(scope, old, state)
                raise
            if operation == "delete" and body.get("delete_data"):
                previous = old["shares"][name]
                target = self.path(previous["path"])
                expected = self.path(previous["root"]).resolve() / ".ibhics-shares" / name
                if target.is_symlink() or target.resolve() != expected:
                    raise ValueError("refusing to erase a share outside its pool")
                if target.exists():
                    shutil.rmtree(target)
            return self.list(scope)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("start", "stop"))
    parser.add_argument("scope", choices=("virtualstorage", "local"))
    args = parser.parse_args()
    FileShares().lifecycle(args.scope, args.action == "start")


if __name__ == "__main__":
    main()
