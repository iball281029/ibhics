"""Cluster desired networks. Reading/bootstrap never changes a node's networking."""

from __future__ import annotations

import copy
import json
import logging
import threading
import time
from dataclasses import asdict
from functools import wraps
from pathlib import Path

from ..hypervisor import InvalidState, NetworkSpec
from .schemas import NetworkIn, NetworkOut


def install_network_routes(api, app, cluster, edge, edge_state: Path | None):
    path = edge_state.with_name("networks.json") if edge_state else None
    deleted_path = edge_state.with_name("networks-deleted.json") if edge_state else None
    desired = json.loads(path.read_text()) if path and path.exists() else {}
    deleted = (
        set(json.loads(deleted_path.read_text()))
        if deleted_path and deleted_path.exists()
        else set()
    )
    bootstrapped = bool(path and path.exists())
    lock = threading.RLock()

    def serialized(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            with lock:
                return fn(*args, **kwargs)

        return wrapped

    def atomic(file, value):
        if file:
            file.parent.mkdir(parents=True, exist_ok=True)
            temp = file.with_suffix(".tmp")
            temp.write_text(json.dumps(value, indent=2))
            temp.replace(file)

    def save():
        # Tombstones first: a crash must not resurrect an old name during adoption.
        atomic(deleted_path, sorted(deleted))
        atomic(path, desired)

    def state_undo():
        old_desired, old_deleted = copy.deepcopy(desired), set(deleted)

        def restore():
            desired.clear()
            desired.update(old_desired)
            deleted.clear()
            deleted.update(old_deleted)
            save()

        return restore

    def record(name, vlan, previous=None, bridge=None):
        prior = previous or desired.get(name, {})
        desired[name] = {
            **prior,
            "name": name,
            "vlan": vlan,
            "bridge": bridge or (f"ibr{vlan}" if vlan is not None else "br0"),
            "revision": prior.get("revision", 0) + 1,
            "updated": time.time(),
        }

    def snapshot():
        nonlocal bootstrapped
        nodes = []
        for member in cluster.compute_members():
            try:
                nodes.append((member, member.driver.list_networks()))
            except Exception:
                logging.getLogger(__name__).warning(
                    "network inventory unavailable: %s", member.name
                )
        changed = False
        for _, nets in nodes:
            for net in nets:
                if net.name not in desired and net.name not in deleted:
                    record(net.name, net.vlan, bridge=net.bridge)
                    changed = True
        if changed:
            save()
        bootstrapped = True
        return nodes

    def consumers(driver, name):
        used = [
            f"VM {v.spec.name}"
            for v in driver.list_vms()
            if any(n.network == name for n in v.spec.nics)
        ]
        try:
            used += [
                f"Container {c.spec.name}"
                for c in driver.containers().list()
                if any(n["network"] == name for n in c.spec.interfaces())
            ]
        except NotImplementedError:
            pass
        return used

    def edge_guard(name):
        cfg = edge.config
        if any(r.network == name for r in cfg.routers) or any(
            name in (r.src, r.dst) for r in cfg.rules
        ):
            raise InvalidState(
                f"firewall rules or a router use {name!r}: change them before rename/delete"
            )

    def view(nodes):
        found = {
            name: NetworkOut(
                name=name,
                vlan=d["vlan"],
                bridge=d.get("bridge") or (f"ibr{d['vlan']}" if d["vlan"] is not None else "br0"),
                revision=d["revision"],
            )
            for name, d in desired.items()
            if name not in deleted
        }
        for member, nets in nodes:
            for net in nets:
                out = found.setdefault(net.name, NetworkOut(**asdict(net)))
                out.nodes.append(member.name)
                out.configurations[member.name] = {"bridge": net.bridge, "vlan": net.vlan}
                problem = (
                    "deleted network still present"
                    if net.name in deleted
                    else ("VLAN differs from desired" if net.vlan != out.vlan else "")
                )
                if problem:
                    out.drift.append({"node": member.name, "problem": problem})
        for name, out in found.items():
            if name in deleted:
                continue
            for member in cluster.compute_members(healthy_only=False):
                if member.name not in out.nodes:
                    out.drift.append({"node": member.name, "problem": "missing or offline"})
        return sorted(found.values(), key=lambda n: (n.vlan or 0, n.name))

    @api.get("/networks", response_model=list[NetworkOut])
    @serialized
    def list_networks() -> list[NetworkOut]:
        return view(snapshot())

    def validate(name, body, nodes):
        body.to_spec().validate()
        if name == "default" or body.name == "default":
            raise InvalidState("the default network is the LAN itself and stays")
        if body.name != name and body.name in desired:
            raise InvalidState(f"a network named {body.name!r} already exists")
        reserved = body.name != name and any(
            body.name in d.get("previous_names", []) for d in desired.values()
        )
        if reserved and (
            {m.name for m, _ in nodes}
            != {m.name for m in cluster.compute_members(healthy_only=False)}
            or any(n.name == body.name for _, nets in nodes for n in nets)
        ):
            raise InvalidState(f"name {body.name!r} is reserved until offline renames finish")
        for other, d in desired.items():
            if other != name and d["vlan"] == body.vlan:
                raise InvalidState(f"VLAN {body.vlan} already has network {other!r}")
        for _, nets in nodes:
            for net in nets:
                if net.name != name and (net.name == body.name or net.vlan == body.vlan):
                    raise InvalidState(f"network name or VLAN already used by {net.name!r}")

    def release_alias(name):
        for d in desired.values():
            if name in d.get("previous_names", []):
                d["previous_names"] = [s for s in d["previous_names"] if s != name]

    def rollback(undo, original):
        errors = []
        for action in reversed(undo):
            try:
                action()
            except Exception as exc:
                errors.append(str(exc))
        if errors:
            raise InvalidState(
                f"{original}; rollback incomplete: {'; '.join(errors)}"
            ) from original

    @api.post("/networks", response_model=NetworkOut, status_code=201)
    @serialized
    def create_network(body: NetworkIn) -> NetworkOut:
        cluster.require_quorum()
        nodes = snapshot()
        if body.name in desired:
            raise InvalidState(f"a network named {body.name!r} already exists")
        validate(None, body, nodes)
        undo = [state_undo()]
        try:
            for member, _ in nodes:
                member.driver.create_network(body.to_spec())
                undo.append(lambda m=member: m.driver.delete_network(body.name))
            record(body.name, body.vlan)
            deleted.discard(body.name)
            release_alias(body.name)
            save()
        except Exception as exc:
            rollback(undo, exc)
            raise
        return next(n for n in view(snapshot()) if n.name == body.name)

    @api.patch("/networks/{name}", response_model=NetworkOut)
    @api.put("/networks/{name}", response_model=NetworkOut)
    @serialized
    def update_network(name: str, body: NetworkIn) -> NetworkOut:
        cluster.require_quorum()
        nodes = snapshot()
        validate(name, body, nodes)
        if name not in desired:
            raise InvalidState(f"no network named {name!r}")
        if name != body.name:
            edge_guard(name)
        prior = dict(desired[name])
        undo = [state_undo()]
        try:
            # Rename everywhere first, then retag everywhere. Never stop a consumer.
            for member, nets in nodes:
                old = next((n for n in nets if n.name == name), None)
                if old and name != body.name:
                    member.driver.rename_network(name, body.name)
                    undo.append(lambda m=member: m.driver.rename_network(body.name, name))
            for member, nets in nodes:
                old = next((n for n in nets if n.name == name), None)
                if old is None:
                    member.driver.create_network(body.to_spec())
                    undo.append(lambda m=member: m.driver.delete_network(body.name))
                elif old.vlan != body.vlan:
                    member.driver.retag_network(body.name, body.vlan)
                    undo.append(lambda m=member, v=old.vlan: m.driver.retag_network(body.name, v))
            record(body.name, body.vlan, prior)
            if name != body.name:
                desired[body.name]["previous_names"] = list(
                    dict.fromkeys([*prior.get("previous_names", []), name])
                )
                desired.pop(name)
                deleted.add(name)
            deleted.discard(body.name)
            release_alias(body.name)
            save()
        except Exception as exc:
            rollback(undo, exc)
            raise
        return next(n for n in view(snapshot()) if n.name == body.name)

    @serialized
    def sync_all_networks() -> list[str]:
        if not cluster.has_quorum():
            return []
        first_inventory = not bootstrapped
        nodes = snapshot()
        if first_inventory:
            return []  # Bootstrap records the union without changing any node.
        changed = []
        for member, nets in nodes:
            driver = member.driver
            current = {n.name: n for n in nets}
            for name, d in desired.items():
                if name == "default" or name in deleted:
                    continue
                try:
                    if name not in current:
                        old = next((s for s in d.get("previous_names", []) if s in current), None)
                        if old:
                            current[name] = driver.rename_network(old, name)
                            current.pop(old)
                        else:
                            current[name] = driver.create_network(NetworkSpec(name, d["vlan"]))
                        changed.append(f"{name}@{member.name}")
                    if current[name].vlan != d["vlan"]:
                        driver.retag_network(name, d["vlan"])
                        changed.append(f"{name}@{member.name}")
                except Exception:
                    logging.getLogger(__name__).exception(
                        "could not reconcile %s@%s", name, member.name
                    )
            for name in deleted & current.keys():
                try:
                    if not consumers(driver, name):
                        driver.delete_network(name)
                        changed.append(f"{name}@{member.name}")
                except Exception:
                    logging.getLogger(__name__).exception(
                        "could not remove %s@%s", name, member.name
                    )
        return changed

    app.state.sync_networks = sync_all_networks

    @api.post("/networks/{name}/sync", response_model=NetworkOut)
    @serialized
    def sync_network(name: str) -> NetworkOut:
        cluster.require_quorum()
        nodes = snapshot()
        if name not in desired and name not in deleted:
            raise InvalidState(f"no network named {name!r}")
        before = next((n for n in view(nodes) if n.name == name), NetworkOut(name=name, bridge=""))
        sync_all_networks()
        return next(
            (n for n in view(snapshot()) if n.name == name),
            before.model_copy(update={"nodes": [], "configurations": {}, "drift": []}),
        )

    @api.delete("/networks/{name}", status_code=204)
    @serialized
    def delete_network(name: str) -> None:
        cluster.require_quorum()
        if name == "default":
            raise InvalidState("the default network is the LAN itself and stays")
        nodes = snapshot()
        edge_guard(name)
        for member, _ in nodes:
            used = consumers(member.driver, name)
            if used:
                raise InvalidState(f"network {name!r} is in use: {', '.join(used)}")
        restore = state_undo()
        try:
            deleted.add(name)
            desired.pop(name, None)
            save()
        except Exception as exc:
            rollback([restore], exc)
            raise
        sync_all_networks()
