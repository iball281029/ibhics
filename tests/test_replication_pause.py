"""Offline cancellation boundaries and phase relay contracts."""

import threading
import xml.etree.ElementTree as ET

import pytest

from ibhics.importer import Source
from ibhics.replication.control import CleanupFailed, SyncStopped
from ibhics.replication.runtime import ClusterRuntime
from ibhics.replication.vsphere import VSphereCBT
from tests.test_replication import Provider, create, env, store  # noqa: F401, F811
from tests.test_replication_cbt import SOURCE, provider


def test_pause_before_begin_still_ends(tmp_path):
    source = Provider(b"aaaa")
    source.begin = lambda: pytest.fail("begin must not run")
    replica = store(tmp_path)
    with pytest.raises(SyncStopped):
        replica.sync(source, check_stop=lambda: (_ for _ in ()).throw(SyncStopped()))
    assert source.ended and not replica.current()


def test_pause_before_first_seed_read(tmp_path):
    source = Provider(b"aaaa")
    source.seed_by_reading = True
    replica = store(tmp_path)

    def progress(done, total):
        if total:
            raise SyncStopped

    with pytest.raises(SyncStopped):
        replica.sync(source, progress)
    assert source.ended and source.reads == [] and not replica.current()


def test_pause_after_snapshot_removes_owned_snapshot(tmp_path):
    current, commands, api = provider()
    replica = store(tmp_path)

    def stop():
        if commands.snapshot:
            raise SyncStopped

    with pytest.raises(SyncStopped):
        replica.sync(current, check_stop=stop)
    assert commands.snapshot is None and api.closed and not replica.current()


def test_pause_during_enable_poll_is_not_fallback(tmp_path, monkeypatch):
    current, commands, api = provider()
    client = VSphereCBT(SOURCE, http=object())
    pending = [False]
    calls = []

    def prop(kind, ref, path):
        calls.append(path)
        if kind == "Task":
            pending[0] = True
            return ET.fromstring("<val>running</val>")
        return ET.fromstring(f"<val>{'true' if 'Supported' in path else 'false'}</val>")

    client.property = prop
    client.call = lambda *a: ET.fromstring("<result><returnval>task-1</returnval></result>")
    api.enable = client.enable
    api.connect = lambda source: setattr(client, "check_stop", current.check_stop)
    monkeypatch.setattr("ibhics.replication.vsphere.time.sleep", lambda seconds: None)

    def stop():
        if pending[0]:
            raise SyncStopped

    replica = store(tmp_path)
    with pytest.raises(SyncStopped):
        replica.sync(current, check_stop=stop)
    assert "info.state" in calls and current.fallback_reason is None
    assert commands.snapshot is None and api.closed and not replica.current()


@pytest.mark.parametrize("cow", [False, True])
def test_pause_before_query_page_two_preserves_manifest(tmp_path, cow):
    replica = store(tmp_path)
    if cow:
        from ibhics.replication.cow import CowReplicaStore

        replica = CowReplicaStore(replica.root, replica.disk_roots, replica.chunk)
    initial, _, _ = provider()
    initial.read = lambda disk, offset, length: b"a" * length
    before = replica.sync(initial)
    current, commands, api = provider()
    client = VSphereCBT(SOURCE, http=object())
    pages = []

    def query(*args):
        pages.append(1)
        return ET.fromstring(
            "<result><returnval><startOffset>0</startOffset><length>4</length></returnval></result>"
        )

    client.call = query
    api.changed = client.changed

    def stop():
        if pages:
            raise SyncStopped

    boundary_checks = []

    def page_stop():
        if pages:
            boundary_checks.append(1)
            if len(boundary_checks) == 2:  # next loop, before issuing page two
                raise SyncStopped

    client.check_stop = page_stop
    with pytest.raises(SyncStopped):
        replica.sync(current, check_stop=stop)
    assert pages == [1] and commands.snapshot is None and api.closed
    assert replica.current() == before


def test_cleanup_failure_overrides_pause_and_job_fails(env):  # noqa: F811
    client, manager, runtime, _ = env
    job_id = create(client)["id"]
    before = runtime.store(None).current()

    def sync(job, source, vm, progress):
        def stop(done, total):
            raise SyncStopped

        return runtime.store(job).sync(Provider(b"aaaa", fail_end=True), stop)

    runtime.sync = sync
    job = manager.sync(job_id)
    assert job.state == "failed" and "cleanup failed" in job.error
    assert runtime.store(job).current() == before


