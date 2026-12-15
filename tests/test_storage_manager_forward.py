"""Manager failover sends storage mutations to the original controller agent."""

import json
import threading
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from test_storage_scaleout import empty as empty
from test_storage_scaleout import manager as manager
from test_storage_workflow import wait_done

from ibhics.agent import create_agent_app
from ibhics.cluster.topology import NodeRole
from ibhics.hypervisor.fake import FakeDriver
from ibhics.storage_cluster import StorageController, inventories
from ibhics.storage_jobs import StorageJobs


@pytest.fixture
def forwarded(manager):
    controller, body, created, calls, nodes, pools, resources = manager
    members = [controller.cluster.member(n) for n in ("node1", "node2", "node3")]
    for i, member in enumerate(members, 1):
        member.local = i == 2  # active manager has moved from controller node1 to node2
        member.role = NodeRole.COMPUTE
        member.address = "" if member.local else f"http://10.0.0.{i}:8007"
        member.agent_token = "" if member.local else f"token-{i}"
    controller.cluster.members = lambda: members
    controller.cluster.local_agent = "http://10.0.0.2:8007"
    controller.cluster._token = "cluster-token"
    return manager


@pytest.mark.parametrize("operation", ["add", "rf"])
def test_manager_forwards_owner_job_and_members(forwarded, monkeypatch, operation):
    controller, body, created, calls, _, _, _ = forwarded
    catalog = {"replicas": 2, "nodes": {"node3": {}}}
    monkeypatch.setattr(
        controller,
        "status",
        lambda: {"created": created, "controller_node": "node1", "scaleout": catalog},
    )
    requests = []
    owner_job = {"id": "owner-job", "state": "queued", "kind": "storage-rf"}

    def remote(owner, method, path, **kwargs):
        requests.append((owner.name, method, path, kwargs["json"]))
        return owner_job

    monkeypatch.setattr("ibhics.storage_cluster.remote", remote)
    if operation == "add":
        result = controller.add_storage_node(
            "node3",
            body.selection.data,
            body.selection.cache,
            fingerprint=body.selection.fingerprint,
            confirm_wipe=True,
            wipe_confirm_text="node3",
        )
        payload = {
            "selection": body.selection.model_dump(),
            "confirm_wipe": True,
            "wipe_confirm_text": "node3",
        }
        method, path = "POST", "manager-add-node"
    else:
        result = controller.set_replication(3)
        payload = {"replicas": 3}
        method, path = "PUT", "manager-replication"
    payload["members"] = [
        {
            "name": f"node{i}",
            "address": f"http://10.0.0.{i}:8007",
            "role": "compute",
            "token": "cluster-token" if i == 2 else f"token-{i}",
            "healthy": True,
        }
        for i in (1, 2, 3)
    ]
    assert result is owner_job
    assert requests == [("node1", method, "/virtual-storage/" + path, payload)]
    assert calls == []
    assert controller.jobs.history() == []
    assert not (controller.root / "scaleout.json").exists()


@pytest.mark.parametrize(
    "failure,match",
    [
        ("quorum", "quorum"),
        ("offline", "online compute"),
        ("witness", "online compute"),
        ("missing", "Create Virtual"),
        ("legacy", "legacy gateway"),
        ("checkbox", "Confirm the selected"),
        ("selection", "validation error"),
        ("dirty", "exact node name"),
        ("fingerprint", "changed"),
    ],
)
def test_manager_rejects_before_forward(forwarded, empty, monkeypatch, failure, match):
    controller, body, created, calls, _, _, _ = forwarded
    selection = body.selection.model_dump()
    confirm = True
    _, current = empty
    if failure == "quorum":

        def no_quorum():
            raise ValueError("no quorum")

        controller.cluster.require_quorum = no_quorum
    elif failure == "offline":
        controller.cluster.is_healthy = lambda _: False
    elif failure == "witness":
        controller.cluster.member("node3").role = NodeRole.WITNESS
    elif failure == "missing":
        monkeypatch.setattr(controller, "status", lambda: {"created": None})
    elif failure == "legacy":
        selection["node"] = "node2"
    elif failure == "checkbox":
        confirm = False
    elif failure == "selection":
        selection["data"] = ["/dev/sda1"]
    elif failure == "dirty":
        current["disks"][0]["contents"] = "xfs"
    elif failure == "fingerprint":
        selection["fingerprint"] = "b" * 64
    monkeypatch.setattr("ibhics.storage_cluster.inventories", lambda _: {"node3": current})
    monkeypatch.setattr("ibhics.storage_cluster.remote", lambda *a, **k: pytest.fail("forwarded"))
    with pytest.raises(ValueError, match=match):
        controller.add_storage_node(
            selection["node"],
            selection["data"],
            selection["cache"],
            fingerprint=selection["fingerprint"],
            confirm_wipe=confirm,
        )
    assert calls == []


