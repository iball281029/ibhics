"""Cache guard safety boundaries, using only deterministic fake commands."""

import json
import subprocess

import pytest
from fastapi.testclient import TestClient

from ibhics.agent.app import create_agent_app
from ibhics.cluster.topology import NodeRole
from ibhics.hypervisor import cache_guard, hybrid
from ibhics.hypervisor.fake import FakeDriver
from ibhics.manager import create_app
from ibhics.storage_cache import CacheModeIn, set_cache_mode


def report(key, rows):
    return json.dumps({"report": [{key: rows}]})


class Machine:
    def __init__(self, kind="ibhc", mode="writethrough", health="ok", dirty=0):
        self.vg, self.mode, self.health, self.dirty = kind + "-test", mode, health, dirty
        self.calls, self.bypassed, self.uncache_fails = [], False, False
        self.missing, self.extra_lv, self.unknown_origin = None, False, False
        self.disk, self.peer, self.dm, self.media = "UpToDate", True, None, 0
        self.wear, self.smart_passed, self.mirror = 0, True, False
        self.verify_fail = False
        self.policy, self.stuck = "smq", False

    def lvs(self):
        lv = "data" if self.vg.startswith("ibhc") else "thin_tdata"
        row = {
            "lv_name": lv,
            "vg_name": self.vg,
            "segtype": "linear" if self.bypassed and not self.verify_fail else "cache",
            "cache_policy": self.policy,
            "cache_mode": self.mode,
            "cache_dirty_blocks": str(self.dirty),
            "devices": "/dev/hdd(0)" if self.bypassed else f"{lv}_corig(0)",
            "lv_health_status": "",
            "lv_attr": "Cwi-a-C---",
        }
        cache = {
            **row,
            "lv_name": "[cache_cvol]",
            "segtype": "linear",
            "devices": "/dev/ssd(0)",
            "lv_health_status": "",
        }
        origin = {
            **row,
            "lv_name": f"[{lv}_corig]",
            "segtype": "linear",
            "devices": "[unknown](0)" if self.unknown_origin else "/dev/hdd(0)",
        }
        rows = [row] if self.bypassed else [row, cache, origin]
        if self.extra_lv:
            rows.append({**origin, "lv_name": "unrelated", "devices": "/dev/ssd(90)"})
        return rows

    def __call__(self, args):
        self.calls.append(args)
        if args[0] == "lvs":
            if "--reportformat" not in args:
                return f"{self.mode};100;50;{self.dirty};0;0;0;0;4096"
            return report("lv", self.lvs())
        if args[0] == "pvs":
            return report(
                "pv",
                [
                    {
                        "pv_name": p,
                        "vg_name": self.vg,
                        "pv_missing": "1" if self.missing == p else "0",
                    }
                    for p in ("/dev/ssd", "/dev/hdd")
                ],
            )
        if args[0] == "smartctl":
            return json.dumps(
                {
                    "smart_status": {"passed": self.smart_passed},
                    "nvme_smart_health_information_log": {
                        "percentage_used": 95 if self.health == "degraded" else self.wear,
                        "media_errors": self.media,
                    },
                }
            )
        if args[0] == "dmsetup":
            return self.dm or (
                "0 100 cache Fail" if self.health == "failed" else "0 100 cache 8 0 rw -"
            )
        if args[0] == "drbdadm":
            if args[1] == "sh-ll-dev":
                return f"/dev/{self.vg}/volume_00000"
            peer = "UpToDate" if self.peer else "Outdated"
            return (
                f"test role:Primary\n  disk:{self.disk}\n"
                f"  peer role:Secondary\n    peer-disk:{peer}\n"
            )
        if args[0] == "lvconvert":
            if "--uncache" in args and self.uncache_fails:
                raise RuntimeError("missing PV")
            self.bypassed = True
        elif args[0] == "lvchange":
            if "--cachepolicy" in args:
                self.policy = args[args.index("--cachepolicy") + 1]
                if self.policy == "cleaner" and not self.stuck:
                    self.dirty = 0
            else:
                assert self.dirty == 0
                self.mode = "writethrough"
        elif args[0] == "vgreduce":
            pass
        elif args[0] == "lsblk":
            return json.dumps(
                {"blockdevices": [{"name": "ssd", "type": "raid1" if self.mirror else "disk"}]}
            )
        elif args[0] == "mdadm":
            return (
                "Raid Level : raid1\nRaid Devices : 2\nActive Devices : 2\n"
                "Failed Devices : 0\nState : clean\n"
            )
        else:
            raise AssertionError(args)
        return ""

    @property
    def mutations(self):
        return [
            c
            for c in self.calls
            if c[0] in ("lvconvert", "lvchange", "vgreduce", "pvcreate", "vgextend")
        ]


