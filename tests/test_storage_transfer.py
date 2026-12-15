"""Phase 3 failure boundaries; never opens libvirt, NFS, LINSTOR or DRBD."""

import copy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from xml.etree import ElementTree as ET

import pytest
from fastapi.testclient import TestClient

from ibhics.hypervisor import DiskSpec, InvalidState, VMSpec
from ibhics.hypervisor import libvirt_driver as lv
from ibhics.hypervisor import storage_transfer as st
from ibhics.hypervisor.distributed import disks_from_xml
from ibhics.hypervisor.domain_xml import META_NS, build_domain_xml
from ibhics.hypervisor.fake import FakeDriver
from ibhics.manager import create_app
from ibhics.manager.cluster_storage import disk_identity

UUID = "6ff802d5-6639-48bd-8f59-ddfe1da260d4"
CLUSTER = "1b3a67a4-6670-43ea-9292-e88f2f8cffdd"


class Domain:
    def __init__(self, xml, active):
        self.config = ET.fromstring(xml)
        self.live = copy.deepcopy(self.config)
        self.active = active
        self.jobs = {}
        self.copies = []
        self.aborts = []
        self.snapshots = 0
        self.fail = None
        self.ambiguous_pivot = False

    def XMLDesc(self, flags):
        return ET.tostring(
            self.config if flags == 2 or not self.active else self.live, encoding="unicode"
        )

    def isActive(self):
        return self.active

    def snapshotNum(self, flags):
        return self.snapshots

    def hasManagedSaveImage(self, flags):
        return False

    def jobInfo(self):
        return [0]

    def blockJobInfo(self, dev, flags):
        return {"cur": 100, "end": 100} if dev in self.jobs else {}

    def blockCopy(self, dev, xml, params, flags):
        target = ET.fromstring(xml)
        self.copies.append((dev, target, flags))
        self.jobs[dev] = target
        if self.fail:
            self.fail(dev, target)

    def blockJobAbort(self, dev, flags):
        self.aborts.append((dev, flags))
        if flags == 2:
            entry = next(
                d
                for d in self.live.findall("devices/disk[@device='disk']")
                if d.find("target").get("dev") == dev
            )
            target = self.jobs[dev]
            entry.set("type", target.get("type"))
            entry.remove(entry.find("source"))
            entry.append(copy.deepcopy(target.find("source")))
            entry.find("driver").set("type", target.find("driver").get("type"))
        self.jobs.pop(dev, None)
        if flags == 2 and self.ambiguous_pivot:
            self.ambiguous_pivot = False
            raise RuntimeError("pivot acknowledgement lost")

    def setMetadata(self, kind, xml, prefix, uri, flags):
        element = ET.fromstring(xml)
        assert kind == 2 and prefix == "ibhics" and uri == META_NS and flags == 1
        assert "xmlns" not in xml
        for node in element.iter():
            assert "{" not in node.tag and ":" not in node.tag
            assert all("{" not in key and ":" not in key for key in node.attrib)
            node.tag = f"{{{uri}}}{node.tag}"
        meta = self.live.find("metadata")
        meta.remove(meta.find(f"{{{META_NS}}}vm"))
        meta.append(element)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(
        lv,
        "libvirt",
        SimpleNamespace(
            libvirtError=RuntimeError,
            VIR_DOMAIN_XML_INACTIVE=2,
            VIR_DOMAIN_BLOCK_COPY_REUSE_EXT=1,
            VIR_DOMAIN_BLOCK_COPY_TRANSIENT_JOB=4,
            VIR_DOMAIN_BLOCK_JOB_ABORT_PIVOT=2,
            VIR_DOMAIN_METADATA_ELEMENT=2,
            VIR_DOMAIN_AFFECT_LIVE=1,
            VIR_DOMAIN_JOB_NONE=0,
        ),
    )
    monkeypatch.setattr(st, "LEGACY", tmp_path)
    monkeypatch.setattr(st.time, "sleep", lambda t: None)
    paths = [tmp_path / "vm-disk0.qcow2", tmp_path / "vm-disk1.raw"]
    for path in paths:
        path.write_bytes(b"original NFS content")
    spec = VMSpec(name="vm", disks=[DiskSpec(2, pool="virtualstorage") for _ in paths])
    dom = Domain(build_domain_xml(spec, UUID), active=True)
    entries = dom.config.findall("devices/disk[@device='disk']")
    entries[1].find("driver").set("type", "raw")
    dom.live = copy.deepcopy(dom.config)
    driver = object.__new__(lv.LibvirtDriver)
    driver._lookup = lambda uuid: dom
    driver._moves = {}
    driver.linked_clones = lambda uuid: []
    driver._pool = lambda pool: SimpleNamespace(
        XMLDesc=lambda f: "<pool type='netfs'><source><format type='nfs'/></source></pool>"
    )
    driver._volume = lambda entry: SimpleNamespace(
        path=lambda: str(paths[0 if entry.find("target").get("dev") == "vda" else 1])
    )

    def define(xml):
        dom.config = ET.fromstring(xml)
        if not dom.active:
            dom.live = copy.deepcopy(dom.config)
        return dom

    driver._conn = SimpleNamespace(defineXML=Mock(side_effect=define))
    driver._offline_copy = Mock(side_effect=lambda s, f, d, b, p: p(50))
    provider = Mock(cluster_id=CLUSTER)
    resources = set()
    created = []

    def create(size, rf, *, resource):
        resources.add(resource)
        created.append((size, rf, resource))

    provider.create.side_effect = create
    provider.delete.side_effect = resources.remove
    provider.capacity.return_value = {"available_gib": 100}

    def command(*args, **kw):
        if args[:2] == ("storage-pool", "list"):
            return [
                dict(
                    node_name=n,
                    storage_pool_name="ibhv-virtualstorage",
                    free_capacity=100 * 1024**2,
                )
                for n in ["a", "b", "c"]
            ]
        return [dict(name=r) for r in resources]

    provider.command.side_effect = command
    info = dict(**{"virtual-size": 2 * 1024**3 + 1})
    run = Mock(return_value=SimpleNamespace(stdout=json.dumps(info)))
    monkeypatch.setattr(st.subprocess, "run", run)
    transfer = st.Transfer(driver, UUID, provider=provider, root=tmp_path / "journals")
    return SimpleNamespace(
        t=transfer,
        driver=driver,
        dom=dom,
        p=provider,
        paths=paths,
        created=created,
        resources=resources,
        info=info,
        run=run,
    )