@pytest.mark.parametrize("old_agent", [False, True])
def test_phase_relay_and_old_agent(old_agent):
    ready, finish = threading.Event(), threading.Event()
    runtime = object.__new__(ClusterRuntime)
    phases = []

    def call(member, action, job, **kwargs):
        if action == "sync":
            ready.set()
            assert finish.wait(5)
            return {"bytes_transferred": 0}
        assert ready.wait(5)
        return {
            "done": 0,
            "total": 0,
            **(
                {}
                if old_agent
                else {
                    "phase": "changes",
                    "phase_started": "2026-12-06T00:00:00+00:00",
                    "phase_durations": {"prepare": 12},
                }
            ),
        }

    runtime._call = call
    try:
        runtime._remote_sync(
            None,
            None,
            Source("source", "vmware"),
            lambda *args: finish.set(),
            every=0.001,
            phase=lambda *args: phases.append(args),
        )
    finally:
        finish.set()
    assert phases == (
        []
        if old_agent
        else [
            (
                "changes",
                "2026-12-06T00:00:00+00:00",
                {"prepare": 12},
            )
        ]
    )


def test_remote_cleanup_error_overrides_pause():
    finish = threading.Event()
    runtime = object.__new__(ClusterRuntime)

    def call(member, action, job, **kwargs):
        if action == "sync":
            assert finish.wait(5)
            raise CleanupFailed
        if action == "stop":
            finish.set()
        return {}

    runtime._call = call

    def stop(*args):
        raise SyncStopped

    with pytest.raises(CleanupFailed):
        runtime._remote_sync(None, None, Source("source", "vmware"), stop, every=0.001)


def test_zero_change_phase_completes_and_logs(tmp_path, caplog):
    replica = store(tmp_path)
    replica.sync(Provider(b"aaaa"))
    phases = []
    with caplog.at_level("INFO"):
        result = replica.sync(Provider(b"aaaa"), phase=lambda *args: phases.append(args))
    assert result["changed_bytes"] == 0
    assert [p[0] for p in phases] == ["prepare", "changes", "copy", "cleanup", None]
    assert set(phases[-1][2]) == {"prepare", "changes", "copy", "cleanup"}
    assert "Replication phase copy took" in caplog.text


def test_manager_saves_latest_phase_times_and_logs(env, caplog):  # noqa: F811
    client, manager, runtime, _ = env
    job_id = create(client)["id"]
    original = runtime.sync

    def sync(job, source, vm, progress):
        progress.phase("prepare", "2026-12-06T00:00:00+00:00", {})
        result = original(job, source, vm, progress)
        progress.phase(None, None, {"prepare": 12, "snapshot": 4, "changes": 3, "copy": 40})
        return result

    runtime.sync = sync
    with caplog.at_level("INFO"):
        job = manager.sync(job_id)
    assert job.state == "idle" and job.phase is None and job.phase_started is None
    assert job.phase_durations == {"prepare": 12, "snapshot": 4, "changes": 3, "copy": 40}
    assert "phase prepare took 12.000s" in caplog.text
    assert "phase copy took 40.000s" in caplog.text
    assert '"copy": 40' in manager.state_path.read_text()


@pytest.mark.parametrize("stop_failed", [False, True])
def test_remote_stop_too_late_keeps_completed_point(stop_failed):
    """A node that finished its point before honouring Pause reports that point."""
    finish = threading.Event()
    runtime = object.__new__(ClusterRuntime)

    def call(member, action, job, **kwargs):
        if action == "sync":
            assert finish.wait(5)
            return {"generation": "committed"}
        if action == "stop":
            finish.set()
            if stop_failed:
                raise RuntimeError("request failed")
        return {}

    runtime._call = call

    def stop(*args):
        raise SyncStopped

    result = runtime._remote_sync(None, None, Source("source", "vmware"), stop, every=0.001)
    assert result["generation"] == "committed"


def test_remote_stop_confirmed_by_node_pauses():
    finish = threading.Event()
    runtime = object.__new__(ClusterRuntime)

    def call(member, action, job, **kwargs):
        if action == "sync":
            assert finish.wait(5)
            return {"stopped": True}
        if action == "stop":
            finish.set()
        return {}

    runtime._call = call

    def stop(*args):
        raise SyncStopped

    with pytest.raises(SyncStopped):
        runtime._remote_sync(None, None, Source("source", "vmware"), stop, every=0.001)
