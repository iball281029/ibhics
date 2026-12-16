"""Balancer decisions and HTTP integration on in-process agents only."""

from concurrent.futures import Executor, Future
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from test_migration import NFS, Env

from ibhics.hypervisor import InvalidState
from ibhics.hypervisor.base import VMStats
from ibhics.hypervisor.fake import FakeDriver
from ibhics.manager import create_app
from ibhics.manager.auth import Auth, Role
from ibhics.manager.balancer import LoadBalancer
from ibhics.manager.ha import HighAvailability


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    e.add_shared_pool()
    e.cpu = {"node1": 80, "node2": 20}
    for name, driver in (("node1", e.node1), ("node2", e.node2)):
        host = driver.host_system()
        summary = host.summary()
        host.summary = lambda n=name, s=summary, d=driver: replace(
            s, cpu_percent=e.cpu[n], threads=4, memory_mb=d.host_info().memory_mb
        )
        driver.list_vm_stats = lambda d=driver: {v.uuid: VMStats(cpu_pct=100) for v in d.list_vms()}
    e.ha = HighAvailability(e.cluster, state_path=tmp_path / "ha.json")
    e.b = LoadBalancer(e.cluster, e.migrations, e.ha, tmp_path / "balance.json")
    e.uuid = e.create_vm("web01", pool="shared")
    return e