@pytest.mark.parametrize("active", [True, False])
def test_move_and_rollback_keep_latest_data_and_identity(env, active):
    e = env
    e.dom.active = active
    journal = e.t.run("move", 3)
    assert journal["state"] == "done"
    assert [(s, rf) for s, rf, _ in e.created] == [(3, 3), (3, 3)]
    assert all(not p.exists() for p in e.paths)
    assert all(
        Path(d["retained"]).read_bytes() == b"original NFS content" for d in journal["disks"]
    )
    for xml in (e.dom.XMLDesc(0), e.dom.XMLDesc(2)):
        assert len(disks_from_xml(xml)) == 2
        spec = lv._spec_from_xml(xml)
        assert all(disk_identity(d)[1] == "shared" for d in spec.disks)
    if active:
        assert [c[2] for c in e.dom.copies] == [5, 5]  # no SHALLOW
        assert all(c[1].find("driver").get("type") == "raw" for c in e.dom.copies)
    else:
        assert e.driver._offline_copy.call_count == 2
        assert e.driver._offline_copy.call_args_list[1].args[1] == "raw"
    assert e.t.run("move", 3)["state"] == "done"
    assert len(e.created) == 2
    assert e.t.run("rollback")["state"] == "rolled-back"
    assert not e.resources
    assert all(p.exists() for p in e.paths)
    assert not disks_from_xml(e.dom.XMLDesc(2))
    if active:
        assert [c[1].find("driver").get("type") for c in e.dom.copies[2:]] == ["raw", "qcow2"]
    else:
        assert any(c.args[0][:2] == ["qemu-img", "convert"] for c in e.run.call_args_list)
    assert e.t.run("rollback")["state"] == "rolled-back"


@pytest.mark.parametrize("reason", ["capacity", "physical", "snapshot", "backing", "job"])
def test_preflight_rejects_without_allocating(env, reason):
    e = env
    if reason == "capacity":
        e.p.capacity.return_value = {"available_gib": 5}
    elif reason == "physical":
        e.p.command.side_effect = lambda *a, **k: []
    elif reason == "snapshot":
        e.dom.snapshots = 1
    elif reason == "backing":
        e.run.return_value.stdout = json.dumps({**e.info, "backing-filename": "parent.qcow2"})
    else:
        e.dom.jobInfo = lambda: [1]
    with pytest.raises(InvalidState):
        e.t.run("move")
    e.p.create.assert_not_called()
    assert all(p.exists() for p in e.paths)