@pytest.mark.parametrize("kind", ["ibhc", "ibhv"])
@pytest.mark.parametrize("mode", ["writethrough", "writeback"])
@pytest.mark.parametrize("health", ["ok", "degraded", "failed"])
@pytest.mark.parametrize("dirty", [0, 15])
def test_health_matrix(tmp_path, kind, mode, health, dirty):
    machine = Machine(kind, mode, health, dirty)
    resumed = []
    guard = cache_guard.CacheGuard(
        machine, tmp_path / "guard.json", recover=lambda: resumed.append(True)
    )
    snapshot = guard.run_once()
    assert snapshot["error"] is None
    row = snapshot["caches"][0]
    assert row["state"] == health
    bypass = kind == "ibhc" and health == "failed" and (mode == "writethrough" or dirty == 0)
    change = kind == "ibhc" and health == "degraded" and mode == "writeback"
    assert row["bypassed"] == bypass
    assert bool(resumed) == bypass
    assert bool(machine.mutations) == (bypass or change)
    if bypass:
        assert machine.mutations == [["lvconvert", "--uncache", "--force", "-y", "ibhc-test/data"]]
        assert guard.run_once()["caches"][0]["bypassed"]
        assert cache_guard.CacheGuard(machine, tmp_path / "guard.json").snapshot()["caches"][0][
            "bypassed"
        ]
    if mode == "writeback" and dirty and health == "failed" and kind == "ibhc":
        assert "Critical" in row["message"]
    if change:
        assert row["mode"] == "writethrough"
    assert json.loads((tmp_path / "guard.json").read_text())["caches"]


@pytest.mark.parametrize("missing", ["/dev/hdd", "/dev/ssd"])
@pytest.mark.parametrize("extra", [False, True])
def test_missing_pv_never_removes_data(tmp_path, missing, extra):
    machine = Machine(health="failed")
    machine.missing, machine.extra_lv, machine.uncache_fails = missing, extra, True
    row = cache_guard.CacheGuard(machine, None).run_once()["caches"][0]
    if missing == "/dev/ssd" and not extra:
        assert row["bypassed"]
        assert machine.mutations[-1] == [
            "vgreduce",
            "--removemissing",
            "--force",
            "-y",
            "ibhc-test",
        ]
    else:
        assert not machine.mutations
        assert not row["bypassed"]


def test_unknown_origin_and_dirty_count_block_forced_recovery():
    machine = Machine(health="failed")
    machine.missing, machine.unknown_origin = "/dev/ssd", True
    cache_guard.CacheGuard(machine, None).run_once()
    assert not machine.mutations
    machine = Machine(mode="writeback", health="failed", dirty="")
    row = cache_guard.CacheGuard(machine, None).run_once()["caches"][0]
    assert not machine.mutations and "unknown" in row["message"]


@pytest.mark.parametrize("disk", ["Diskless", "Failed"])
@pytest.mark.parametrize("peer", [True, False])
def test_drbd_local_failure_is_report_only(disk, peer):
    machine = Machine("ibhv")
    machine.disk, machine.peer = disk, peer
    row = cache_guard.CacheGuard(machine, None).run_once()["caches"][0]
    assert row["state"] == "failed" and not machine.mutations
    assert ("node นี้อ่านเขียนผ่าน node อีกตัวอยู่" in row["message"]) == peer


@pytest.mark.parametrize("flag", ["Fail", "ro", "needs_check"])
def test_dm_failure_flags(flag):
    machine = Machine()
    machine.dm = "0 100 cache " + flag
    assert cache_guard.CacheGuard(machine, None).run_once()["caches"][0]["bypassed"]


def test_smart_increase_and_overall_failed():
    machine = Machine()
    guard = cache_guard.CacheGuard(machine, None)
    assert guard.run_once()["caches"][0]["state"] == "ok"
    machine.media = 1
    assert guard.run_once()["caches"][0]["state"] == "degraded"
    assert guard.run_once()["caches"][0]["state"] == "degraded"
    machine = Machine()
    machine.smart_passed = False
    assert cache_guard.CacheGuard(machine, None).run_once()["caches"][0]["state"] == "degraded"


