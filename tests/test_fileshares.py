"""File service integration uses temporary files and a fake command runner only."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from ibhics.fileshare import (
    LOCAL_STATE,
    SHARED_STATE,
    VIRTUAL_ROOT,
    FileShares,
    ShareIn,
    nt_hash,
)
from ibhics.manager.fileshares import register
from ibhics.manager.permissions import BUILTIN, category

PASSWORD = "Example-only-123"


class Runner:
    def __init__(self):
        self.calls = []
        self.passwd = {}
        self.groups = {}
        self.fail_testparm = False
        self.missing_samba = False
        self.du_timeout = False
        self.usage = 0
        self.imports = []
        self.passdb = set()

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        out, code = "", 0
        if args[0] == "getent":
            entries = self.passwd if args[1] == "passwd" else self.groups
            out = entries.get(args[2], "")
            code = 0 if out else 2
        elif args[0] == "useradd":
            self.passwd[args[-1]] = (
                f"{args[-1]}:x:{args[args.index('-u') + 1]}:"
                f"{args[args.index('-g') + 1]}::/:/usr/sbin/nologin"
            )
        elif args[0] == "groupadd":
            self.groups[args[-1]] = f"{args[-1]}:x:{args[2]}:"
        elif args[0] == "testparm" and self.fail_testparm:
            # Fail only after the managed include was written.
            include = Path(args[-1]).with_name("ibhics-shares.conf")
            code = int(include.exists() and "[team]" in include.read_text())
        elif args[0] == "which":
            code = int(self.missing_samba)
        elif args[0] == "pdbedit" and "-i" in args:
            source = args[args.index("-i") + 1].split(":", 1)[1]
            record = Path(source).read_text()
            assert oct(Path(source).stat().st_mode & 0o777) == "0o600"
            assert args[args.index("-e") + 1] == "tdbsam"
            self.imports.append(record)
            self.passdb.add(record.split(":", 1)[0])
        elif args[:2] == ["pdbedit", "-L"] and "-u" in args and hasattr(self, "passdb"):
            account = args[-1]
            code = int(account not in self.passdb)
            out = f"{account}:1:\n" if not code else ""
        elif args[0] == "du":
            if self.du_timeout:
                raise subprocess.TimeoutExpired(args, 3)
            out = f"{self.usage}\t{args[-1]}\n"
        return subprocess.CompletedProcess(args, code, stdout=out, stderr="")


@pytest.fixture
def node(tmp_path):
    run = Runner()
    service = FileShares(base=tmp_path, run=run, mounted=lambda _: True)
    conf = service.path("/etc/samba/smb.conf")
    conf.parent.mkdir(parents=True)
    conf.write_text(
        "# Existing configuration\n[global]\n  workgroup = EXISTING\n"
        "[iso]\n  path = /srv/iso\n  read only = yes\n"
    )
    service.path(VIRTUAL_ROOT).mkdir(parents=True)
    service.path("/pool").mkdir()
    return service, run


def user(service, scope="local"):
    return service.mutate(scope, "user-put", {"name": "alice", "password": PASSWORD})


def share(**overrides):
    data = {
        "name": "team",
        "pool": "one:default",
        "protocols": ["smb", "nfs"],
        "smb_users": ["alice"],
        "nfs_clients": ["192.168.1.0/24"],
        "soft_limit_gb": 1,
    }
    data.update(overrides)
    return data


def create(service, scope="local", **kwargs):
    root = str(VIRTUAL_ROOT) if scope == "virtualstorage" else "/pool"
    data = share(pool="virtualstorage" if scope == "virtualstorage" else "one:default", **kwargs)
    return service.mutate(scope, "put", data, root=root)


def test_nt_hash_vectors():
    assert nt_hash("") == "31D6CFE0D16AE931B73C59D7E0C089C0"
    assert nt_hash("password") == "8846F7EAEE8FB117AD06BDD830B7586C"


def test_create_smb_nfs_include_idempotence_and_existing_iso(node):
    service, run = node
    original = service.path("/etc/samba/smb.conf").read_text()
    user(service)
    result = create(service)
    first_uuid = result["shares"][0]["uuid"]
    create(service)
    conf = service.path("/etc/samba/smb.conf").read_text()
    assert conf.count("include = /etc/samba/ibhics-shares.conf") == 1
    assert conf.index("include =") < conf.index("[iso]")
    assert conf.split("[iso]")[1] == original.split("[iso]")[1]
    assert service.path("/etc/samba/smb.conf.pre-ibhics-shares").read_text() == original
    include = service.path("/etc/samba/ibhics-shares.conf").read_text()
    for expected in ("[team]", "valid users = ibs-alice", "read only = no", "create mask = 0660"):
        assert expected in include
    assert "server min protocol" not in conf + include
    assert service.list("local")["shares"][0]["uuid"] == first_uuid
    exports = [c for c in run.calls if c[0] == "exportfs" and "-o" in c]
    assert len(exports) == 2
    assert exports[0] == exports[1]
    assert "root_squash,sync,no_subtree_check,fsid=" in exports[0][2]
    assert exports[0][-1].endswith(":/pool/.ibhics-shares/team")
    assert all("virtualstorage.toml" not in " ".join(c) for c in run.calls)


def test_testparm_failure_rolls_back_both_files_and_state(node):
    service, run = node
    user(service)
    original = service.path("/etc/samba/smb.conf").read_bytes()
    run.fail_testparm = True
    with pytest.raises(ValueError, match="testparm"):
        create(service)
    assert service.path("/etc/samba/smb.conf").read_bytes() == original
    assert not service.path("/etc/samba/ibhics-shares.conf").exists()
    assert not service.list("local")["shares"]
    assert not any(c[0] in {"smbcontrol", "exportfs"} for c in run.calls)


def test_existing_generated_config_restored_on_invalid_update(node):
    service, run = node
    user(service)
    create(service)
    prior = service.path("/etc/samba/ibhics-shares.conf").read_bytes()
    state = service.path(LOCAL_STATE).read_bytes()
    run.fail_testparm = True
    with pytest.raises(ValueError):
        create(service, read_only=True)
    assert service.path("/etc/samba/ibhics-shares.conf").read_bytes() == prior
    assert service.path(LOCAL_STATE).read_bytes() == state


def test_failover_start_stop_preserves_local_and_gateway(node):
    service, run = node
    user(service)
    user(service, "virtualstorage")
    create(service, name="local-team")
    create(service, "virtualstorage")
    run.calls.clear()
    service.lifecycle("virtualstorage", False)
    include = service.path("/etc/samba/ibhics-shares.conf").read_text()
    assert "[local-team]" in include and "[team]" not in include
    assert [c for c in run.calls if c[0] == "exportfs"] == [
        ["exportfs", "-u", f"192.168.1.0/24:{VIRTUAL_ROOT}/.ibhics-shares/team"]
    ]
    service.lifecycle("virtualstorage", True)
    assert "[team]" in service.path("/etc/samba/ibhics-shares.conf").read_text()
    assert service.path(SHARED_STATE).exists()
    assert service.path("/etc/systemd/system/ibhics-fileshare@.service").exists()
    link = service.path(
        "/etc/systemd/system/drbd-services@virtualstorage.target.wants/ibhics-fileshare@virtualstorage.service"
    )
    assert link.is_symlink()
    unit = link.resolve().read_text()
    assert "PartOf=drbd-services@%i.target" in unit
    assert "After=drbd-services@%i.target" in unit
    assert "ExecStop=" in unit
    assert not any(c[0] == "exportfs" and "-a" in c for c in run.calls)


def test_secondary_refuses_shared_state_and_no_share_is_inert(tmp_path):
    run = Runner()
    service = FileShares(base=tmp_path, run=run, mounted=lambda _: False)
    with pytest.raises(ValueError, match="not mounted"):
        service.list("virtualstorage")
    service.lifecycle("local", True)
    assert run.calls == []
    assert not service.path("/etc/samba/smb.conf").exists()


def test_hashes_private_and_not_in_api_or_command_args(node, caplog):
    service, run = node
    result = user(service)
    state = service.path(LOCAL_STATE)
    assert state.stat().st_mode & 0o777 == 0o600
    assert PASSWORD not in state.read_text()
    digest = nt_hash(PASSWORD)
    assert digest in state.read_text()
    for text in (
        json.dumps(result),
        json.dumps(service.list("local")),
        caplog.text,
        json.dumps(run.calls),
    ):
        assert PASSWORD not in text and digest not in text and "nt_hash" not in text
    assert digest in run.imports[-1]
    assert any("/usr/sbin/nologin" in c for c in run.calls)


def test_delete_retains_files_and_requires_erase_confirmation(node):
    service, _ = node
    user(service)
    create(service)
    folder = service.path("/pool/.ibhics-shares/team")
    (folder / "keep.txt").write_text("important")
    with pytest.raises(ValueError, match="confirmation"):
        service.mutate("local", "delete", {"name": "team", "delete_data": True})
    service.mutate("local", "delete", {"name": "team"})
    assert (folder / "keep.txt").read_text() == "important"
    create(service)
    service.mutate("local", "delete", {"name": "team", "delete_data": True, "confirm_name": "team"})
    assert not folder.exists()


@pytest.mark.parametrize(
    "change",
    [
        {"name": "../bad"},
        {"name": "iso"},
        {"name": "homes"},
        {"name": "TEAM"},
        {"nfs_clients": ["0.0.0.0/0"]},
        {"nfs_clients": ["::/0"]},
        {"nfs_clients": ["192.168.0.1/24"]},
        {"nfs_clients": ["bad;touch /tmp/x"]},
        {"smb_users": ["bad\nadmin"]},
        {"soft_limit_gb": -1},
        {"soft_limit_gb": float("nan")},
        {"protocols": []},
        {"smb_users": []},
        {"nfs_clients": []},
    ],
)
def test_validation(change):
    with pytest.raises(ValueError):
        ShareIn.model_validate(share(**change))


def test_collision_samba_missing_symlink_and_in_use_user(node):
    service, run = node
    user(service)
    conf = service.path("/etc/samba/smb.conf")
    conf.write_text(conf.read_text() + "[team]\npath = /existing\n")
    with pytest.raises(ValueError, match="conflicts"):
        create(service)
    conf.write_text("[global]\n[iso]\npath=/srv/iso\n")
    run.missing_samba = True
    with pytest.raises(ValueError, match="apt install samba"):
        create(service)
    run.missing_samba = False
    create(service)
    with pytest.raises(ValueError, match="in use"):
        service.mutate("local", "user-delete", {"name": "alice"})
    target = service.path("/pool/.ibhics-shares/team")
    target.rmdir()
    target.symlink_to(service.path("/etc"), target_is_directory=True)
    with pytest.raises(ValueError, match="escapes"):
        create(service)


def test_usage_soft_limit_and_timeout(node):
    service, run = node
    user(service)
    create(service)
    run.usage = int(0.95 * 1024**3)
    assert service.usage("local")[0]["warning"] == "90%"
    run.usage = 1024**3
    assert service.usage("local")[0]["warning"] == "100%"
    run.du_timeout = True
    assert service.usage("local")[0]["used_bytes"] is None


def manager(service, *, admin=True, virtual_primary=None, nodes=1):
    class Driver:
        def pool_path(self, name):
            return "/pool"

        def list_pools(self):
            return [SimpleNamespace(name="default", active=True, type="dir")]

    member = SimpleNamespace(name="one", driver=Driver(), local=True, address=None)

    class Cluster:
        local_agent = "http://192.168.1.10:8001"

        def compute_members(self, healthy_only=True):
            return [member] * nodes

        def member(self, name):
            assert name == "one"
            return member

        def require_quorum(self):
            pass

    status = {"created": None}
    if virtual_primary:
        status = {
            "created": {"spec": {"name": "virtualstorage", "virtual_ip": "172.16.12.106"}},
            "resource": {"status": {"primary": virtual_primary, "service": "Started"}},
        }
    app = FastAPI()

    @app.middleware("http")
    async def auth(request, call_next):
        request.state.user = SimpleNamespace(role="admin" if admin else "operator")
        return await call_next(request)

    router = APIRouter(prefix="/api/v1")
    register(router, Cluster(), SimpleNamespace(status=lambda: status), service=service)
    app.include_router(router)
    from ibhics.manager.errors import install_driver_errors

    install_driver_errors(app)
    return TestClient(app)


def test_manager_public_api_patch_delete_and_allow_any(node):
    service, _ = node
    client = manager(service)
    response = client.post("/api/v1/share-users", json={"name": "alice", "password": PASSWORD})
    assert response.status_code == 201, response.text
    response = client.post("/api/v1/shares", json=share())
    assert response.status_code == 201, response.text
    assert response.json()["smb_address"] == r"\\192.168.1.10\team"
    response = client.patch("/api/v1/shares/team", json={"read_only": True})
    assert response.status_code == 200 and response.json()["read_only"]
    assert client.delete("/api/v1/share-users/alice").status_code == 409
    assert client.delete("/api/v1/shares/team").status_code == 200
    for route in ("/shares", "/share-users", "/shares/usage"):
        text = client.get("/api/v1" + route).text
        assert PASSWORD not in text and "nt_hash" not in text and nt_hash(PASSWORD) not in text
    operator = manager(service, admin=False)
    assert (
        operator.post(
            "/api/v1/shares", json=share(allow_any=True, nfs_clients=["0.0.0.0/0"])
        ).status_code
        == 403
    )


def test_permission_policy_and_real_auth_blocks_operator(tmp_path):
    from ibhics.hypervisor.fake import FakeDriver
    from ibhics.manager import create_app
    from ibhics.manager.auth import Auth, Role

    assert category("/api/v1/shares/{name}") == "files"
    assert category("/api/v1/share-users/{name}/password") == "files"
    assert "files" in BUILTIN["admin"]
    assert ("files" in BUILTIN["operator"]) == ("storage" in BUILTIN["operator"])
    auth = Auth(state_path=tmp_path / "users.json", audit_path=tmp_path / "audit.log")
    auth.add_user("operator", Role.OPERATOR, PASSWORD)
    auth.change_password("operator", PASSWORD, "Another-password-123")
    client = TestClient(create_app(FakeDriver(demo_console=False), auth=auth))
    assert (
        client.post(
            "/api/v1/auth/login", json={"username": "operator", "password": "Another-password-123"}
        ).status_code
        == 200
    )
    response = client.post("/api/v1/share-users", json={"name": "alice", "password": PASSWORD})
    assert response.status_code == 403


def test_virtual_api_routes_to_primary_and_uses_vip(node):
    service, _ = node
    client = manager(service, virtual_primary="one")
    assert (
        client.post("/api/v1/share-users", json={"name": "alice", "password": PASSWORD}).status_code
        == 201
    )
    response = client.post("/api/v1/shares", json=share(pool="virtualstorage"))
    assert response.status_code == 201, response.text
    assert response.json()["address"] == "172.16.12.106"
    assert response.json()["path"].startswith(str(VIRTUAL_ROOT))
    assert service.path(SHARED_STATE).exists()


def test_agent_requires_cluster_token_and_driver_resolves_pool(node, monkeypatch):
    from ibhics.agent.app import create_agent_app
    from ibhics.cluster.remote import AgentClient, RemoteDriver
    from ibhics.cluster.topology import NodeRole
    from ibhics.hypervisor.fake import FakeDriver

    service, _ = node
    monkeypatch.setattr("ibhics.fileshare.FileShares", lambda: service)
    driver = FakeDriver(demo_console=False)
    monkeypatch.setattr(driver, "pool_path", lambda _: "/pool")
    client = TestClient(create_agent_app("one", NodeRole.COMPUTE, "test-cluster-token", driver))
    assert client.get("/agent/v1/fileshares/local").status_code == 401
    remote = RemoteDriver(AgentClient("http://testserver", "test-cluster-token", http=client))
    result = remote.fileshares(
        "apply", "local", {"operation": "user-put", "name": "alice", "password": PASSWORD}
    )
    assert result["users"][0]["name"] == "alice"
    response = client.post(
        "/agent/v1/fileshares/local/apply",
        headers={"X-Ibhics-Token": "test-cluster-token"},
        json={"operation": "user-put", "name": "bob", "password": "s3cr3t"},
    )
    assert response.status_code == 422 and "s3cr3t" not in response.text
    assert remote.fileshares("list", "local")["users"]


def test_invalid_password_not_echoed_in_validation_response(node):
    service, _ = node
    client = manager(service)
    response = client.post("/api/v1/share-users", json={"name": "alice", "password": "s3cr3t"})
    assert response.status_code == 422 and "s3cr3t" not in response.text
    assert "input" not in response.text


def test_soft_limit_monitor_emits_events(node):
    service, run = node
    user(service)
    create(service)
    from ibhics.manager.notifications import Notifications

    notices = Notifications()
    member = SimpleNamespace(name="one", driver=None, local=True, address=None)
    cluster = SimpleNamespace(
        compute_members=lambda **_: [member], local_agent="http://192.168.1.10:8001"
    )
    monitor = register(
        APIRouter(),
        cluster,
        SimpleNamespace(status=lambda: {"created": None}),
        service=service,
        notifications=notices,
    )
    run.usage = int(0.95 * 1024**3)
    monitor()
    run.usage = 1024**3
    monitor()
    assert {e["event_id"] for e in notices.data["events"]} == {
        "files.soft_limit_near",
        "files.soft_limit_exceeded",
    }
    monitor()
    assert len(notices.data["events"]) == 2


def test_file_share_javascript():
    import shutil

    if not shutil.which("node"):
        pytest.skip("Node.js unavailable")
    result = subprocess.run(
        ["node", "tests/js/test_fileshares.cjs"], text=True, capture_output=True, timeout=15
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_secondary_replays_shared_credentials_over_stale_local_replica(node):
    service, run = node
    user(service)
    user(service, "virtualstorage")
    old = service.read("local")["users"]["alice"]["nt_hash"]
    service.mutate("virtualstorage", "user-put", {"name": "alice", "password": "New-test-password"})
    service.lifecycle("virtualstorage", True)
    latest = service.read("local")["users"]["alice"]["nt_hash"]
    assert latest != old
    service.lifecycle("local", True)
    assert latest in run.imports[-1]


def test_nfs_only_also_protects_existing_samba_name(node):
    service, _ = node
    conf = service.path("/etc/samba/smb.conf")
    conf.write_text(conf.read_text() + "[team]\npath=/existing\n")
    with pytest.raises(ValueError, match="conflicts"):
        create(service, protocols=["nfs"], smb_users=[])


def test_disk_pool_requires_mounted_filesystem_before_writing(node):
    service, _ = node
    service.mounted = lambda _: False
    with pytest.raises(ValueError, match="not mounted"):
        service.mutate(
            "local", "put", share(protocols=["nfs"], smb_users=[]), root="/pool", require_mount=True
        )
    assert not service.path("/pool/.ibhics-shares/team").exists()


def test_missing_samba_manager_error_has_install_command(node):
    service, run = node
    run.missing_samba = True
    client = manager(service)
    response = client.post("/api/v1/share-users", json={"name": "alice", "password": PASSWORD})
    assert response.status_code == 503
    assert "apt install samba" in response.text
    assert PASSWORD not in response.text


def test_real_manager_records_audit_without_password_or_hash(node, monkeypatch, tmp_path):
    from ibhics.hypervisor.fake import FakeDriver
    from ibhics.manager import create_app
    from ibhics.manager.auth import Auth, Role

    service, _ = node
    monkeypatch.setattr("ibhics.manager.fileshares.FileShares", lambda: service)
    auth = Auth(state_path=tmp_path / "console-users.json", audit_path=tmp_path / "audit.log")
    auth.add_user("owner", Role.ADMIN, PASSWORD)
    auth.change_password("owner", PASSWORD, "Admin-password-example")
    client = TestClient(
        create_app(
            FakeDriver(demo_console=False),
            auth=auth,
            virtual_storage_path=tmp_path / "virtual.json",
        )
    )
    assert (
        client.post(
            "/api/v1/auth/login", json={"username": "owner", "password": "Admin-password-example"}
        ).status_code
        == 200
    )
    response = client.post("/api/v1/share-users", json={"name": "alice", "password": PASSWORD})
    assert response.status_code == 201, response.text
    invalid = client.post("/api/v1/share-users", json={"name": "bob", "password": "s3cr3t"})
    assert invalid.status_code == 422 and "s3cr3t" not in invalid.text
    audit = (tmp_path / "audit.log").read_text()
    assert "/share-users" in audit
    assert PASSWORD not in audit and nt_hash(PASSWORD) not in audit


def test_user_delete_failure_does_not_report_success_or_forget_state(node):
    service, runner = node
    user(service)
    before = service.path(LOCAL_STATE).read_bytes()

    def fail_delete(args, **kwargs):
        if args[:2] == ["pdbedit", "-L"]:
            return subprocess.CompletedProcess(args, 0, stdout="ibs-alice:62000:Alice\n", stderr="")
        if args[:2] == ["pdbedit", "-x"]:
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="failure")
        return runner(args, **kwargs)

    service.run = fail_delete
    with pytest.raises(ValueError, match="pdbedit"):
        service.mutate("local", "user-delete", {"name": "alice"})
    assert service.path(LOCAL_STATE).read_bytes() == before


def test_virtual_share_listing_survives_offline_compute_peer(node):
    from ibhics.cluster.remote import NodeUnavailable
    from ibhics.manager.errors import install_cluster_errors

    service, _ = node
    user(service, "virtualstorage")
    create(service, "virtualstorage")

    class OfflineDriver:
        def fileshares(self, *args):
            raise NodeUnavailable("offline test peer")

    primary = SimpleNamespace(name="one", local=True, address=None, driver=None)
    offline = SimpleNamespace(
        name="two", local=False, address="http://192.0.2.2:8007", driver=OfflineDriver()
    )
    cluster = SimpleNamespace(
        compute_members=lambda **_: [primary, offline],
        member=lambda _: primary,
        local_agent="http://192.0.2.1:8007",
    )
    runtime = {
        "created": {"spec": {"name": "virtualstorage", "virtual_ip": "172.16.12.106"}},
        "resource": {"status": {"primary": "one", "service": "Started"}},
    }
    app = FastAPI()
    router = APIRouter(prefix="/api/v1")
    register(router, cluster, SimpleNamespace(status=lambda: runtime), service=service)
    app.include_router(router)
    install_cluster_errors(app)
    response = TestClient(app).get("/api/v1/shares")
    assert response.status_code == 200
    assert response.json()[0]["name"] == "team"
    assert response.json()[0]["address"] == "172.16.12.106"


def test_cluster_refuses_new_local_share_but_single_node_allows(node):
    service, _ = node
    client = manager(service, nodes=2)
    response = client.post("/api/v1/shares", json=share(protocols=["nfs"], smb_users=[]))
    assert response.status_code in (400, 409, 422), response.text
    assert "Virtual Storage" in response.text
    single = manager(service)
    response = single.post("/api/v1/shares", json=share(protocols=["nfs"], smb_users=[]))
    assert response.status_code == 201, response.text