def test_manager_checks_remote_rf_node_count(forwarded, monkeypatch):
    controller, _, _, _, _, _, _ = forwarded
    monkeypatch.setattr("ibhics.storage_cluster.remote", lambda *a, **k: pytest.fail("forwarded"))
    with pytest.raises(ValueError, match="three storage nodes"):
        controller.set_replication(3)


@pytest.fixture
def owner_agent(manager, empty, monkeypatch, tmp_path):
    controller, body, created, calls, _, _, _ = manager
    _, current = empty
    root = tmp_path / "virtual-storage-runtime"
    root.mkdir()
    (root / "created.json").write_text(json.dumps(created))
    monkeypatch.setattr(
        StorageController, "_gateway", staticmethod(lambda: [{"name": "virtualstorage"}])
    )
    monkeypatch.setattr(StorageController, "_linstor_list", staticmethod(controller._linstor_list))
    monkeypatch.setattr("ibhics.storage_cluster.inventories", inventories)
    driver = FakeDriver()
    local_inventories = []

    def inventory(local_driver):
        assert local_driver is driver
        local_inventories.append(True)
        return current

    monkeypatch.setattr("ibhics.storage_cluster.inventory", inventory)
    clients, requests = [], []
    entered, release, closed = threading.Event(), threading.Event(), threading.Event()
    release.set()

    class Client:
        def __init__(self, address, token):
            self.address, self.token = address, token
            self._http = self
            self.is_closed = False
            clients.append(self)

        def close(self):
            self.is_closed = True
            if all(c.is_closed for c in clients):
                closed.set()

        def request(self, method, path, **kwargs):
            assert not self.is_closed
            requests.append((self.address, method, path, kwargs))
            if path == "/virtual-storage/distributed-config":
                assert method == "PUT"
                result = {"configured": True}
            elif path == "/virtual-storage/inventory":
                result = current
            elif path == "/virtual-storage/satellite":
                assert kwargs["json"]["confirm_wipe"] is True
                assert kwargs["json"]["wipe_confirm_text"] == "node3"
                entered.set()
                assert release.wait(3)
                result = {"id": "satellite-job"}
            elif path == "/virtual-storage/job":
                result = {
                    "id": "satellite-job",
                    "state": "done",
                    "step": "Completed",
                    "result": {
                        "node": "node3",
                        "provider": "ibhv-virtualstorage/thin",
                        "raw_data_gib": 200,
                        "usable_gib": 180,
                    },
                }
            else:
                pytest.fail(path)
            return httpx.Response(200, json=result)

    monkeypatch.setattr("ibhics.storage_manager_agent.AgentClient", Client)
    app = create_agent_app(
        "node1", NodeRole.COMPUTE, "secret", driver, storage_root=tmp_path / "virtual-storage"
    )
    client = TestClient(app, headers={"X-Ibhics-Token": "secret"})
    payload = {
        "selection": body.selection.model_dump(),
        "confirm_wipe": True,
        "wipe_confirm_text": "node3",
        "members": [
            {
                "name": f"node{i}",
                "address": f"http://10.0.0.{i}:8007",
                "token": f"token-{i}",
                "role": "compute",
                "healthy": True,
            }
            for i in (1, 2, 3)
        ],
    }
    return SimpleNamespace(
        client=client,
        payload=payload,
        root=root,
        clients=clients,
        requests=requests,
        entered=entered,
        release=release,
        closed=closed,
        calls=calls,
        local_inventories=local_inventories,
    )