@pytest.mark.parametrize("active", [True, False])
def test_second_disk_failure_rolls_back_prior_pivot(env, active):
    e = env
    e.dom.active = active
    if active:

        def fail(dev, target):
            if dev == "vdb" and target.get("type") == "block":
                raise RuntimeError("copy failed")

        e.dom.fail = fail
    else:
        e.driver._offline_copy.side_effect = [None, RuntimeError("copy failed")]
    with pytest.raises(RuntimeError, match="copy failed"):
        e.t.run("move")
    assert not e.resources
    assert not disks_from_xml(e.dom.XMLDesc(2))
    assert all(p.exists() for p in e.paths)
    assert e.t.status()["state"] == "rolled-back"
    if active:
        assert ("vdb", 0) in e.dom.aborts


def test_ambiguous_pivot_never_deletes_live_resource(env):
    e = env
    e.dom.ambiguous_pivot = True
    with pytest.raises(RuntimeError, match="acknowledgement"):
        e.t.run("move")
    assert not e.resources
    assert not disks_from_xml(e.dom.XMLDesc(0))
    assert e.t.status()["state"] == "rolled-back"


def test_replica_or_quorum_failure_aborts_before_pivot(env):
    e = env
    e.p.ready.side_effect = InvalidState("RF copies not UpToDate")
    with pytest.raises(InvalidState, match="UpToDate"):
        e.t.run("move")
    assert e.dom.aborts == [("vda", 0)]
    assert not e.resources
    assert all(p.exists() for p in e.paths)


def test_failed_abort_retains_allocations_for_recovery(env):
    e = env
    e.dom.fail = lambda *a: (_ for _ in ()).throw(RuntimeError("copy failed"))
    abort = e.dom.blockJobAbort
    e.dom.blockJobAbort = Mock(side_effect=RuntimeError("abort failed"))
    with pytest.raises(InvalidState, match="recovery pending"):
        e.t.run("move")
    assert e.resources and e.t.status()["state"] == "recovering"
    e.dom.blockJobAbort = abort
    e.dom.fail = None
    # Simulate libvirt dropping transient block jobs on restart; journal remains.
    e.dom.jobs.clear()
    assert e.t.run("move")["state"] == "done"
    assert len(e.resources) == 2


def test_restart_between_pivot_and_definition_resumes_without_stale_copy(env):
    e = env
    e.t.root.mkdir()
    journal = e.t.plan(2)
    e.t.save(journal)
    disk = journal["disks"][0]
    e.p.create(disk["size_gib"], 2, resource=disk["resource"])
    disk["phase"] = "copying"
    e.t.live_copy(disk, e.t.device(disk), "raw", lambda p: None, journal, forward=True)
    # config is still NFS; live is DRBD. Resume must copy current DRBD back first.
    assert e.t.run("move")["state"] == "done"
    assert e.dom.copies[1][1].get("type") == "file"
    assert len(e.resources) == 2


def test_metadata_failure_recovery_pending_retries_and_cleans_up(env):
    e = env
    original = e.dom.setMetadata
    e.dom.setMetadata = Mock(side_effect=RuntimeError("failed to create a new XML namespace"))
    with pytest.raises(InvalidState, match="recovery pending"):
        e.t.run("move")
    assert e.t.status()["state"] == "recovering"
    retained_resources = set(e.resources)
    assert retained_resources and not e.dom.jobs
    assert not disks_from_xml(e.dom.XMLDesc(0))
    assert not disks_from_xml(e.dom.XMLDesc(2))
    assert all(path.exists() for path in e.paths)
    e.dom.setMetadata = original
    restarted = st.Transfer(e.driver, UUID, provider=e.p, root=e.t.root)
    assert restarted.run("move")["state"] == "done"
    assert retained_resources.isdisjoint(e.resources)
    assert restarted.run("cleanup")["cleanup_complete"]


def test_no_metadata_or_definition_before_block_copy(env):
    e = env
    e.dom.setMetadata = Mock(side_effect=AssertionError("metadata before blockCopy"))

    def fail_before_job(*args):
        e.dom.setMetadata.assert_not_called()
        e.driver._conn.defineXML.assert_not_called()
        raise RuntimeError("blockCopy failed before pivot")

    e.dom.blockCopy = fail_before_job
    with pytest.raises(RuntimeError, match="blockCopy failed before pivot"):
        e.t.run("move")
    assert e.t.status()["state"] == "rolled-back"
    assert not e.resources and not e.dom.jobs