def test_disabled_has_no_commands_or_thread(monkeypatch):
    monkeypatch.setenv("IBHICS_CACHE_GUARD", "0")
    machine = Machine(health="failed")
    guard = cache_guard.CacheGuard(machine, None)
    assert guard.start() is None
    assert guard.run_once()["caches"] == []
    assert machine.calls == []


def test_all_real_commands_have_timeout_and_smart_exit_bits(monkeypatch):
    calls = []

    def run(args, **kwargs):
        calls.append(kwargs)
        return subprocess.CompletedProcess(args, 8 if args[0] == "smartctl" else 0, "{}", "")

    monkeypatch.setattr(subprocess, "run", run)
    for command in (
        "lvs",
        "pvs",
        "dmsetup",
        "smartctl",
        "drbdadm",
        "lvconvert",
        "lvchange",
        "vgreduce",
    ):
        cache_guard.command([command])
    assert all(0 < kw["timeout"] <= 120 for kw in calls)


def test_probe_failure_preserves_old_status_and_reports_error():
    machine = Machine()
    guard = cache_guard.CacheGuard(machine, None)
    guard.run_once()
    guard.run = lambda _: (_ for _ in ()).throw(RuntimeError("probe failed"))
    result = guard.run_once()
    assert result["error"] == "probe failed" and result["caches"]
    assert not machine.mutations


def test_bypass_requires_verification_and_recovery_error_is_separate():
    machine = Machine(health="failed")
    machine.verify_fail = True
    row = cache_guard.CacheGuard(machine, None).run_once()["caches"][0]
    assert not row["bypassed"] and row["last_action"]["action"] == "bypass_failed"
    machine = Machine(health="failed")
    guard = cache_guard.CacheGuard(
        machine, None, recover=lambda: (_ for _ in ()).throw(RuntimeError("libvirt"))
    )
    row = guard.run_once()["caches"][0]
    assert row["bypassed"] and row["last_action"]["action"] == "vm_recovery_failed"


def test_writeback_local_create_and_add_reject_before_mutation():
    for operation in (
        lambda m: hybrid.build(m, "test", ["/dev/hdd"], ["/dev/ssd"], "writeback", None),
        lambda m: hybrid.attach(m, "ibhc-test", ["/dev/ssd"], "writeback", None),
    ):
        machine = Machine()
        with pytest.raises(ValueError, match="Writeback with one SSD"):
            operation(machine)
        assert not machine.mutations
    machine = Machine()
    with pytest.raises(ValueError, match="Writeback with one SSD"):
        hybrid.set_mode(machine, machine.vg, "writeback")
    assert not machine.mutations


@pytest.mark.parametrize("peer", [True, False])
def test_virtual_writeback_peer_exception(tmp_path, peer):
    machine = Machine("ibhv")
    machine.peer = peer
    # Extend the guard fake with storage_cache's policy and chunk-size fields.
    original = machine.lvs
    machine.lvs = lambda: [{**r, "cache_policy": "smq", "chunk_size": "4096"} for r in original()]
    original_call = machine.__class__.__call__

    def run(args):
        if args[0] == "lvchange":
            machine.calls.append(args)
            machine.mode = args[args.index("--cachemode") + 1]
            return ""
        return original_call(machine, args)

    warnings = []
    if peer:
        assert (
            set_cache_mode(
                CacheModeIn(name="test", mode="writeback"),
                root=tmp_path,
                run=run,
                report=warnings.append,
            )["mode"]
            == "writeback"
        )
        assert any("Warning" in s for s in warnings)
    else:
        with pytest.raises(ValueError, match="Writeback with one SSD"):
            set_cache_mode(CacheModeIn(name="test", mode="writeback"), root=tmp_path, run=run)
        assert not machine.mutations


