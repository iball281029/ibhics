"""Cluster file service routing. The gateway primary is independent of manager leadership."""

from __future__ import annotations

from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from ..cluster.remote import NodeUnavailable
from ..fileshare import VIRTUAL_ROOT, FileShares, ShareIn, UserIn
from .cluster_storage import storage_identity


class PasswordIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: SecretStr = Field(min_length=8, max_length=256)


class SharePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    protocols: list[str] | None = None
    smb_users: list[str] | None = None
    nfs_clients: list[str] | None = None
    read_only: bool | None = None
    soft_limit_gb: float | None = None
    description: str | None = None
    allow_any: bool | None = None


def register(api: APIRouter, cluster, storage_controller, *, service=None, notifications=None):
    service = service or FileShares()

    def call(member, action, scope, body=None):
        if member.local:
            if action == "list":
                return service.list(scope)
            if action == "usage":
                return service.usage(scope)
            if action == "users-apply":
                service.apply_users(body)
                if scope == "virtualstorage":
                    service.install_unit()
                return {"ok": True}
            root = None
            require_mount = False
            payload = dict(body or {})
            operation = payload.pop("operation")
            if operation == "put":
                root = (
                    str(VIRTUAL_ROOT)
                    if scope == "virtualstorage"
                    else member.driver.pool_path(payload["pool"].split(":", 1)[1])
                )
                if scope == "local":
                    pool_name = payload["pool"].split(":", 1)[1]
                    require_mount = next(
                        str(p.type) == "disk"
                        for p in member.driver.list_pools()
                        if p.name == pool_name
                    )
            return service.mutate(scope, operation, payload, root=root, require_mount=require_mount)
        return member.driver.fileshares(action, scope, body)

    def virtual():
        runtime = storage_controller.status()
        created = runtime.get("created")
        if not created:
            return None
        if created["spec"]["name"] != "virtualstorage":
            raise HTTPException(409, "File shares currently supports gateway virtualstorage only")
        status = (runtime.get("resource") or {}).get("status", {})
        primary = status.get("primary")
        if status.get("service") != "Started" or not primary:
            raise HTTPException(503, "Virtual Storage has no confirmed active primary")
        try:
            member = cluster.member(primary)
        except Exception:
            raise HTTPException(503, "Storage primary is not a known compute node") from None
        return member, "virtualstorage", created["spec"]["virtual_ip"]

    def node_address(member):
        address = member.address or cluster.local_agent
        return urlsplit(address).hostname if address else member.name

    def targets():
        result = []
        active = virtual()
        if active:
            result.append(active)
        result.extend(
            (m, "local", node_address(m)) for m in cluster.compute_members(healthy_only=False)
        )
        return result

    def rows(*, strict=False):
        result, users = [], []
        for member, scope, address in targets():
            try:
                data = call(member, "list", scope)
            except NodeUnavailable:
                if strict or scope != "local":
                    raise
                continue  # The available gateway remains manageable after a peer fails.
            users.extend({**u, "scope": scope, "node": member.name} for u in data["users"])
            for s in data["shares"]:
                result.append(
                    {
                        **s,
                        "node": member.name,
                        "scope": scope,
                        "address": address,
                        "smb_address": f"\\\\{address}\\{s['name']}",
                        "nfs_address": f"{address}:{s['path']}",
                    }
                )
        return result, users

    def locate(name):
        shares, _ = rows()
        match = [s for s in shares if s["name"] == name]
        if len(match) != 1:
            raise HTTPException(404, "share not found or ambiguous")
        return match[0]

    def check_admin(request, allow_any):
        user = getattr(request.state, "user", None)
        if allow_any and (user is None or str(user.role) != "admin"):
            raise HTTPException(403, "allow_any requires an authenticated administrator")

    def choose(pool):
        if pool == "virtualstorage":
            target = virtual()
            if not target:
                raise HTTPException(409, "Virtual Storage is not configured")
            return target[:2]
        node, sep, name = pool.partition(":")
        if not sep:
            raise ValueError("local pool must be node:pool")
        if len(cluster.compute_members(healthy_only=False)) > 1:
            # One cluster, one pool: a share on one node's disk would vanish with it.
            raise ValueError(
                "in a cluster, file shares live on Virtual Storage; choose virtualstorage"
            )
        member = cluster.member(node)
        found = next((p for p in member.driver.list_pools() if p.name == name), None)
        if not found or not found.active or storage_identity(node, found)[1] != "local":
            raise ValueError("choose an active node-local directory pool")
        if str(found.type) not in {"dir", "disk"}:
            raise ValueError("only directory or filesystem pools support local file shares")
        return member, "local"

    @api.get("/shares")
    def listing():
        shares, _ = rows()
        return shares

    @api.get("/shares/usage")
    def usage():
        result = []
        for member, scope, _ in targets():
            try:
                result.extend(call(member, "usage", scope))
            except NodeUnavailable:
                if scope != "local":
                    raise
        return result

    @api.post("/shares", status_code=201)
    def create(body: ShareIn, request: Request):
        cluster.require_quorum()
        check_admin(request, body.allow_any)
        if any(s["name"] == body.name for s in rows(strict=True)[0]):
            raise HTTPException(409, "share already exists")
        member, scope = choose(body.pool)
        if scope == "virtualstorage":
            for peer in cluster.compute_members(healthy_only=False):
                call(peer, "users-apply", scope, {})
        call(member, "apply", scope, {"operation": "put", **body.model_dump()})
        return locate(body.name)

    @api.patch("/shares/{name}")
    def update(name: str, body: SharePatch, request: Request):
        cluster.require_quorum()
        existing = locate(name)
        fields = {k: existing[k] for k in ShareIn.model_fields}
        fields.update(body.model_dump(exclude_unset=True))
        data = ShareIn.model_validate(fields)
        check_admin(request, data.allow_any)
        member = cluster.member(existing["node"])
        call(member, "apply", existing["scope"], {"operation": "put", **data.model_dump()})
        return locate(name)

    @api.delete("/shares/{name}")
    def delete(name: str, delete_data: bool = False, confirm_name: str = ""):
        cluster.require_quorum()
        existing = locate(name)
        return call(
            cluster.member(existing["node"]),
            "apply",
            existing["scope"],
            {
                "operation": "delete",
                "name": name,
                "delete_data": delete_data,
                "confirm_name": confirm_name,
            },
        )

    @api.get("/share-users")
    def users():
        # One row per user: every node keeps a local replica of the same account.
        seen = {}
        for u in rows()[1]:
            if u["name"] not in seen or u["scope"] == "virtualstorage":
                seen[u["name"]] = u
        return list(seen.values())

    def user_target():
        active = virtual()
        return active[:2] if active else (cluster.compute_members(healthy_only=False)[0], "local")

    def put_user(data):
        cluster.require_quorum()
        member, scope = user_target()
        payload = {
            "operation": "user-put",
            "name": data.name,
            "password": data.password.get_secret_value(),
        }
        for peer in cluster.compute_members(healthy_only=False):
            try:
                call(peer, "apply", "local", payload)
                if scope == "virtualstorage":
                    call(peer, "users-apply", scope, {})
            except Exception as exc:
                if "apt install samba" in str(exc):
                    raise HTTPException(
                        503, f"Samba unavailable on {peer.name}; run: apt install samba"
                    ) from None
                raise HTTPException(
                    503,
                    "Share credential sync incomplete on "
                    + peer.name
                    + "; restore node access and retry using Change password",
                ) from None
        if scope == "virtualstorage":
            return call(member, "apply", scope, payload)["users"]
        return call(member, "list", scope)["users"]

    @api.post("/share-users", status_code=201)
    def create_user(body: UserIn):
        _, authoritative = user_target()
        if any(u["name"] == body.name and u["scope"] == authoritative for u in rows()[1]):
            raise HTTPException(409, "share user already exists; use change password")
        return put_user(body)

    @api.post("/share-users/{name}/password")
    def password(name: str, body: PasswordIn):
        if not any(u["name"] == name for u in rows()[1]):
            raise HTTPException(404, "share user not found")
        return put_user(UserIn(name=name, password=body.password))

    @api.delete("/share-users/{name}")
    def delete_user(name: str = ""):
        cluster.require_quorum()
        member, scope = user_target()
        shares, _ = rows()
        if any(name in s["smb_users"] for s in shares):
            raise HTTPException(409, "share user is still in use")
        payload = {"operation": "user-delete", "name": name}
        for peer in cluster.compute_members(healthy_only=False):
            if any(u["name"] == name for u in call(peer, "list", "local")["users"]):
                call(peer, "apply", "local", payload)
        if scope == "virtualstorage":
            return call(member, "apply", scope, payload)["users"]
        return call(member, "list", scope)["users"]

    def monitor():
        if notifications is None:
            return
        for entry in usage():
            if entry["warning"]:
                critical = entry["warning"] == "100%"
                notifications.event(
                    "files.soft_limit_exceeded" if critical else "files.soft_limit_near",
                    f"File share {entry['name']} reached {entry['warning']} "
                    "of its soft limit; writes continue",
                    f"files:{entry['name']}:{entry['warning']}",
                )

    return monitor