def test_cleanup_disables_rollback_and_is_idempotent(env):
    e = env
    journal = e.t.run("move")
    assert e.t.run("cleanup")["state"] == "cleaned"
    assert all(not Path(d["retained"]).exists() for d in journal["disks"])
    assert len(e.resources) == 2
    assert e.t.run("cleanup")["state"] == "cleaned"
    with pytest.raises(InvalidState, match="No retained"):
        e.t.run("rollback")


def test_cleanup_resumes_after_unlink_failure(env, monkeypatch):
    e = env
    journal = e.t.run("move")
    unlink = Path.unlink
    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", Mock(side_effect=OSError("NFS unavailable")))
        with pytest.raises(OSError):
            e.t.run("cleanup")
    assert e.t.status()["state"] == "cleaned"
    e.t.run("cleanup")
    assert all(not Path(d["retained"]).exists() for d in journal["disks"])
    assert Path.unlink is unlink


def test_manager_bulk_creates_durable_task_and_uses_catalog_rf(tmp_path, monkeypatch):
    from ibhics.storage_cluster import StorageController

    monkeypatch.setattr(StorageController, "status", lambda s: {"scaleout": {"replicas": 3}})
    drv = FakeDriver()
    ids = [drv.create_vm(VMSpec(name=n)).uuid for n in ["one", "two"]]
    drv.distributed_transfer = Mock(return_value={"state": "done"})
    drv.distributed_transfer_status = Mock(return_value={})
    app = create_app(drv, virtual_storage_path=tmp_path / "storage.json")
    client = TestClient(app)
    response = client.post("/api/v1/virtual-storage/move-to-distributed", json=ids)
    assert response.status_code == 202, response.text
    # Join only local test worker by waiting on its durable job state.
    import time

    for _ in range(200):
        path = tmp_path / "disk-transfer-jobs/current.json"
        state = json.loads(path.read_text())
        if state["state"] in ("done", "failed"):
            break
        time.sleep(0.005)
    assert state["state"] == "done", state
    assert state["percent"] == 100
    assert [c.args for c in drv.distributed_transfer.call_args_list] == [
        (uuid, "move", 3) for uuid in ids
    ]


def test_ready_requires_distinct_uptodate_peers_and_quorum():
    from test_distributed_disks import CONFIG, RESOURCE, Linstor

    from ibhics.hypervisor import distributed as dd

    cli = Linstor()
    cli.definitions = [dict(name=RESOURCE, props={dd.OWNER: CLUSTER, **dd.POLICY})]
    p = dd.Provider(CONFIG, run=cli)
    peer = cli.status["connections"][0]
    peer["peer-node-id"] = 1
    with pytest.raises(InvalidState, match="2 UpToDate"):
        p.ready(RESOURCE, 2)
    cli.status["connections"].append({**copy.deepcopy(peer), "peer-node-id": 2})
    p.ready(RESOURCE, 2)
    cli.status["connections"][1]["peer-node-id"] = 1
    with pytest.raises(InvalidState, match="2 UpToDate"):
        p.ready(RESOURCE, 2)
    cli.status["devices"][0]["quorum"] = False
    with pytest.raises(InvalidState, match="quorum"):
        p.ready(RESOURCE, 2)


def test_ha_retains_transfer_barrier_across_manager_restart(tmp_path):
    from test_migration import Env

    from ibhics.manager.ha import HighAvailability

    e = Env(tmp_path)
    e.add_shared_pool()
    path = tmp_path / "ha.json"
    ha = HighAvailability(e.cluster, state_path=path, grace_s=90)
    uuid = e.create_vm("protected", pool="shared", node="node2")
    ha.set_enabled(uuid, True)
    ha.tick()
    assert ha.records[uuid]["definition"]
    ha.storage_transfer(uuid, True)
    assert "definition" not in ha.records[uuid]
    ha.tick()
    assert "definition" not in ha.records[uuid]
    restarted = HighAvailability(e.cluster, state_path=path, grace_s=90)
    assert restarted.records[uuid]["storage_transfer"]
    restarted.storage_transfer(uuid, False)
    assert restarted.records[uuid]["definition"]
    assert not restarted.records[uuid]["storage_transfer"]