def test_agent_auth_and_manager_aggregation_and_notifications():
    driver = FakeDriver()
    snapshot = cache_guard.CacheGuard(Machine(health="failed"), None).run_once()
    driver.cache_guard_status = lambda: snapshot
    agent = TestClient(create_agent_app("n1", NodeRole.COMPUTE, "test-token", driver))
    assert agent.get("/agent/v1/cache-guard").status_code == 401
    assert (
        agent.get("/agent/v1/cache-guard", headers={"X-Ibhics-Token": "test-token"}).json()
        == snapshot
    )
    app = create_app(driver)
    client = TestClient(app)
    data = client.get("/api/v1/storage/cache-health").json()
    assert data["caches"][0]["bypassed"] and data["caches"][0]["node"]
    calls = []
    app.state.cache_health.event = lambda *a, **kw: calls.append(a)
    app.state.cache_health.tick()
    app.state.cache_health.tick()
    assert len(calls) == 1 and calls[0][0] == "storage.cache_bypassed"


def test_drbd_generated_resource_mapping_ignores_other_pool():
    def run(args):
        if args[1] == "status":
            return (
                "other role:Primary\n  disk:UpToDate\n  peer role:Secondary\n"
                "    peer-disk:UpToDate\n"
                "generated-abc role:Primary\n  disk:Diskless\n  peer role:Secondary\n"
                "    peer-disk:Outdated\n"
            )
        assert args[1] == "sh-ll-dev"
        return "/dev/ibhv-other/volume" if args[2] == "other" else "/dev/ibhv-test/volume"

    state = cache_guard.drbd_state(run, "test")
    assert state["disk"] == "Diskless" and not state["peer_up_to_date"]
    assert state["resources"][0]["resource"] == "generated-abc"
    with pytest.raises(RuntimeError, match="No DRBD resource mapped"):
        cache_guard.drbd_state(run, "nonexistent")


def test_remote_cache_guard_roundtrip():
    import httpx

    from ibhics.cluster.remote import AgentClient, RemoteDriver

    snapshot = {"caches": [], "actions": [], "checked_at": 123, "error": None}

    def handle(request):
        assert request.url.path == "/agent/v1/cache-guard"
        return httpx.Response(200, json=snapshot)

    http = httpx.Client(base_url="http://fake", transport=httpx.MockTransport(handle))
    assert (
        RemoteDriver(AgentClient("http://fake", "token", http=http)).cache_guard_status()
        == snapshot
    )


@pytest.mark.parametrize("same_cache", [True, False])
def test_unknown_cache_pv_requires_recorded_matching_uuids(tmp_path, same_cache):
    machine = Machine()
    original = machine.lvs
    unknown = False

    def lvs():
        data = original()
        for row in data:
            if row["lv_name"] == "[cache_cvol]":
                row["lv_uuid"] = "cache-old" if same_cache or not unknown else "cache-new"
                if unknown:
                    row["devices"] = "[unknown](0)"
        return data

    machine.lvs = lvs
    original_call = machine.__class__.__call__

    def run(args):
        if args[0] == "pvs":
            return report(
                "pv",
                [
                    {
                        "pv_name": "[unknown]" if unknown else "/dev/ssd",
                        "pv_uuid": "ssd-uuid",
                        "vg_name": machine.vg,
                        "pv_missing": "1" if unknown else "0",
                    },
                    {
                        "pv_name": "/dev/hdd",
                        "pv_uuid": "hdd-uuid",
                        "vg_name": machine.vg,
                        "pv_missing": "0",
                    },
                ],
            )
        return original_call(machine, args)

    path = tmp_path / "guard.json"
    cache_guard.CacheGuard(run, path).run_once()
    unknown, machine.uncache_fails = True, True
    guard = cache_guard.CacheGuard(run, path)  # topology survives restart
    row = guard.run_once()["caches"][0]
    assert row["bypassed"] == same_cache
    assert bool(machine.mutations) == same_cache


def test_smart_query_failure_does_not_silently_claim_healthy_telemetry():
    machine = Machine()

    def run(args):
        if args[0] == "smartctl":
            return '{"smartctl":{"exit_status":2}}'
        return machine(args)

    row = cache_guard.CacheGuard(run, None).run_once()["caches"][0]
    assert row["probe_errors"] and not machine.mutations


def test_action_timeout_is_logged_without_forced_fallback():
    machine = Machine(health="failed")

    def run(args):
        if args[0] == "lvconvert":
            raise subprocess.TimeoutExpired(args, 120)
        return machine(args)

    row = cache_guard.CacheGuard(run, None).run_once()["caches"][0]
    assert not row["bypassed"] and row["last_action"]["action"] == "bypass_failed"
    assert not any("--splitcache" in call for call in machine.calls)


