"""Manager-side satellite onboarding, separate from legacy gateway creation."""

from __future__ import annotations

import ipaddress
import json
import secrets
from urllib.parse import urlparse

from .cluster.topology import NodeRole
from .storage_create import NodeDisks, replication_reserve_mib
from .storage_scaleout import SatelliteIn, capacity, review_empty, save


class StorageOnboarding:
    def _catalog(self):
        path = self.root / "scaleout.json"
        return json.loads(path.read_text()) if path.exists() else {"replicas": 2, "nodes": {}}

    def _save_catalog(self, state):
        save(self.root / "scaleout.json", state)

    def capacity_status(self, created, catalog=None):
        """One logical pool; allocated disk sizes never enlarge its thin-pool total."""
        if not created:
            return None
        state = self._catalog() if catalog is None else catalog
        rows = dict(state["nodes"])
        legacy = list(created.get("capacity_nodes", []))
        if not legacy:
            # Probe each selected node through its agent, even when the active
            # manager is not the controller. Used PVs need not appear in inventory.
            from .storage_capacity import node_capacity
            from .storage_cluster import remote

            for selection in created["spec"]["nodes"]:
                try:
                    member = self.cluster.member(selection["node"])
                    if not self.cluster.is_healthy(member):
                        raise ValueError("Node is offline")
                    name = created["spec"]["name"]
                    info = (
                        node_capacity(name)
                        if member.local
                        else remote(member, "GET", "/virtual-storage/capacity/" + name)
                    )
                    thin = info["thin_mib"]
                    legacy.append(
                        {
                            "node": selection["node"],
                            "raw_data_gib": info["data_gib"],
                            "usable_gib": max(0, (thin - replication_reserve_mib(thin)) // 1024),
                        }
                    )
                except Exception as exc:
                    legacy.append(
                        {
                            "node": selection["node"],
                            "raw_data_gib": None,
                            "usable_gib": None,
                            "error": str(exc),
                        }
                    )
        for row in legacy:
            rows[row["node"]] = row
        complete = len(created["spec"]["nodes"]) >= 2 and all(
            n.get("usable_gib") is not None for n in rows.values()
        )
        sizes = [n["usable_gib"] for n in rows.values() if n.get("usable_gib") is not None]
        distributed = None
        legacy_used = legacy_total = legacy_available = None
        from .hypervisor.distributed import CONFIG, Provider
        from .storage_distributed import provider_config

        if state.get("nodes") or CONFIG.exists():
            try:
                runtime = self.status()
                owner = self.cluster.member(runtime["controller_node"])
                config = provider_config(created, state, node=owner.name, owner=owner.name)
                if not owner.local:
                    config.update(
                        agent=owner.address, token=owner.agent_token or self.cluster._token
                    )
                distributed = Provider(config).capacity(state["replicas"])
            except Exception:
                pass
        for member in self.cluster.compute_members():
            try:
                if not self.cluster.is_healthy(member):
                    continue
                pool = next(
                    p
                    for p in member.driver.list_pools()
                    if p.name == created["spec"]["name"] and p.active
                )
                legacy_used = pool.allocation_gb
                legacy_total, legacy_available = pool.capacity_gb, pool.available_gb
                break
            except Exception:
                continue
        total = distributed["capacity_gib"] if distributed else None
        used = (
            legacy_used + distributed["allocated_gib"]
            if legacy_used is not None and distributed
            else None
        )
        available = max(0, total - used) if total is not None and used is not None else None
        if not state.get("nodes") and not CONFIG.exists():
            total, used, available = legacy_total, legacy_used, legacy_available
        return {
            "distributed": distributed,
            "combined_capacity_gib": total,
            "used_gib": used,
            "available_gib": available,
            "replicas": state["replicas"],
            "nodes": list(rows.values()),
            "complete": complete,
            "raw_data_gib": sum(n["raw_data_gib"] for n in rows.values()) if complete else None,
            "usable_by_rf": {str(k): capacity(sizes, k) if complete else None for k in (2, 3)},
            "legacy_size_gib": created["spec"].get("size_gib"),
            "legacy_replicas": 2,
        }

    def set_replication(self, replicas):
        if replicas not in (2, 3):
            raise ValueError("Select RF2 or RF3")
        self.cluster.require_quorum()

        runtime = self.status()
        created = runtime["created"]
        owner = self.cluster.member(runtime.get("controller_node")) if created else None
        if owner and not owner.local:
            state = runtime.get("scaleout", self._catalog())
            names = {n["node"] for n in created["spec"]["nodes"]} | set(state["nodes"])
            if len(names) < replicas:
                raise ValueError("RF3 requires at least three storage nodes")
            return self._forward_manager(
                owner, "PUT", "manager-replication", {"replicas": replicas}
            )

        def work(report):
            state = self._catalog()
            runtime = self.status()
            if not runtime["created"]:
                raise ValueError("Create Virtual Storage first")
            if not self.cluster.member(runtime.get("controller_node")).local:
                raise ValueError("LINSTOR controller ownership changed; retry")
            names = {n["node"] for n in runtime["created"]["spec"]["nodes"]} | set(state["nodes"])
            if len(names) < replicas:
                raise ValueError("RF3 requires at least three storage nodes")
            report("Saving default RF for distributed disks; legacy gateway remains RF2")
            state["replicas"] = replicas
            self._save_catalog(state)
            return {"replicas": replicas}

        return self.jobs.start("storage-rf", {"replicas": replicas}, work)

    def _add_member(self, node):
        self.cluster.require_quorum()
        member = self.cluster.member(node)
        if member.role != NodeRole.COMPUTE or not self.cluster.is_healthy(member):
            raise ValueError("Select an online compute node")
        runtime = self.status()
        created = runtime["created"]
        if not created:
            raise ValueError("Create Virtual Storage first")
        if node in {n["node"] for n in created["spec"]["nodes"]}:
            raise ValueError("This node already holds the legacy gateway")
        return member

    def _forward_manager(self, owner, method, path, payload):
        from .storage_cluster import remote

        return remote(
            owner,
            method,
            "/virtual-storage/" + path,
            json={
                **payload,
                "members": [
                    {
                        "name": m.name,
                        "address": m.address or self.cluster.local_agent,
                        "token": m.agent_token or getattr(self.cluster, "_token", ""),
                        "role": str(m.role),
                        "healthy": self.cluster.is_healthy(m),
                    }
                    for m in self.cluster.members()
                ],
            },
        )

    def _satellite(self, member, body, report):
        from .storage_cluster import remote
        from .storage_scaleout import satellite_disks
        from .storage_software import prepare_software

        if member.local:
            if body.action == "software":
                return prepare_software("satellite", False, self.root, report)
            return satellite_disks(
                member.driver, body, node=member.name, root=self.root, report=report
            )
        job = remote(member, "POST", "/virtual-storage/satellite", json=body.model_dump())
        return self._wait(member, job, report)

    def add_storage_node(
        self,
        node,
        data_disks,
        cache_disks,
        *,
        fingerprint,
        confirm_wipe=False,
        wipe_confirm_text="",
    ):
        selection = NodeDisks(
            node=node, data=data_disks, cache=cache_disks, fingerprint=fingerprint
        )
        if not confirm_wipe:
            raise ValueError("Confirm the selected disks before adding storage")
        self._add_member(node)
        owner = self.cluster.member(self.status().get("controller_node"))
        if not owner.local:
            from .storage_cluster import inventories

            review_empty(selection, inventories(self.cluster).get(node), wipe_confirm_text)
            return self._forward_manager(
                owner,
                "POST",
                "manager-add-node",
                {
                    "selection": selection.model_dump(),
                    "confirm_wipe": confirm_wipe,
                    "wipe_confirm_text": wipe_confirm_text,
                },
            )

        def work(report):
            return self._add_storage_node(selection, report, wipe_confirm_text)

        return self.jobs.start("add-storage-node", selection.model_dump(), work)

    def _add_storage_node(self, selection, report, wipe_confirm_text=""):
        from .storage_cluster import inventories

        member = self._add_member(selection.node)
        runtime = self.status()
        if not self.cluster.member(runtime.get("controller_node")).local:
            raise ValueError("LINSTOR controller ownership changed; retry")
        name = runtime["created"]["spec"]["name"]
        pool = "ibhv-" + name
        catalog = self._catalog()
        previous = catalog["nodes"].get(member.name)
        if previous:
            if previous["selection"] != selection.model_dump():
                raise ValueError("Node already added with different disks")
            return previous
        directory = self.root / "onboarding"
        path = directory / (member.name + ".json")
        transaction = json.loads(path.read_text()) if path.exists() else None
        if (
            transaction
            and not transaction.get("rolled_back")
            and transaction["selection"] != selection.model_dump()
        ):
            raise ValueError("A previous operation has different disks; inspect it first")
        if not transaction or transaction.get("rolled_back"):
            reviewed = review_empty(
                selection, inventories(self.cluster).get(member.name), wipe_confirm_text
            )
            transaction = {
                "selection": selection.model_dump(),
                "operation": secrets.token_hex(16),
                "created_node": False,
                "created_pool": False,
                "review": reviewed,
            }
            save(path, transaction)
        body = SatelliteIn(
            selection=selection,
            confirm_wipe=True,
            wipe_confirm_text=wipe_confirm_text,
            operation=transaction["operation"],
            name=name,
        )
        address = str(ipaddress.ip_address(urlparse(member.address).hostname))

        def command(*args):
            import subprocess

            done = subprocess.run(
                ["linstor", *args], capture_output=True, text=True, timeout=180, check=False
            )
            if done.returncode:
                raise RuntimeError((done.stderr or done.stdout)[-2000:])
            return done.stdout

        def record(**changes):
            transaction.update(changes)
            save(path, transaction)

        try:
            existing_pools = [
                p
                for p in self._linstor_list("storage-pool")
                if p["node_name"] == member.name and p["storage_pool_name"] == pool
            ]
            if existing_pools and not transaction["created_pool"]:
                raise ValueError("Storage pool exists without recorded ownership; inspect it")
            if any(r.get("node_name") == member.name for r in self._linstor_list("resource")):
                raise ValueError("Satellite already has resource assignments; inspect it first")
            report("1/4 Preparing DRBD and LINSTOR satellite software on " + member.name)
            self._satellite(member, body.model_copy(update={"action": "software"}), report)
            report("2/4 Registering satellite on the LINSTOR controller")
            nodes = self._linstor_list("node")
            match = next((n for n in nodes if n["name"] == member.name), None)
            if match:
                if transaction.get("node_uuid") and match.get("uuid") != transaction["node_uuid"]:
                    raise ValueError("LINSTOR node identity changed; inspect before retrying")
                if address not in {n["address"] for n in match.get("net_interfaces", [])}:
                    raise ValueError("Existing LINSTOR node has a different address")
                if str(match.get("type", "SATELLITE")).upper() != "SATELLITE":
                    raise ValueError("Existing LINSTOR node is not a satellite")
            else:
                # An ambiguous timeout/crash is never treated as proof of ownership.
                command("node", "create", member.name, address, "--node-type", "satellite")
                record(created_node=True)
                registered = next(n for n in self._linstor_list("node") if n["name"] == member.name)
                record(node_uuid=registered.get("uuid"))
            report("3/4 Preparing disks/cache; confirmed old data will be erased")
            result = self._satellite(member, body, report)
            record(provider=result)
            report("4/4 Registering the thin storage pool")
            pools = self._linstor_list("storage-pool")
            match = next(
                (
                    p
                    for p in pools
                    if p["node_name"] == member.name and p["storage_pool_name"] == pool
                ),
                None,
            )
            if match:
                if transaction.get("pool_uuid") and match.get("uuid") != transaction["pool_uuid"]:
                    raise ValueError("LINSTOR pool identity changed; inspect before retrying")
                if not transaction["created_pool"]:
                    raise ValueError("Storage pool exists without recorded ownership; inspect it")
            else:
                command("storage-pool", "create", "lvmthin", member.name, pool, pool + "/thin")
                record(created_pool=True)
                registered = next(
                    p
                    for p in self._linstor_list("storage-pool")
                    if p["node_name"] == member.name and p["storage_pool_name"] == pool
                )
                record(pool_uuid=registered.get("uuid"))
            row = {**result, "selection": selection.model_dump()}
            catalog["nodes"][member.name] = row
            self._save_catalog(catalog)
            errors = self.sync_distributed_config(
                runtime["created"], catalog, runtime["controller_node"]
            )
            if errors:
                report("Distributed config delivery pending: " + ", ".join(sorted(errors)))
            return row
        except Exception as exc:
            try:
                # Never delete a provider/node which has acquired resource assignments.
                resources = self._linstor_list("resource")
                if any(r.get("node_name") == member.name for r in resources):
                    raise ValueError("Satellite has resource assignments; inspect before rollback")
                pools = [
                    p
                    for p in self._linstor_list("storage-pool")
                    if p["node_name"] == member.name and p["storage_pool_name"] == pool
                ]
                if pools and not transaction["created_pool"]:
                    raise ValueError("Unowned storage pool; inspect before rollback")
                if pools:
                    if (
                        transaction.get("pool_uuid")
                        and pools[0].get("uuid") != transaction["pool_uuid"]
                    ):
                        raise ValueError("LINSTOR pool identity changed; retain it for inspection")
                    command("storage-pool", "delete", member.name, pool)
                    record(created_pool=False)
                self._satellite(member, body.model_copy(update={"action": "rollback"}), report)
                if transaction["created_node"]:
                    node = next(
                        (n for n in self._linstor_list("node") if n["name"] == member.name), None
                    )
                    if (
                        node
                        and transaction.get("node_uuid")
                        and node.get("uuid") != transaction["node_uuid"]
                    ):
                        raise ValueError("LINSTOR node identity changed; retain it for inspection")
                    # Other pools also prevent deletion of a node we created.
                    if any(
                        p["node_name"] == member.name
                        and p["storage_pool_name"] != "DfltDisklessStorPool"
                        for p in self._linstor_list("storage-pool")
                    ):
                        raise ValueError("Satellite has other pools; retain node for inspection")
                    if node:
                        command("node", "delete", member.name)
                    record(created_node=False)
                record(rolled_back=True)
            except Exception as cleanup:
                raise RuntimeError(f"{exc}; rollback pending: {cleanup}") from exc
            raise
