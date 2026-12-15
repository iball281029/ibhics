"""Authenticated manager jobs executed by the original storage controller agent."""

from __future__ import annotations

from types import SimpleNamespace

from pydantic import Field

from .cluster.remote import AgentClient
from .cluster.topology import NodeRole
from .storage_acl import ACLPeer
from .storage_cluster import StorageController
from .storage_jobs import StorageJobs
from .storage_scaleout import AddNodeIn, RFIn


class ManagerMember(ACLPeer):
    role: NodeRole
    healthy: bool


class ManagerAddNodeIn(AddNodeIn):
    members: list[ManagerMember] = Field(min_length=1, max_length=64)


class ManagerRFIn(RFIn):
    members: list[ManagerMember] = Field(min_length=1, max_length=64)


class ManagerCluster:
    """A per-job snapshot of membership checked by the authenticated manager."""

    def __init__(self, members, name, driver, token):
        names = [m.name for m in members]
        if len(set(names)) != len(names) or name not in names:
            raise ValueError("Unique members including the controller are required")
        self._members = []
        try:
            for m in members:
                self._members.append(
                    SimpleNamespace(
                        name=m.name,
                        display_name=m.name,
                        address=m.address,
                        role=m.role,
                        agent_token=m.token or token,
                        local=m.name == name,
                        driver=driver if m.name == name else None,
                        client=AgentClient(m.address, m.token or token),
                        healthy=m.healthy,
                    )
                )
            if self.member(name).role != NodeRole.COMPUTE:
                raise ValueError("The controller must be a compute node")
        except Exception:
            self.close()
            raise

    def members(self):
        return self._members

    def compute_members(self):
        return [m for m in self._members if m.role == NodeRole.COMPUTE]

    def member(self, name):
        member = next((m for m in self._members if m.name == name), None)
        if member is None:
            raise ValueError("Unknown storage cluster member")
        return member

    def is_healthy(self, member):
        return member.healthy

    def require_quorum(self):
        # Only an authenticated manager that already checked quorum submits jobs.
        if sum(m.healthy for m in self._members) <= len(self._members) // 2:
            raise ValueError("Storage operations require cluster quorum")

    def close(self):
        for member in self._members:
            member.client._http.close()


class ManagerJobs(StorageJobs):
    def __init__(self, root, cluster):
        super().__init__(root)
        self.cluster = cluster

    def start(self, kind, payload, work):
        def perform(report):
            try:
                return work(report)
            finally:
                self.cluster.close()

        # The endpoint handles errors before the worker takes ownership.
        return super().start(kind, payload, perform)


def manager_job(body, *, name, driver, token, root):
    if not (root / "created.json").exists():
        raise ValueError("This node is not the LINSTOR controller; create Virtual Storage first")
    cluster = ManagerCluster(body.members, name, driver, token)
    try:
        controller = StorageController(cluster, root)
        if controller.status().get("controller_node") != name:
            raise ValueError("This node is not the LINSTOR controller")
        controller.jobs = ManagerJobs(root / "manager-jobs", cluster)
        if isinstance(body, ManagerAddNodeIn):
            selection = body.selection
            return controller.add_storage_node(
                selection.node,
                selection.data,
                selection.cache,
                fingerprint=selection.fingerprint,
                confirm_wipe=body.confirm_wipe,
                wipe_confirm_text=body.wipe_confirm_text,
            )
        return controller.set_replication(body.replicas)
    except Exception:
        cluster.close()
        raise