def test_offline_conversion_reads_stderr_and_preserves_process_errors(monkeypatch):
    import subprocess
    import sys

    popen = subprocess.Popen

    def start(args, **kwargs):
        assert args[:3] == ["qemu-img", "convert", "-p"]
        return popen(
            [
                sys.executable,
                "-u",
                "-c",
                "import sys; print('(42.5/100%)', file=sys.stderr); sys.exit(0)",
            ],
            **kwargs,
        )

    monkeypatch.setattr(lv.subprocess, "Popen", start)
    progress = []
    lv.LibvirtDriver._offline_copy("/source", "qcow2", "/destination", "block", progress.append)
    assert 42.5 in progress


def test_cleanup_rejects_pending_persistent_source_change(env):
    e = env
    journal = e.t.run("move")
    source = e.dom.config.find("devices/disk[@device='disk']/source")
    source.attrib.clear()
    source.set("file", str(e.paths[0]))
    with pytest.raises(InvalidState, match="identity changed"):
        e.t.run("cleanup")
    assert all(Path(d["retained"]).exists() for d in journal["disks"])


def test_resize_rollback_target_to_original_virtual_size(env):
    e = env
    e.t.run("move")
    e.t.run("rollback")
    resizes = [c.args[0] for c in e.run.call_args_list if c.args[0][:2] == ["qemu-img", "resize"]]
    assert len(resizes) == 2
    assert all(c[-1] == str(e.info["virtual-size"]) for c in resizes)


def test_failure_after_live_rollback_pivot_does_not_resize_active_file(env):
    e = env
    e.t.run("move")
    original = e.t.definition
    failed = False

    def definition(disk, *, forward):
        nonlocal failed
        if not forward and not failed:
            failed = True
            raise RuntimeError("definition write failed")
        original(disk, forward=forward)

    e.t.definition = definition
    with pytest.raises(RuntimeError, match="definition write failed"):
        e.t.run("rollback")
    e.run.reset_mock()
    e.t.run("rollback")
    # vdb already pivoted to a file before interruption; only vda needs resizing/copy.
    resizes = [c.args[0] for c in e.run.call_args_list if c.args[0][:2] == ["qemu-img", "resize"]]
    assert len(resizes) == 1
    assert resizes[0][-2] == str(e.paths[0])
    assert not e.resources


def test_persistent_definition_failure_compensates_live_pivot(env):
    e = env
    original = e.driver._conn.defineXML.side_effect
    attempts = 0

    def define(xml):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("cannot save XML")
        return original(xml)

    e.driver._conn.defineXML.side_effect = define
    with pytest.raises(RuntimeError, match="cannot save XML"):
        e.t.run("move")
    assert all(p.exists() for p in e.paths)
    assert not e.resources
    assert not disks_from_xml(e.dom.XMLDesc(0))
    assert e.t.status()["state"] == "rolled-back"


def test_bulk_transfer_uses_vm_management_permission():
    from ibhics.manager.permissions import category

    assert category("/api/v1/virtual-storage/move-to-distributed") == "vms"
    assert category("/api/v1/vms/example/distributed-storage/move") == "vms"


def test_authenticated_remote_compute_receives_action_rf_and_status(tmp_path):
    from test_migration import Env

    e = Env(tmp_path)
    uuid = e.create_vm("remote-vm", node="node2")
    e.node2.distributed_transfer = Mock(return_value={"state": "done"})
    e.node2.distributed_transfer_status = Mock(return_value={"state": "done", "disks": []})
    remote = e.cluster.member("node2").driver
    assert remote.distributed_transfer(uuid, "move", 3) == {"state": "done"}
    e.node2.distributed_transfer.assert_called_once_with(uuid, "move", 3)
    assert remote.distributed_transfer_status(uuid)["state"] == "done"


@pytest.mark.parametrize("phase", ["pivoting", "rolling-back"])
def test_stopped_during_ambiguous_live_pivot_retains_both_copies(env, phase):
    e = env
    e.t.root.mkdir()
    journal = e.t.plan(2)
    disk = journal["disks"][0]
    e.p.create(disk["size_gib"], 2, resource=disk["resource"])
    disk.update(phase=phase, copy_live=True)
    e.t.save(journal)
    e.dom.active = False
    with pytest.raises(InvalidState, match="ambiguous live pivot"):
        e.t.run("rollback")
    assert disk["resource"] in e.resources
    assert e.paths[0].read_bytes() == b"original NFS content"
    assert not any(c.args[0][:2] == ["qemu-img", "convert"] for c in e.run.call_args_list)


