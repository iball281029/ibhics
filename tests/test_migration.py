"""Live migration between the manager's node and a remote agent, on fake hypervisors."""

from concurrent.futures import Executor, Future

import pytest
from fastapi.testclient import TestClient
from test_cluster import TOKEN, Agents, Clock, join

from ibhics.cluster import Cluster, NodeRole
from ibhics.hypervisor.fake import FakeDriver
from ibhics.manager import create_app
from ibhics.manager.migrations import MigrationManager

NFS = {"name": "shared", "type": "nfs", "host": "nas1", "export": "/vms"}


class Inline(Executor):
    def submit(self, fn, *args, **kwargs):
        future = Future()
        fn(*args, **kwargs)
        future.set_result(None)
        return future


class Env:
    def __init__(self, tmp_path, busy=lambda _vm: False):
        self.node1 = FakeDriver(memory_mb=65536, demo_console=False)
        self.node2 = FakeDriver(memory_mb=262144, demo_console=False)
        self.node1.peers = {"node2": self.node2}
        self.node2.peers = {"node1": self.node1}
        self.agents = Agents()
        self.agents.add("http://node2:8007", "node2", NodeRole.COMPUTE, self.node2)
        self.agents.add("http://witness:8007", "witness", NodeRole.WITNESS)
        self.clock = Clock()
        self.cluster = Cluster(
            token=TOKEN,
            heartbeat_timeout=15,
            state_path=tmp_path / "cluster.json",
            client_factory=self.agents.client,
            clock=self.clock,
        )
        self.cluster.add_local("node1", self.node1)
        self.migrations = MigrationManager(
            self.cluster, local_host="node1", busy=busy, executor=Inline()
        )
        self.client = TestClient(create_app(self.cluster, migrations=self.migrations))
        assert join(self.client, "node2", "compute", "http://node2:8007").status_code == 201
        assert join(self.client, "witness", "witness", "http://witness:8007").status_code == 201

    def add_shared_pool(self):
        for node in ("node1", "node2"):
            resp = self.client.post(f"/api/v1/nodes/{node}/pools", json=NFS)
            assert resp.status_code == 201, resp.text

    def create_vm(self, name, pool="default", node="node1", memory_mb=2048, start=True):
        body = {"name": name, "memory_mb": memory_mb, "node": node, "disks": [{"size_gb": 10}]}
        body["disks"][0]["pool"] = pool
        resp = self.client.post("/api/v1/vms", json=body)
        assert resp.status_code == 201, resp.text
        uuid = resp.json()["uuid"]
        if start:
            assert self.client.post(f"/api/v1/vms/{uuid}/start").status_code == 200
        return uuid

    def migrate(self, uuid, **body):
        return self.client.post(f"/api/v1/vms/{uuid}/migrate", json=body)

    def where(self, uuid):
        return self.client.get(f"/api/v1/vms/{uuid}").json()["node"]


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def test_live_migration_on_shared_storage(env):
    env.add_shared_pool()
    uuid = env.create_vm("web", pool="shared")
    env.node1.write_disk(uuid, 0, 0, b"guest data")

    resp = env.migrate(uuid, node="node2")
    assert resp.status_code == 202, resp.text
    job = resp.json()
    assert job["source"] == "node1" and job["target"] == "node2"
    assert job["live"] is True and job["copy_storage"] is False

    assert env.where(uuid) == "node2"
    assert env.client.get(f"/api/v1/vms/{uuid}").json()["state"] == "running"
    assert env.node2.read_disk(uuid, 0).startswith(b"guest data")
    [done] = env.client.get("/api/v1/migrations").json()
    assert done["state"] == "done" and done["finished"]


def test_local_disks_are_copied_unless_refused(env):
    uuid = env.create_vm("db")  # "default" is a local directory pool on each node

    refused = env.migrate(uuid, node="node2", copy_storage=False)
    assert refused.status_code == 409
    assert "local to node1" in refused.json()["detail"]

    resp = env.migrate(uuid, node="node2")
    assert resp.json()["copy_storage"] is True
    assert env.where(uuid) == "node2"


def test_stopped_vm_moves_only_on_shared_storage(env):
    env.add_shared_pool()
    shared = env.create_vm("cold-shared", pool="shared", start=False)
    local = env.create_vm("cold-local", start=False)

    resp = env.migrate(shared, node="node2")
    assert resp.json()["live"] is False
    assert env.where(shared) == "node2"

    resp = env.migrate(local, node="node2")
    assert resp.status_code == 409
    assert "start it first" in resp.json()["detail"]


def test_destination_needs_the_pool_and_memory(env):
    env.client.post("/api/v1/nodes/node1/pools", json=NFS)  # only on node1
    uuid = env.create_vm("app", pool="shared")
    resp = env.migrate(uuid, node="node2")
    assert resp.status_code == 409
    assert "node2 has no storage pool 'shared'" in resp.json()["detail"]

    big = env.create_vm("big", memory_mb=300000)
    resp = env.migrate(big, node="node2")
    assert resp.status_code == 409
    assert "not enough free memory" in resp.json()["detail"]