def test_status_reads_previous_observation_while_probe_is_blocked():
    import threading

    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    machine = Machine()
    guard = cache_guard.CacheGuard(machine, None)
    guard.run_once()

    def run(args):
        entered.set()
        assert release.wait(3)
        return machine(args)

    guard.run = run
    worker = threading.Thread(target=guard.run_once)
    worker.start()
    assert entered.wait(2)
    reader = threading.Thread(target=lambda: (guard.snapshot(), finished.set()))
    reader.start()
    try:
        assert finished.wait(1), "Reading cached status must not wait for LVM or SMART"
    finally:
        release.set()
        worker.join(3)
        reader.join(3)


def test_bypassed_status_does_not_claim_hdd_running_after_data_failure():
    machine = Machine(health="failed")
    guard = cache_guard.CacheGuard(machine, None)
    assert guard.run_once()["caches"][0]["bypassed"]
    original = machine.lvs
    machine.lvs = lambda: [{**r, "lv_health_status": "partial"} for r in original()]
    row = guard.run_once()["caches"][0]
    assert not row["bypassed"] and "HDD data LV is unhealthy" in row["message"]


@pytest.mark.parametrize("stuck", [False, True])
def test_degraded_writeback_flushes_and_restores_policy_without_discarding(stuck):
    machine = Machine(mode="writeback", health="degraded", dirty=15)
    machine.stuck = stuck
    row = cache_guard.CacheGuard(machine, None, sleep=lambda _: None).run_once()["caches"][0]
    assert machine.policy == "smq"
    assert not any(c[0] in ("lvconvert", "vgreduce") for c in machine.calls)
    if stuck:
        assert machine.mode == "writeback" and machine.dirty == 15
        assert row["last_action"]["action"] == "mode_change_failed"
        assert not any("--cachemode" in c for c in machine.calls)
    else:
        assert machine.mode == "writethrough" and machine.dirty == 0
        assert machine.mutations == [
            ["lvchange", "--cachepolicy", "cleaner", "-y", "ibhc-test/data"],
            ["lvchange", "--cachemode", "writethrough", "-y", "ibhc-test/data"],
            ["lvchange", "--cachepolicy", "smq", "-y", "ibhc-test/data"],
        ]


def test_data_pv_lost_during_splitcache_never_reaches_forced_vgreduce():
    machine = Machine(health="failed")
    machine.missing, machine.uncache_fails = "/dev/ssd", True

    def run(args):
        if args[0] == "pvs" and machine.bypassed:
            machine.calls.append(args)
            return report(
                "pv",
                [
                    {"pv_name": path, "vg_name": machine.vg, "pv_missing": "1"}
                    for path in ("/dev/ssd", "/dev/hdd")
                ],
            )
        return machine(args)

    row = cache_guard.CacheGuard(run, None).run_once()["caches"][0]
    assert not row["bypassed"]
    assert row["last_action"]["action"] == "bypass_failed"
    assert not any(c[0] == "vgreduce" for c in machine.calls)


@pytest.mark.parametrize("assigned,probe_fails", [(False, False), (True, False), (False, True)])
def test_satellite_cache_without_resources_has_real_health(assigned, probe_fails):
    machine = Machine("ibhv")

    def run(args):
        if args[:2] == ["drbdadm", "status"]:
            if probe_fails:
                raise RuntimeError("DRBD probe failed")
            return ""
        if assigned and args[0] == "lvs":
            return report(
                "lv",
                machine.lvs()
                + [
                    {
                        "lv_name": "volume_00000",
                        "vg_name": machine.vg,
                        "segtype": "thin",
                    }
                ],
            )
        return machine(args)

    snapshot = cache_guard.CacheGuard(run, None, clock=lambda: 123).run_once()
    row = snapshot["caches"][0]
    assert snapshot["checked_at"] == 123 and snapshot["error"] is None
    assert row["state"] == "ok" and row["kind"] == "virtual"
    assert bool(row["probe_errors"]) == (assigned or probe_fails)
    if not assigned and not probe_fails:
        assert row["drbd"]["disk"] == "Unassigned"
        assert row["drbd"]["peer_up_to_date"] is False
        assert any(c[0] == "smartctl" for c in machine.calls)
        assert any(c[0] == "dmsetup" for c in machine.calls)
    assert not machine.mutations