@pytest.mark.parametrize("active", [True, False])
def test_move_preserves_exact_capacity_in_xml_and_metadata(env, active):
    e = env
    e.dom.active = active
    journal = e.t.run("move")
    size = e.info["virtual-size"]
    for flags in (0, 2):
        root = ET.fromstring(e.dom.XMLDesc(flags))
        for disk in journal["disks"]:
            assert disk["virtual_size"] == size
            entry = root.find(f"devices/disk/target[@dev='{disk['dev']}']/..")
            assert entry.find("source/slices/slice").attrib == {
                "type": "storage",
                "offset": "0",
                "size": str(size),
            }
            assert e.t.committed(disk)
        spec = lv._spec_from_xml(e.dom.XMLDesc(flags))
        assert all(d.virtual_size == size for d in spec.disks)
        for disk in spec.disks:
            disk.size_gb = -(-size // 1024**3)
        rebuilt = ET.fromstring(build_domain_xml(spec))
        assert all(
            s.get("size") == str(size) for s in rebuilt.findall("devices/disk/source/slices/slice")
        )
        assert len(disks_from_xml(rebuilt)) == 2
    for _, xml, _ in e.dom.copies:
        assert xml.find("source/slices/slice").get("size") == str(size)


@pytest.mark.parametrize("flags", [0, 2])
@pytest.mark.parametrize("change", ["missing", "size", "offset", "driver", "device"])
def test_pivot_verification_rejects_changed_slice(env, flags, change):
    e = env
    journal = e.t.run("move")
    root = e.dom.live if flags == 0 else e.dom.config
    disk = root.find("devices/disk[@device='disk']")
    source = disk.find("source")
    if change == "missing":
        source.remove(source.find("slices"))
    elif change in ("size", "offset"):
        source.find("slices/slice").set(change, "1")
    elif change == "driver":
        disk.find("driver").set("type", "qcow2")
    else:
        source.set("dev", "/dev/drbd999")
    assert not e.t.committed(journal["disks"][0])
    with pytest.raises(InvalidState, match="identity mismatch"):
        disks_from_xml(root)
    with pytest.raises(InvalidState, match="identity changed"):
        e.t.run("cleanup")
    assert len(e.resources) == 2


@pytest.mark.parametrize("details", ["stats", "last-error", "unavailable"])
def test_failed_async_copy_reports_libvirt_reason_and_cleans_journal_resources(env, details):
    e = env
    reason = "Source and target image have different sizes"
    if details == "stats":
        e.dom.jobStats = Mock(return_value=(5, {"error-message": reason}))
    elif details == "last-error":
        e.t.lv.getLastError = Mock(return_value=(1, 2, reason))
    else:
        e.dom.jobStats = Mock(side_effect=RuntimeError("unsupported"))
        reason = "libvirt supplied no failure details"
    e.dom.fail = lambda dev, target: e.dom.jobs.pop(dev)
    with pytest.raises(InvalidState, match=f"Disk copy failed for vda before pivot: {reason}"):
        e.t.run("move")
    assert not e.resources
    assert len(e.created) == 1
    assert e.t.status()["state"] == "rolled-back"
    assert reason in e.t.status()["error"]
    assert all(p.exists() for p in e.paths)


def test_offline_rollback_reads_only_original_virtual_size(env):
    e = env
    e.dom.active = False
    e.t.run("move")
    e.t.run("rollback")
    converts = [c.args[0] for c in e.run.call_args_list if c.args[0][:2] == ["qemu-img", "convert"]]
    assert len(converts) == 2
    for cmd in converts:
        source = json.loads(cmd[-2].removeprefix("json:"))
        assert source["driver"] == "raw"
        assert source["size"] == e.info["virtual-size"]
        assert source["offset"] == 0
        assert source["file"]["driver"] == "host_device"


def test_one_gib_source_can_mirror_into_rounded_drbd_device(env):
    e = env
    source_size, drbd_size = 1073741824, 2149605376
    e.run.return_value.stdout = json.dumps({"virtual-size": source_size})

    def qemu_mirror(dev, xml):
        source = xml.find("source")
        if source.get("dev"):
            slice_xml = source.find("slices/slice")
            visible_size = int(slice_xml.get("size")) if slice_xml is not None else drbd_size
            if visible_size != source_size:
                e.dom.jobs.pop(dev)

    e.dom.fail = qemu_mirror
    journal = e.t.run("move")
    assert journal["state"] == "done"
    assert all(d["virtual_size"] == source_size for d in journal["disks"])
    assert all(e.t.committed(d) for d in journal["disks"])