def test_destination_is_chosen_when_omitted(env):
    uuid = env.create_vm("auto")
    assert env.migrate(uuid).json()["target"] == "node2"
    resp = env.migrate(uuid, node="node2")
    assert resp.status_code == 409
    assert "already on node2" in resp.json()["detail"]
    # back again, through node2's agent
    assert env.migrate(uuid).json()["target"] == "node1"
    assert env.where(uuid) == "node1"


def test_failed_migration_is_recorded_and_vm_stays(env):
    env.node1.peers = {}  # node1's libvirtd cannot reach node2
    uuid = env.create_vm("stuck")
    assert env.migrate(uuid, node="node2").status_code == 202
    [job] = env.client.get("/api/v1/migrations").json()
    assert job["state"] == "failed"
    assert "cannot connect to qemu+tls://node2/system" in job["error"]
    assert env.where(uuid) == "node1"


def test_evacuate_moves_what_it_can_and_explains_the_rest(env):
    env.add_shared_pool()
    running = env.create_vm("r1", node="node2")
    shared_off = env.create_vm("s1", pool="shared", node="node2", start=False)
    local_off = env.create_vm("l1", node="node2", start=False)

    resp = env.client.post("/api/v1/nodes/node2/evacuate")
    assert resp.status_code == 202
    jobs = {j["vm"]: j for j in resp.json()}
    assert jobs["r1"]["target"] == "node1" and jobs["r1"]["state"] == "done"
    assert jobs["s1"]["state"] == "done"
    assert jobs["l1"]["state"] == "failed" and "start it first" in jobs["l1"]["error"]
    assert env.where(running) == env.where(shared_off) == "node1"
    assert env.where(local_off) == "node2"


def test_migration_needs_quorum(env):
    uuid = env.create_vm("q")
    env.agents.down |= {"http://node2:8007", "http://witness:8007"}
    env.clock.now += 60
    env.cluster.refresh()
    assert env.migrate(uuid, node="node2").status_code == 503


def test_vm_being_backed_up_does_not_move(tmp_path):
    env = Env(tmp_path, busy=lambda vm: vm == "busy")
    uuid = env.create_vm("busy")
    resp = env.migrate(uuid, node="node2")
    assert resp.status_code == 409
    assert "backup" in resp.json()["detail"]


def test_transport_uris(env):
    node1, node2 = env.cluster.members()[:2]
    assert env.migrations.uri(node2) == "qemu+tls://node2/system"
    ssh = MigrationManager(env.cluster, transport="ssh", local_host="10.0.0.11")
    assert ssh.uri(node1) == "qemu+ssh://root@10.0.0.11/system"
    with pytest.raises(ValueError):
        MigrationManager(env.cluster, transport="telnet")


def test_agent_rejects_other_destinations(env):
    agent = env.agents.client("http://node2:8007", TOKEN)
    resp = agent.request("POST", "/vms/x/migrate", json={"dest_uri": "file:///etc/passwd"})
    assert resp.status_code == 422


def test_change_host_and_storage(env):
    # VMware's "change both": to node2, then its disk onto node2's hybrid pool.
    resp = env.client.post("/api/v1/nodes/node2/pools", json={"name": "hybrid01", "type": "dir"})
    assert resp.status_code == 201, resp.text
    uuid = env.create_vm("npm-vm")
    bad = env.migrate(uuid, node="node2", disks=[{"index": 0, "pool": "nope"}])
    assert bad.status_code == 409 and "no active storage pool" in bad.json()["detail"]
    resp = env.migrate(uuid, node="node2", disks=[{"index": 0, "pool": "hybrid01"}])
    assert resp.status_code == 202, resp.text
    assert resp.json()["disk_pools"] == {"0": "hybrid01"}
    vm = env.client.get(f"/api/v1/vms/{uuid}").json()
    assert vm["node"] == "node2" and vm["disks"][0]["pool"] == "hybrid01"
    [done] = env.client.get("/api/v1/migrations").json()
    assert done["state"] == "done" and done["step"] == ""


class Files:
    """Records the UEFI/seed file staging calls a driver receives."""

    def __init__(self, driver, files=None):
        self.staged, self.removed = [], []
        driver.migration_files = lambda _uuid: dict(files or {})
        driver.stage_migration_files = self.stage
        driver.remove_migration_files = self.remove

    def stage(self, files):
        self.staged.append(files)
        return sorted(files)

    def remove(self, paths):
        self.removed.append(sorted(paths))
        return sorted(paths)


NVRAM = "/var/lib/libvirt/qemu/nvram/vm_VARS.qcow2"
SEED = "/var/lib/ibhics/seeds/vm-seed.iso"


def test_uefi_and_seed_files_travel_with_the_vm(env):
    source = Files(env.node1, {NVRAM: b"vars\x00\xff", SEED: b"seed"})
    target = Files(env.node2)
    uuid = env.create_vm("uefi")
    assert env.migrate(uuid, node="node2").status_code == 202
    [job] = env.client.get("/api/v1/migrations").json()
    assert job["state"] == "done", job
    # through node2's agent: the bytes arrive intact
    assert target.staged == [{NVRAM: b"vars\x00\xff", SEED: b"seed"}]
    assert target.removed == []
    assert source.removed == [[SEED, NVRAM]]
    assert env.where(uuid) == "node2"