def test_agent_executes_shim_and_keeps_clients_until_job_finishes(owner_agent):
    env = owner_agent
    env.release.clear()
    try:
        response = env.client.post("/agent/v1/virtual-storage/manager-add-node", json=env.payload)
        assert response.status_code == 202, response.text
        assert env.entered.wait(3)
        assert not any(c.is_closed for c in env.clients)
    finally:
        env.release.set()
    job = wait_done(StorageJobs(env.root / "manager-jobs"))
    assert job["id"] == response.json()["id"] and job["state"] == "done", job
    assert env.closed.wait(3)
    assert env.local_inventories
    assert [c.token for c in env.clients] == ["token-1", "token-2", "token-3"]
    assert len([r for r in env.requests if r[2] == "/virtual-storage/job"]) == 2
    catalog = json.loads((env.root / "scaleout.json").read_text())
    assert catalog["nodes"]["node3"]["selection"] == env.payload["selection"]
    configs = {
        r[3]["json"]["node"]: r[3]["json"]
        for r in env.requests
        if r[2] == "/virtual-storage/distributed-config"
    }
    assert set(configs) == {"node1", "node2", "node3"}
    assert configs["node3"]["token"] == "token-1"
    assert configs["node3"]["agent"] == env.payload["members"][0]["address"]
    history = env.client.get("/agent/v1/virtual-storage/manager-jobs").json()
    assert history[0]["id"] == job["id"]
    assert [c[:3] for c in env.calls] == [
        ["linstor", "node", "create"],
        ["linstor", "storage-pool", "create"],
    ]


def test_agent_rf_uses_owner_catalog(owner_agent):
    env = owner_agent
    catalog = {"replicas": 2, "nodes": {"node3": {"selection": env.payload["selection"]}}}
    (env.root / "scaleout.json").write_text(json.dumps(catalog))
    response = env.client.put(
        "/agent/v1/virtual-storage/manager-replication",
        json={"replicas": 3, "members": env.payload["members"]},
    )
    assert response.status_code == 202, response.text
    job = wait_done(StorageJobs(env.root / "manager-jobs"))
    assert job["state"] == "done" and job["result"] == {"replicas": 3}
    assert env.closed.wait(3)
    catalog["replicas"] = 3
    assert json.loads((env.root / "scaleout.json").read_text()) == catalog
    assert env.calls == []


@pytest.mark.parametrize("operation", ["add-node", "replication"])
def test_agent_endpoints_require_auth_and_compute_role(owner_agent, operation):
    env = owner_agent
    method = "POST" if operation == "add-node" else "PUT"
    path = "/agent/v1/virtual-storage/manager-" + operation
    assert (
        env.client.request(
            method, path, json=env.payload, headers={"X-Ibhics-Token": "wrong"}
        ).status_code
        == 401
    )
    witness = TestClient(
        create_agent_app("arbiter", NodeRole.WITNESS, "secret"),
        headers={"X-Ibhics-Token": "secret"},
    )
    assert witness.request(method, path, json=env.payload).status_code == 404
    assert not env.clients and not env.calls


@pytest.mark.parametrize("failure", ["missing", "not-owner", "checkbox", "dirty", "job", "lock"])
def test_agent_rejection_and_job_failure_close_clients(owner_agent, empty, monkeypatch, failure):
    env = owner_agent
    if failure == "missing":
        # Use a separate runtime without a creation marker; keep all fixture files intact.
        env.client = TestClient(
            create_agent_app(
                "node1",
                NodeRole.COMPUTE,
                "secret",
                FakeDriver(),
                storage_root=env.root / "absent" / "virtual-storage",
            ),
            headers={"X-Ibhics-Token": "secret"},
        )
    elif failure == "not-owner":
        monkeypatch.setattr(StorageController, "status", lambda _: {"controller_node": "node2"})
    elif failure == "checkbox":
        env.payload["confirm_wipe"] = False
    elif failure == "dirty":
        _, current = empty
        current["disks"][0]["contents"] = "xfs"
        env.payload["wipe_confirm_text"] = "wrong"
    elif failure == "job":
        monkeypatch.setattr(
            StorageController,
            "_linstor_list",
            staticmethod(lambda _: (_ for _ in ()).throw(ValueError("mock failure"))),
        )
    elif failure == "lock":
        import fcntl

        (env.root / "manager-jobs").mkdir()
        lock = (env.root / "manager-jobs/run.lock").open("a")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        response = env.client.post("/agent/v1/virtual-storage/manager-add-node", json=env.payload)
    finally:
        if failure == "lock":
            lock.close()
    if failure in {"dirty", "job"}:
        assert response.status_code == 202, response.text
        job = wait_done(StorageJobs(env.root / "manager-jobs"))
        assert job["state"] == "failed", job
        assert ("exact node name" if failure == "dirty" else "mock failure") in job["error"]
    else:
        assert response.status_code == 422, response.text
    if failure != "missing":
        assert env.closed.wait(3)
    assert not env.calls