def warm(e, seconds=300, tick=False):
    e.cluster.refresh()
    (e.b.tick if tick else e.b.sample)()
    for _ in range(seconds // 30):
        e.clock.now += 30
        e.cluster.refresh()
        (e.b.tick if tick else e.b.sample)()


def test_off_never_moves_but_samples(env):
    warm(env, tick=True)
    assert env.b.mode == "off" and env.migrations.jobs() == []
    assert env.b.status()["nodes"]["node1"]["samples"] >= 10
    assert env.b.status()["recommendation"] is None


def test_suggest_explains_one_move_without_starting_it(env):
    env.b.configure("suggest")
    warm(env, tick=True)
    rec = env.b.status()["recommendation"]
    assert rec["uuid"] == env.uuid and rec["to"] == "node2"
    assert "CPU 80%" in rec["reason"] and "web01" in rec["reason"]
    assert max(rec["after"].values()) - min(rec["after"].values()) < 60
    assert env.migrations.jobs() == []


def test_auto_moves_one_at_a_time_and_waits_ten_minutes(env):
    env.create_vm("second", pool="shared")
    env.b.configure("auto")
    warm(env, tick=True)
    assert len(env.migrations.jobs()) == 1
    assert env.migrations.jobs()[0].reason == "Auto balance"
    warm(env, tick=True)  # has five minutes of new data but still in global cooldown
    assert len(env.migrations.jobs()) == 1
    warm(env, tick=True)
    assert len(env.migrations.jobs()) == 2
    assert all(j.state == "done" for j in env.migrations.jobs())
    assert len(env.b.events) == 2


class Held(Executor):
    def submit(self, fn, *args, **kwargs):
        return Future()  # keep the migration queued


def test_auto_does_not_overlap_its_pending_migration(env):
    env.create_vm("second", pool="shared")
    env.migrations._executor = Held()
    env.b.configure("auto")
    warm(env, tick=True)
    warm(env, seconds=900, tick=True)
    assert len(env.migrations.jobs()) == 1
    with pytest.raises(InvalidState, match="still running"):
        env.b.apply(uuid=env.uuid, node="node2")


def test_per_vm_cooldown_survives_fresh_samples(env):
    warm(env)
    env.b.apply(uuid=env.uuid, node="node2")
    env.cpu.update(node1=20, node2=80)
    warm(env)
    assert env.b.recommend() is None
    warm(env, seconds=3600)
    assert env.b.recommend()["uuid"] == env.uuid


@pytest.mark.parametrize("excluded", ["local", "no_move", "maintenance", "template", "backup"])
def test_ineligible_vm_never_moves(env, excluded):
    if excluded == "local":
        env.node1.stop_vm(env.uuid)
        env.uuid = env.create_vm("local01")
    elif excluded == "no_move":
        env.b.set_no_move(env.uuid, True)
    elif excluded == "maintenance":
        env.cluster.set_maintenance("node2", True)
    elif excluded == "template":
        # A malformed/imported running template is still excluded defensively.
        env.node1._vms[env.uuid].spec.template = True
    else:
        env.migrations._busy = lambda _: True
    env.b.configure("auto")
    warm(env, tick=True)
    assert env.migrations.jobs() == []


def test_no_quorum_does_not_recommend_or_apply(env):
    warm(env)
    env.agents.down.add("http://witness:8007")
    env.agents.down.add("http://node2:8007")
    env.clock.now += 30
    env.cluster.refresh()
    assert env.b.recommend() is None
    assert "quorum" in env.b.reason
    with pytest.raises(InvalidState, match="quorum"):
        env.b.apply(uuid=env.uuid, node="node2")


def test_insufficient_stale_or_interrupted_data_is_not_zero_load(env):
    warm(env, seconds=240)
    assert env.b.recommend() is None
    warm(env, seconds=60)
    assert env.b.recommend()
    env.clock.now += 100
    assert env.b.recommend() is None
    env.b.sample()
    assert env.b.recommend() is None
    env.node2.host_system().summary = lambda: (_ for _ in ()).throw(ValueError("no data"))
    env.b.sample()
    assert "node2" not in env.b.status()["nodes"]
    assert env.b.recommend() is None


def test_cpu_window_and_reserved_memory(env):
    warm(env, seconds=900)
    d = env.b.status()["nodes"]["node1"]
    assert 300 <= d["seconds"] <= 600
    assert d["mem"] == pytest.approx(100 * 2048 / 65536)
    env.cpu["node1"] = 40
    env.b.sample()
    assert 40 < env.b.status()["nodes"]["node1"]["cpu"] < 80


def test_keep_apart_is_prioritized_even_when_balanced(env):
    peer = env.create_vm("db01", pool="shared")
    env.cpu.update(node1=20, node2=20)
    env.b.add_rule("separate web and db", [env.uuid, peer])
    warm(env)
    rec = env.b.recommend()
    assert "Keep apart" in rec["reason"] and rec["to"] == "node2"
    env.b.apply(rec["id"])
    assert env.where(env.uuid) != env.where(peer)


def test_keep_apart_cannot_be_violated_at_destination(env):
    peer = env.create_vm("db01", node="node2", pool="shared")
    env.b.add_rule("separate", [env.uuid, peer])
    warm(env)
    assert env.b.recommend() is None


def test_apply_revalidates_new_exclusion_or_maintenance(env):
    warm(env)
    rec = env.b.recommend()
    env.b.set_no_move(env.uuid, True)
    with pytest.raises(InvalidState, match="no longer valid"):
        env.b.apply(rec["id"])
    env.b.set_no_move(env.uuid, False)
    env.cluster.set_maintenance("node2", True)
    with pytest.raises(InvalidState):
        env.b.apply(rec["id"])
    assert env.migrations.jobs() == []


def test_persistence_permissions_events_and_cooldown(env, tmp_path):
    env.b.configure("suggest", "high")
    peer = env.create_vm("peer", pool="shared")
    env.b.add_rule("separate", [env.uuid, peer])
    env.b.set_no_move(peer, True)
    warm(env)
    env.b.apply(uuid=env.uuid, node="node2")
    restored = LoadBalancer(env.cluster, env.migrations, state_path=tmp_path / "balance.json")
    assert restored.mode == "suggest" and restored.sensitivity == "high"
    assert restored.no_move == {peer} and len(restored.keep_apart) == 1
    assert restored.events[0]["ok"]
    assert restored._cooldown[env.uuid] > env.clock()
    assert restored._next_move > env.clock()
    assert (tmp_path / "balance.json").stat().st_mode & 0o777 == 0o600
    assert not (tmp_path / "balance.tmp").exists()
    assert LoadBalancer(env.cluster, env.migrations).mode == "off"


def test_ha_prefers_rule_compliance_but_can_fall_back(env):
    third = FakeDriver(memory_mb=8192, demo_console=False)
    env.cluster.add_local("node3", third)
    response = env.client.post("/api/v1/nodes/node3/pools", json=NFS)
    assert response.status_code == 201
    failed = env.create_vm("failed", pool="shared", node="node2")
    env.b.add_rule("separate", [failed, env.uuid])
    env.ha.enabled.add(failed)
    env.ha._observe()
    record = env.ha.records[failed]
    env.ha._restart_one(failed, record, env.cluster.member("node2"))
    assert third.get_vm(failed).state == "running"
    # With no compliant target that has enough RAM, HA still restarts the VM.
    another = env.create_vm("large", pool="shared", node="node2", memory_mb=10000)
    env.b.add_rule("fallback", [another, env.uuid])
    env.ha.enabled.add(another)
    env.ha._observe()
    record = env.ha.records[another]
    env.ha._restart_one(another, record, env.cluster.member("node2"))
    assert env.node1.get_vm(another).state == "running"


def test_api_settings_rules_validation_apply_and_task_reason(env):
    client = TestClient(create_app(env.cluster, migrations=env.migrations, ha=env.ha))
    b = client.app.state.balancer
    env.b = b
    assert client.get("/api/v1/balance").json()["settings"]["mode"] == "off"
    assert client.put("/api/v1/balance", json={"mode": "invalid"}).status_code == 422
    assert client.put("/api/v1/balance", json={"mode": "suggest"}).status_code == 200
    peer = env.create_vm("peer", pool="shared")
    route = "/api/v1/balance/rules"
    assert client.post(route, json={"name": "bad", "vms": [env.uuid]}).status_code == 422
    r = client.post(route, json={"name": "separate", "vms": [env.uuid, peer]})
    assert r.status_code == 201
    assert client.delete(f"{route}/{r.json()['id']}").status_code == 204
    path = f"/api/v1/vms/{peer}/balance"
    assert client.put(path, json={"no_move": "false"}).status_code == 422
    assert client.put(path, json={"no_move": True}).json()["no_move"]
    warm(env, tick=True)
    rec = client.get("/api/v1/balance").json()["recommendation"]
    result = client.post("/api/v1/balance/apply", json={"id": rec["id"]})
    assert result.status_code == 202, result.text
    assert client.get("/api/v1/migrations").json()[0]["reason"] == "Auto balance"
    assert client.post("/api/v1/balance/apply", json={"id": rec["id"]}).status_code == 409
    assert client.post("/api/v1/balance/apply", json={}).status_code == 422


def test_apply_works_in_off_mode_and_emits_only_on_success(env):
    events = []
    env.b.event = lambda *args, **kwargs: events.append(args)
    warm(env)
    assert env.b.mode == "off"
    env.b.apply(uuid=env.uuid, node="node2")
    assert events[0][0] == "balance.moved" and env.b.events[0]["ok"]


def test_failed_move_is_recorded_without_success_notification(env):
    env.node1.peers = {}
    events = []
    env.b.event = lambda *args, **kwargs: events.append(args)
    warm(env)
    job = env.b.apply(uuid=env.uuid, node="node2")
    assert job.state == "failed"
    assert not env.b.events[0]["ok"] and events == []


def test_api_permissions_follow_ha_and_migration_categories(env, tmp_path):
    from test_auth import as_user

    auth = Auth(state_path=tmp_path / "auth.json", audit_path=tmp_path / "audit.log")
    auth.bootstrap("first-Admin-pw")
    client = TestClient(create_app(env.cluster, migrations=env.migrations, ha=env.ha, auth=auth))
    viewer = as_user((client, auth), "reader", Role.VIEWER)
    operator = as_user((client, auth), "worker", Role.OPERATOR)
    assert viewer.get("/api/v1/balance").status_code == 200
    assert viewer.put("/api/v1/balance", json={"mode": "auto"}).status_code == 403
    assert operator.put("/api/v1/balance", json={"mode": "auto"}).status_code == 403
    assert (
        operator.put(f"/api/v1/vms/{env.uuid}/balance", json={"no_move": True}).status_code == 403
    )
    assert (
        viewer.post("/api/v1/balance/apply", json={"uuid": env.uuid, "node": "node2"}).status_code
        == 403
    )
    env.b = client.app.state.balancer
    warm(env)
    assert (
        operator.post("/api/v1/balance/apply", json={"uuid": env.uuid, "node": "node2"}).status_code
        == 202
    )


def test_wall_cooldowns_expire_across_restart(env, tmp_path):
    wall = datetime(2026, 12, 6, tzinfo=UTC)
    env.b._wall = lambda: wall
    warm(env)
    env.b.apply(uuid=env.uuid, node="node2")
    restored = LoadBalancer(
        env.cluster,
        env.migrations,
        state_path=tmp_path / "balance.json",
        wall=lambda: wall + timedelta(hours=2),
    )
    assert env.uuid not in restored._cooldown
    assert restored._next_move == env.clock()


def test_status_does_not_wait_for_slow_tick(env, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    env.b.configure("suggest")
    warm(env, tick=True)
    entered, release = threading.Event(), threading.Event()

    def slow_candidates():
        entered.set()
        assert release.wait(5)
        return [], "No eligible moves"

    monkeypatch.setattr(env.b, "_candidates", slow_candidates)
    with ThreadPoolExecutor(2) as pool:
        tick = pool.submit(env.b.tick)
        try:
            assert entered.wait(3)
            snapshot = pool.submit(env.b.status).result(timeout=1)
            assert snapshot["recommendation"]["uuid"] == env.uuid
            snapshot["settings"]["no_move"].append("external mutation")
            assert env.b.status()["settings"]["no_move"] == []
        finally:
            release.set()
        tick.result(timeout=3)


@pytest.mark.parametrize("change", ["configure", "no_move", "add_rule", "remove_rule"])
def test_settings_invalidate_published_recommendation(env, change):
    other = env.create_vm("second", pool="shared")
    rule = env.b.add_rule("Separate", [env.uuid, other])
    env.b.configure("suggest")
    warm(env, tick=True)
    assert env.b.status()["recommendation"]
    if change == "configure":
        env.b.configure(sensitivity="high")
    elif change == "no_move":
        env.b.set_no_move(env.uuid, True)
    elif change == "add_rule":
        env.b.add_rule("Separate again", [env.uuid, other])
    else:
        env.b.remove_rule(rule["id"])
    snapshot = env.b.status()
    assert snapshot["recommendation"] is None
    assert "settings changed" in snapshot["reason"]