def test_failed_migration_removes_the_staged_files(env):
    env.node1.peers = {}
    Files(env.node1, {NVRAM: b"vars"})
    target = Files(env.node2)
    uuid = env.create_vm("uefi")
    env.migrate(uuid, node="node2")
    [job] = env.client.get("/api/v1/migrations").json()
    assert job["state"] == "failed"
    assert target.removed == [[NVRAM]]
    assert env.where(uuid) == "node1"


def test_staging_refusal_stops_the_migration(env):
    Files(env.node1, {NVRAM: b"vars"})

    def refuse(_files):
        from ibhics.hypervisor import InvalidState

        raise InvalidState(f"another VM here already uses {NVRAM}")

    env.node2.stage_migration_files = refuse
    uuid = env.create_vm("uefi")
    env.migrate(uuid, node="node2")
    [job] = env.client.get("/api/v1/migrations").json()
    assert job["state"] == "failed" and "already uses" in job["error"]
    assert env.where(uuid) == "node1"


def test_target_refreshes_the_vm_pools_before_moving(env):
    env.add_shared_pool()
    uuid = env.create_vm("fresh", pool="shared", start=False)
    seen = []
    env.node2.refresh_pools = lambda names: seen.append(list(names))
    assert env.migrate(uuid, node="node2").status_code == 202
    assert ["shared"] in seen and env.where(uuid) == "node2"


@pytest.mark.parametrize("kind", ["disk", "lvm"])
def test_same_local_device_on_two_nodes_requires_disk_copy(env, kind):
    for node in ("node1", "node2"):
        response = env.client.post(
            f"/api/v1/nodes/{node}/pools",
            json={"name": "local-device", "type": kind, "device": "/dev/sdb", "confirm_wipe": True},
        )
        assert response.status_code == 201, response.text
    uuid = env.create_vm("local-device-vm", pool="local-device")
    assert env.migrate(uuid, node="node2", copy_storage=False).status_code == 409
    response = env.migrate(uuid, node="node2")
    assert response.status_code == 202, response.text
    assert response.json()["copy_storage"] is True
    assert env.where(uuid) == "node2"


@pytest.mark.parametrize("missing_node", ["node1", "node2"])
def test_live_plan_names_node_missing_certificates(env, missing_node):
    from ibhics.hypervisor import InvalidState

    uuid = env.create_vm("cert-check")
    calls = []

    def status(member):
        calls.append(member.name)
        return {
            "control": None if member.name == missing_node else {"renew": False},
            "migration": {"renew": False},
        }

    env.migrations.certificate_status = status
    with pytest.raises(InvalidState, match=f"Migration certificate missing on node {missing_node}"):
        env.migrations.plan(uuid, "node2")
    assert len(calls) == len(set(calls))


def test_certificate_check_unavailable_and_other_transports_preserve_behavior(env):
    uuid = env.create_vm("cert-fallback")

    def unavailable(member):
        raise RuntimeError("old agent")

    env.migrations.certificate_status = unavailable
    assert env.migrations.plan(uuid, "node2").target.name == "node2"
    env.migrations.certificate_status = lambda m: {"control": None, "migration": None}
    for transport in ("tcp", "ssh"):
        env.migrations._transport = transport
        assert env.migrations.plan(uuid, "node2").target.name == "node2"


def test_join_missing_signer_publishes_in_app_warning(env):
    import threading

    from test_migration_tls import FakePKI

    from ibhics.manager.migration_tls import MigrationTLS

    tls = MigrationTLS(env.cluster, "10.0.0.1", pki=FakePKI(False), tls_known=True)
    app = create_app(env.cluster, migrations=env.migrations, migration_tls=tls)
    finished = threading.Event()
    event = tls.event

    def record(*args, **kwargs):
        event(*args, **kwargs)
        finished.set()

    tls.event = record
    env.agents.add("http://node3:8007", "node3", NodeRole.COMPUTE, FakeDriver())
    response = join(TestClient(app), "node3", "compute", "http://node3:8007")
    assert response.status_code == 201
    assert finished.wait(2)
    alert = app.state.notifications.view()["events"][0]
    assert alert["event_id"] == "node.migration_cert_missing"
    assert alert["level"] == "warning" and "node3" in alert["message"]
    from ibhics.manager.events import CATALOG

    assert CATALOG[alert["event_id"]]["in_app"] is True
    assert CATALOG[alert["event_id"]]["email"] is False


def test_automatic_plan_checks_source_certificates_once(env):
    uuid = env.create_vm("cert-cache")
    env.agents.add("http://node3:8007", "node3", NodeRole.COMPUTE, FakeDriver())
    assert join(env.client, "node3", "compute", "http://node3:8007").status_code == 201
    calls = []

    def status(member):
        calls.append(member.name)
        return {"control": {"renew": False}, "migration": {"renew": False}}

    env.migrations.certificate_status = status
    env.migrations.plan(uuid)
    assert calls.count("node1") == 1
    assert set(calls) == {"node1", "node2", "node3"}
