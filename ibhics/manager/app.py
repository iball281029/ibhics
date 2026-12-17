"""ibHiCS Manager: REST API and web console for a standalone node or a cluster."""

from __future__ import annotations

import asyncio
import contextlib
import csv
import gzip
import io
import json
import logging
import re
import socket
import threading
import time
from dataclasses import asdict, replace
from pathlib import Path

from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Request,
    Response,
    WebSocket,
    status,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers

from .. import RELEASE_NAME, __version__, console
from ..backup.targets import BackupTarget, TargetType
from ..cluster import Cluster, NodeUnavailable, Topology
from ..cluster.registry import read_members
from ..hypervisor import (
    HypervisorDriver,
    InvalidState,
    VMExists,
    VMInfo,
    VMNotFound,
    VMState,
)
from ..hypervisor.edge import FirewallRule
from ..hypervisor.serialize import guest_to_json
from ..importer import SourceNotFound
from ..storage import VirtualStoragePlan, save_plan
from ..storage_cache import CacheModeIn
from ..storage_cluster import StorageController, inventories
from ..storage_create import StorageCreateConfirm, StorageCreateSpec
from ..storage_scaleout import AddNodeIn, RFIn
from ..storage_software import software_status
from . import datastore
from .auth import Auth, AuthError, Forbidden, Role, User
from .backups import BackupManager, Policy
from .balancer import LoadBalancer
from .cluster_storage import group_pools, storage_identity
from .deploys import Deploy, DeployManager, DeployPlacementError
from .edge import EdgeManager
from .errors import install_cluster_errors, install_driver_errors, validation_error
from .imports import ImportManager, upload_path
from .migrations import MigrationManager
from .permissions import category
from .poollabels import PoolLabels
from .recycle import RecycleBin
from .schemas import (
    AuditOut,
    BackupOperation,
    BackupOut,
    BackupRequest,
    BackupTargetIn,
    BackupTargetOut,
    CdromRequest,
    CloneIn,
    ClusterCreate,
    ClusterOut,
    ClusterStorageOut,
    DeployOut,
    DiskMovesIn,
    EdgeOut,
    FirewallRuleIn,
    FirewallSimulateIn,
    FolderIn,
    GroupMembersIn,
    GuestOut,
    HostNetworkIn,
    HostOut,
    HostSettingsIn,
    ImportJobOut,
    ImportRequest,
    IsoOut,
    JobOut,
    LocalDiskOut,
    LoginOut,
    LoginRequest,
    MaintenanceIn,
    MemberOut,
    MigrateRequest,
    MigrationOut,
    NetTestIn,
    NodeDisplayNameIn,
    NodeJoin,
    PasswordChange,
    PolicyIn,
    PolicyOut,
    PoolCacheIn,
    PoolCreate,
    PoolFileOut,
    PoolOut,
    PowerIn,
    RecycleBinOut,
    RecycledOut,
    RenameIn,
    RestoreRequest,
    SnapshotIn,
    SnapshotOut,
    SourceIn,
    SourceOut,
    SourceTestOut,
    SourceVMOut,
    StopRequest,
    TemplateRequest,
    TerminalIn,
    UploadOut,
    UserIn,
    UserOut,
    UserUpdate,
    VMCreate,
    VMEditIn,
    VMGroupIn,
    VMGroupOut,
    VMGroupsOut,
    VMGroupUpdate,
    VMOut,
    VMSnapshotOut,
    VMStatsOut,
)
from .settings import Settings
from .usage import UsageHistory
from .vmgroups import VMGroups

STATIC_DIR = Path(__file__).parent / "static"
SESSION_COOKIE = "ibhics_session"
API = "/api/v1"
# Not under /usr: AppArmor's virt-aa-helper will not let a running VM open files there.
GUEST_TOOLS_ISO = "/var/lib/ibhics/tools/guest-tools.iso"
# Install media for new VMs, uploaded from the browser (Storage > ISO library).
ISO_DIR = Path("/var/lib/ibhics/iso")


def iso_path(folder: Path, filename: str) -> Path:
    """Where an uploaded ISO goes; refuses names that could leave the folder."""
    name = Path(filename).name
    if name != filename or name.startswith(".") or not name:
        raise ValueError("file name must not contain a path")
    if not name.lower().endswith(".iso") or not re.fullmatch(r"[\w.+\- ()]+", name):
        raise ValueError("upload an .iso file named with letters, digits, spaces, . _ - + ( )")
    return folder / name


async def receive_file(request: Request, target: Path, *, storage_guard=None) -> int:
    """Stream a request body to `target` through a hidden partial file; returns its size."""
    if storage_guard:
        storage_guard(target.parent)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f".{target.name}.partial")
    size = 0
    try:
        with open(partial, "wb") as f:
            if storage_guard:
                storage_guard(target.parent, file_fd=f.fileno())
            async for chunk in request.stream():
                await asyncio.to_thread(f.write, chunk)
                size += len(chunk)
        partial.replace(target)
    finally:
        partial.unlink(missing_ok=True)
    return size


# Viewers may read everything and operators may change VMs; these need an admin.
ADMIN_ROUTES = {
    ("POST", f"{API}/virtual-storage/software"),
    ("POST", f"{API}/virtual-storage/review"),
    ("POST", f"{API}/virtual-storage/create"),
    ("POST", f"{API}/virtual-storage/nodes"),
    ("PUT", f"{API}/virtual-storage/replication"),
    ("POST", f"{API}/virtual-storage/cache"),
    ("PUT", f"{API}/virtual-storage/plan"),
    ("PATCH", f"{API}/nodes/{{name}}/pools/{{pool}}"),
    ("GET", f"{API}/cluster/pairing"),
    ("POST", f"{API}/cluster/create"),
    ("PATCH", f"{API}/cluster/nodes/{{name}}"),
    ("POST", f"{API}/cluster/nodes"),
    ("POST", f"{API}/cluster/migration-tls/nodes/{{name}}/enroll"),
    ("POST", f"{API}/cluster/migration-tls/renew"),
    ("POST", f"{API}/cluster/nodes/{{name}}/attach-storage"),
    ("DELETE", f"{API}/cluster/nodes/{{name}}"),
    ("POST", f"{API}/nodes/{{name}}/pools"),
    ("DELETE", f"{API}/nodes/{{name}}/pools/{{pool}}"),
    ("DELETE", f"{API}/nodes/{{name}}/pools/{{pool}}/files"),
    ("POST", f"{API}/nodes/{{name}}/evacuate"),
    ("POST", f"{API}/nodes/{{name}}/maintenance"),
    ("PUT", f"{API}/nodes/{{name}}/network"),
    ("POST", f"{API}/nodes/{{name}}/network/confirm"),
    ("POST", f"{API}/nodes/{{name}}/network/undo"),
    ("PUT", f"{API}/nodes/{{name}}/settings"),
    ("POST", f"{API}/nodes/{{name}}/power"),
    ("POST", f"{API}/backup/targets"),
    ("DELETE", f"{API}/backup/targets/{{name}}"),
    ("DELETE", f"{API}/backup/targets/{{name}}/backups/{{backup_id}}"),
    ("POST", f"{API}/backup/policies"),
    ("PUT", f"{API}/backup/policies/{{name}}"),
    ("DELETE", f"{API}/backup/policies/{{name}}"),
    ("GET", f"{API}/users"),
    ("POST", f"{API}/users"),
    ("PATCH", f"{API}/users/{{name}}"),
    ("DELETE", f"{API}/users/{{name}}"),
    ("GET", f"{API}/audit"),
    ("PUT", f"{API}/activity/settings"),
    ("POST", f"{API}/migrate/sources"),
    ("POST", f"{API}/migrate/sources/test"),  # probes any host: admin, like adding one
    ("POST", f"{API}/networks"),
    ("DELETE", f"{API}/networks/{{name}}"),
    ("DELETE", f"{API}/migrate/sources/{{name}}"),
    ("POST", f"{API}/nodes/{{name}}/terminal"),
    ("POST", f"{API}/containers/{{name}}/exec"),
}
# Open to any signed-in user, even one who still has to replace their initial password.
SELF_ROUTES = {
    f"{API}/{path}"
    for path in (
        "notifications/read",
        "auth/me",
        "auth/logout",
        "auth/password",
        "auth/2fa",
        "auth/2fa/setup",
        "auth/2fa/confirm",
        "auth/2fa/disable",
    )
}


def required_role(method: str, route: str) -> Role:
    if (method, route) in ADMIN_ROUTES:
        return Role.ADMIN
    if method in ("GET", "HEAD") or route in SELF_ROUTES or route == f"{API}/assistant/explain":
        return Role.VIEWER
    return Role.OPERATOR


def session_token(headers, cookies) -> str | None:
    scheme, _, token = headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and token:
        return token
    return cookies.get(SESSION_COOKIE)


class ConsoleFiles(StaticFiles):
    """The web console. Browsers must check for a newer copy on every load (a cheap 304
    when unchanged): after an upgrade, a cached app.js from the old release next to the
    new index.html breaks the whole console."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._gzip_cache = {}
        self._gzip_lock = threading.Lock()

    def _compressed(self, response):
        stat = response.stat_result
        key = (str(response.path), stat.st_mtime_ns, stat.st_size)
        with self._gzip_lock:
            if key not in self._gzip_cache:
                body = gzip.compress(Path(response.path).read_bytes(), mtime=0)
                self._gzip_cache = {k: v for k, v in self._gzip_cache.items() if k[0] != key[0]}
                self._gzip_cache[key] = body
            return self._gzip_cache[key]

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        if Path(getattr(response, "path", path or "index.html")).suffix.lower() not in {
            ".js",
            ".css",
            ".html",
            ".svg",
            ".json",
        }:
            return response
        response.headers.add_vary_header("Accept-Encoding")
        headers = Headers(scope=scope)
        accepted = False
        for value in headers.get("accept-encoding", "").split(","):
            coding, *params = value.lower().split(";")
            if coding.strip() != "gzip":
                continue
            try:
                quality = next(
                    (float(p.split("=", 1)[1]) for p in params if p.strip().startswith("q=")), 1
                )
            except ValueError:
                quality = 0
            accepted |= quality > 0
        if (
            response.status_code != 200
            or "range" in headers
            or not accepted
            or response.stat_result.st_size <= 1024
        ):
            return response
        body = await run_in_threadpool(self._compressed, response)
        response.headers["Content-Encoding"] = "gzip"
        response.headers["Content-Length"] = str(len(body))
        return Response(
            content=b"" if scope["method"] == "HEAD" else body,
            status_code=200,
            headers=dict(response.headers),
            media_type=response.media_type,
        )


def create_app(
    cluster: Cluster | HypervisorDriver,
    heartbeat_interval: float = 0,
    backups: BackupManager | None = None,
    scheduler_interval: float = 0,
    migrations: MigrationManager | None = None,
    auth: Auth | None = None,
    imports: ImportManager | None = None,
    iso_dir: Path = ISO_DIR,
    groups: VMGroups | None = None,
    deploys: DeployManager | None = None,
    recycle_days: int = 0,
    edge_state: Path | None = None,
    usage: UsageHistory | None = None,
    virtual_storage_path: Path = Path("/var/lib/ibhics/virtual-storage.json"),
    pool_labels_path: Path | None = None,
    migration_tls=None,
    ha=None,
    activity=None,
    p2v=None,
    p2v_pin: str = "",
    replications=None,
    settings: Settings | None = None,
    active_manager: str | None = None,
    assistant=None,
) -> FastAPI:
    """Without `auth` every request is allowed: for tests and embedding only. The
    ibhics-manager command always passes one."""
    if isinstance(cluster, HypervisorDriver):
        cluster = Cluster.standalone(socket.gethostname(), cluster)
    settings = settings or Settings(
        path=auth._state_path.with_name("settings.json") if auth and auth._state_path else None,
        cluster_id=lambda: cluster.cluster_id,
        node_count=lambda: len(
            cluster.compute_members(healthy_only=False)
        ),  # a witness is not a licensed node
    )
    backups = backups or BackupManager(cluster)
    groups = groups or VMGroups()
    pool_labels = PoolLabels(pool_labels_path)
    storage_controller = StorageController(
        cluster, virtual_storage_path.with_name("virtual-storage-runtime")
    )

    from .cache_health import CacheHealth

    cache_health = CacheHealth(cluster)

    def backing_up(vm_name: str) -> bool:
        return any(
            (j.kind == "backup" or j.kind.startswith("distributed-"))
            and j.vm == vm_name
            and j.state in ("queued", "running")
            for j in backups.jobs()
        )

    from .container_ha import ContainerHA

    container_ha = ContainerHA(
        cluster,
        state_path=ha._path.with_name("container-ha.json")
        if ha is not None and getattr(ha, "_path", None)
        else None,
        tasks=backups,
    )
    migrations = migrations or MigrationManager(cluster, busy=backing_up)
    if migration_tls is not None:
        migrations.certificate_status = migration_tls.node_status
    balancer = LoadBalancer(
        cluster,
        migrations,
        ha=ha,
        state_path=ha._path.with_name("balance.json")
        if ha is not None and getattr(ha, "_path", None)
        else None,
    )

    def deployed(job: Deploy, vm: VMInfo) -> None:
        group = groups.members().get(job.source_uuid)  # beside its template in the tree
        if group:
            groups.assign([vm.uuid], group)

    deploys = deploys or DeployManager(cluster)
    deploys.on_done = deployed
    recycle = RecycleBin(cluster, recycle_days, forget=groups.forget)
    edge = EdgeManager(cluster, edge_state, groups=groups)

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI):
        metrics_task = None
        if usage is not None:

            async def sample_usage():
                while True:
                    try:
                        await asyncio.to_thread(usage.collect, cluster)
                    except Exception:
                        logging.getLogger(__name__).exception("Resource history collection failed")
                    await asyncio.sleep(10)

            metrics_task = asyncio.create_task(sample_usage())
        task = health_task = None
        if heartbeat_interval > 0:

            async def health() -> None:
                # Own loop: slow HA/balance ticks must not age members past the heartbeat
                # timeout, or a healthy cluster reads as lost quorum.
                while True:
                    try:
                        await asyncio.to_thread(cluster.refresh)
                    except Exception:
                        logging.getLogger(__name__).exception("Health check failed")
                    await asyncio.sleep(heartbeat_interval)

            health_task = asyncio.create_task(health())

            async def beat() -> None:
                while True:
                    if ha is not None:
                        try:
                            await asyncio.to_thread(ha.tick)
                        except Exception:
                            logging.getLogger(__name__).exception("HA check failed")
                    try:
                        await asyncio.to_thread(balancer.tick)
                    except Exception:
                        logging.getLogger(__name__).exception("Auto balance check failed")
                    try:
                        await asyncio.to_thread(container_ha.tick)
                    except Exception:
                        logging.getLogger(__name__).exception("Container HA check failed")
                    await asyncio.sleep(heartbeat_interval)

            task = asyncio.create_task(beat())
        scheduler = None
        if scheduler_interval > 0:

            async def schedule() -> None:
                while True:
                    for name, work in (
                        ("File share soft limits", fileshare_monitor),
                        ("SSD cache health", cache_health.tick),
                        ("Update check", lambda: settings.check(True)),
                        ("Backup schedule", backups.tick),
                        ("Old storage copies", cleanup_expired_transfers),
                        ("Replication schedule", replications.tick),
                    ):
                        try:
                            await asyncio.to_thread(work)
                        except Exception:
                            logging.getLogger(__name__).warning("%s failed; will retry", name)
                    try:
                        await asyncio.to_thread(
                            notifications.monitor, cluster, backups, replications, settings
                        )
                    except Exception:
                        logging.getLogger(__name__).warning("Alert monitoring failed; will retry")
                    for work in (recycle.purge_expired, activity.purge):
                        try:
                            await asyncio.to_thread(work)
                        except Exception:
                            logging.getLogger(__name__).warning(
                                "Scheduled cleanup failed; will retry"
                            )
                    try:
                        # A node that missed a new VLAN gets it once it is back.
                        await asyncio.to_thread(sync_all_networks)
                    except Exception:
                        logging.getLogger(__name__).exception("Network sync failed")
                    try:
                        # VM and group firewall rules follow moves and new addresses.
                        await asyncio.to_thread(edge.refresh)
                    except Exception:
                        logging.getLogger(__name__).exception("Firewall refresh failed")
                    await asyncio.sleep(scheduler_interval)

            scheduler = asyncio.create_task(schedule())
        yield
        for t in (task, health_task, scheduler, metrics_task):
            if t:
                t.cancel()

    app = FastAPI(title="ibHiCS Manager", version=__version__, lifespan=lifespan)
    app.state.cluster = cluster
    app.state.backups = backups
    app.state.balancer = balancer
    app.state.migrations = migrations
    app.state.deploys = deploys
    app.state.auth = auth
    app.state.settings = settings
    imports = imports or ImportManager(cluster)
    from .p2v import P2VError, P2VSessions

    p2v = p2v or P2VSessions()
    p2v.storage_guard = imports.require_data_storage
    imports.p2v = p2v
    deploys.migrations = migrations
    imports.migrations = migrations
    app.state.imports = imports
    from .replications import ReplicationManager

    replications = replications or ReplicationManager(imports)
    app.state.replications = replications
    from .notifications import Notifications

    notifications = Notifications(
        settings.path.with_name("notifications.json") if settings.path else None
    )
    app.state.container_ha = container_ha
    balancer.event = notifications.event
    container_ha.event = notifications.event
    app.state.notifications = notifications
    if migration_tls is not None:
        migration_tls.event = notifications.event
    cache_health.event = notifications.event
    app.state.cache_health = cache_health
    notifications.storage_status = storage_controller.status
    notifications.pool_label = pool_labels.get
    backups.notify = notifications.emit
    backups.record_backup = notifications.record_backup
    replications.notify = notifications.emit
    for source in (backups, replications, imports, migrations, settings):
        source.event = notifications.event
    if auth:
        auth.event = notifications.event
    if ha is not None:
        ha.event = notifications.event
    install_driver_errors(app)
    install_cluster_errors(app)

    from .approvals import Approvals, PendingApproval, risky

    approvals = Approvals(auth) if auth else None
    app.state.approvals = approvals
    if approvals:
        approvals.event = notifications.event
    settings.approval_required = lambda: bool(approvals and approvals.data["enabled"])

    @app.exception_handler(PendingApproval)
    async def pending_approval(request, exc):
        return JSONResponse(status_code=202, content=exc.item)

    async def guard(request: Request) -> User | None:
        if auth is None:
            return None
        user = approvals.execution_user(request.scope) or auth.authenticate(
            session_token(request.headers, request.cookies)
        )
        request.state.user = user
        execution = request.scope.get("ibhics.approval")
        if execution:
            request.state.audit_note = (
                f"approval={execution['id']} approver={execution['approver']}"
            )
        route = request.scope["route"].path
        if user.must_change_password and route not in SELF_ROUTES:
            raise Forbidden("change your initial password first")
        # An admin may always turn the requirement off, or nobody could undo it.
        unlock = route == f"{API}/security/2fa" and str(user.role) == "admin"
        if (
            (auth.require_2fa or user.require_totp)
            and not user.totp_secret
            and route not in SELF_ROUTES
            and not unlock
        ):
            raise Forbidden("2FA enrollment required; open Settings > My account")
        if route not in SELF_ROUTES:
            area = category(route)
            sensitive_read = (request.method, route) in ADMIN_ROUTES
            # Chat consumes a paid allowance but only reads infrastructure context.
            changes = request.method not in ("GET", "HEAD", "OPTIONS") and route not in {
                f"{API}/assistant/chat",
                f"{API}/assistant/explain",
                f"{API}/assistant/plan",
                f"{API}/assistant/review",
            }
            if (changes or sensitive_read) and area not in auth.permissions(user):
                raise Forbidden(
                    f"this needs operator/admin permission for {area}; you are {user.role}"
                )
            # Preserve the existing Operator boundary for backup schedule administration.
            # A custom Backup role can be delegated separately by an administrator.
            if (
                user.role == Role.OPERATOR
                and changes
                and route.startswith(f"{API}/backup/policies")
                and not route.endswith("/run")
            ):
                raise Forbidden("backup schedule administration needs the admin role")
            # Roles, security policy and signed-file trust are reserved for actual admins.
            admin_only = route.startswith((f"{API}/roles/", f"{API}/security/")) or route in {
                f"{API}/settings/config",
                f"{API}/settings/subscription",
                f"{API}/users/{{name}}/2fa/reset",
                f"{API}/cluster/migration-tls/nodes/{{name}}/enroll",
                f"{API}/cluster/migration-tls/renew",
            }
            if changes and admin_only and user.role != Role.ADMIN:
                raise Forbidden("this needs the admin role")
        assistant_plan = request.headers.get("X-IBHICS-Assistant-Plan")
        if assistant_plan:
            operations = app.state.assistant_operations
            planned = await asyncio.to_thread(operations.review, assistant_plan, user)
            if (
                request.method != "POST"
                or request.url.path != f"{API}{planned['path']}"
                or await request.json() != planned["body"]
            ):
                raise HTTPException(409, "The request differs from the confirmed assistant plan")
            operations.submitted(assistant_plan)
            request.state.audit_note = "Nong ib: user-confirmed action"
        approval_context = None
        if route in (f"{API}/settings/updates/install", f"{API}/settings/updates/rollback"):
            approval_context = settings.approval_context(rollback=route.endswith("/rollback"))
            if execution and execution.get("context") != approval_context:
                raise Forbidden("update package or backup changed; request a new approval")
        approval_candidate = route.startswith(
            (
                f"{API}/vms/",
                f"{API}/recycle-bin/",
                f"{API}/backup/targets",
                f"{API}/backup/policies",
                f"{API}/users/",
                f"{API}/security/",
                f"{API}/settings/updates/install",
                f"{API}/settings/updates/rollback",
            )
        )
        if (
            approvals.data["enabled"]
            and approval_candidate
            and request.method in ("POST", "PUT", "PATCH", "DELETE")
        ):
            raw = await request.body()
            if len(raw) <= 65536:
                try:
                    body = json.loads(raw or b"{}")
                except ValueError:
                    body = {}
                if not isinstance(body, dict):
                    raise ValueError("approval request must be a JSON object")
                if risky(request.method, route, body, auth, request.path_params):
                    if not execution:
                        if "password" in body:
                            raise ValueError(
                                "change the password separately from a risky user edit"
                            )
                        raise PendingApproval(
                            approvals.create(user, request, body, approval_context)
                        )
            else:
                raise ValueError("approval request exceeds size limit")
        return user

    from .activity import ActivityLog

    activity = activity or ActivityLog()

    @app.middleware("http")
    async def audit(request: Request, call_next):
        started = time.monotonic()
        named = ""
        if (
            request.method in ("POST", "PUT", "PATCH")
            and request.headers.get("content-type", "").startswith("application/json")
            and int(request.headers.get("content-length") or 0) <= 65536
        ):
            # The name of what is being created, for the change history. Never secrets:
            # only these keys are read.
            with contextlib.suppress(Exception):
                body = json.loads(await request.body() or b"{}")
                if isinstance(body, dict):
                    named = str(body.get("name") or body.get("username") or "")[:120]
        response = await call_next(request)
        if (
            request.method not in ("GET", "HEAD", "OPTIONS")
            and request.url.path.startswith(API)
            and request.url.path != f"{API}/auth/login"  # recorded by the login route
        ):
            user = getattr(request.state, "user", None)
            note = getattr(request.state, "audit_note", "")
            address = request.client.host if request.client else ""
            history_note = note or (f"name: {named}" if named else "")
            if auth is not None:
                auth.record(
                    user.name if user else "-",
                    request.method,
                    f"{request.url.path} {note}".strip(),
                    response.status_code,
                    address,
                )
            route = request.scope.get("route")
            try:
                activity.add(
                    user.name if user else "-",
                    request.method,
                    getattr(route, "path", ""),
                    request.url.path,
                    response.status_code,
                    address,
                    int((time.monotonic() - started) * 1000),
                    history_note,
                )
            except Exception:
                logging.getLogger(__name__).exception("could not record activity")
        return response

    public = APIRouter(prefix=API)
    api = APIRouter(prefix=API, dependencies=[Depends(guard)])

    # P2V agent uploads: no console session, the session's one-time token instead.

    def p2v_session(sid: str, token: str, *, replicate=False):
        try:
            return p2v.authorize(sid, token, replicate=replicate)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from None

    @public.post("/p2v/upload/{sid}/inventory")
    def p2v_inventory(sid: str, body: dict, x_p2v_token: str = Header(default="")) -> dict:
        try:
            return p2v.inventory(p2v_session(sid, x_p2v_token), body)
        except P2VError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

    @public.put("/p2v/upload/{sid}/disks/{index}")
    async def p2v_disk(sid: str, index: int, request: Request) -> dict:
        session = p2v_session(sid, request.headers.get("x-p2v-token", ""))
        gzip = request.headers.get("content-encoding", "").lower() == "gzip"
        loop = asyncio.get_running_loop()
        import queue

        chunks: queue.Queue = queue.Queue(maxsize=64)

        def drain():
            while (item := chunks.get()) is not None:
                yield item

        writer = loop.run_in_executor(None, p2v.write_disk, session, index, drain(), gzip)
        try:
            async for chunk in request.stream():
                if chunk:
                    await asyncio.to_thread(chunks.put, chunk)
        finally:
            await asyncio.to_thread(chunks.put, None)
        try:
            written = await writer
        except P2VError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        return {"disk": index, "bytes": written}

    @public.post("/p2v/upload/{sid}/finish")
    def p2v_finish(sid: str, x_p2v_token: str = Header(default="")) -> dict:
        try:
            return p2v.finish(p2v_session(sid, x_p2v_token)).public()
        except P2VError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

    @public.post("/p2v/upload/{sid}/delta/begin")
    def p2v_delta_begin(sid: str, body: dict, x_p2v_token: str = Header(default="")):
        try:
            return p2v.delta_begin(p2v_session(sid, x_p2v_token, replicate=True), body)
        except P2VError as exc:
            raise HTTPException(422, str(exc)) from None

    @public.put("/p2v/upload/{sid}/delta/{round_id}/disks/{index}/chunks/{chunk}")
    async def p2v_delta_chunk(sid: str, round_id: str, index: int, chunk: int, request: Request):
        from ..replication.store import CHUNK

        session = p2v_session(sid, request.headers.get("x-p2v-token", ""), replicate=True)
        data = bytearray()
        async for part in request.stream():
            if len(data) + len(part) > CHUNK:
                raise HTTPException(413, "chunk exceeds 4 MiB")
            data.extend(part)
        try:
            await asyncio.to_thread(p2v.delta_chunk, session, round_id, index, chunk, data)
        except P2VError as exc:
            raise HTTPException(422, str(exc)) from None
        return {"bytes": len(data)}

    @public.post("/p2v/upload/{sid}/delta/{round_id}/commit")
    def p2v_delta_commit(sid: str, round_id: str, x_p2v_token: str = Header(default="")):
        try:
            return p2v.delta_commit(p2v_session(sid, x_p2v_token, replicate=True), round_id)
        except P2VError as exc:
            raise HTTPException(422, str(exc)) from None

    @public.get("/health")
    def health() -> dict:
        return {
            "status": "ok",
            "version": __version__,
            "release": RELEASE_NAME,
            "auth": auth is not None,
        }

    from . import identity_api

    directory, sso = identity_api.initialize(app, settings, auth)
    identity_api.install(api, public, auth, directory, sso, SESSION_COOKIE)

    # Sign-in. Browsers get an HttpOnly, SameSite=Strict cookie, which other sites can
    # neither read nor make the browser send; scripts use the returned bearer token.

    @public.post("/auth/login", response_model=LoginOut)
    def login(body: LoginRequest, request: Request, response: Response) -> LoginOut:
        if auth is None:
            raise AuthError("sign-in is not enabled on this manager")
        address = request.client.host if request.client else ""
        try:
            session = identity_api.directory_login(auth, directory, body)
        except AuthError:
            auth.record(body.username, "LOGIN", "failed", 401, address)
            activity.add(body.username, "LOGIN", "", "failed", 401, address)
            raise
        auth.record(body.username, "LOGIN", "ok", 200, address)
        activity.add(body.username, "LOGIN", "", "ok", 200, address)
        response.set_cookie(
            SESSION_COOKIE,
            session.token,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
            path="/",
        )
        user = auth.user(session.user)
        return LoginOut(
            token=session.token,
            idle_timeout=int(auth.idle_timeout),
            user=UserOut.from_user(user),
        )

    @api.post("/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
    def logout(request: Request, response: Response) -> None:
        if auth is not None:
            auth.logout(session_token(request.headers, request.cookies) or "")
        response.delete_cookie(SESSION_COOKIE, path="/")

    @api.get("/auth/me", response_model=UserOut | None)
    def me(request: Request) -> UserOut | None:
        user = getattr(request.state, "user", None)
        return UserOut.from_user(user) if user else None

    @api.post("/auth/password", status_code=status.HTTP_204_NO_CONTENT)
    def change_password(body: PasswordChange, request: Request) -> None:
        if auth is None:
            raise AuthError("sign-in is not enabled on this manager")
        auth.change_password(request.state.user.name, body.current_password, body.new_password)

    # Users and the audit log (admins only, see ADMIN_ROUTES)

    def users() -> Auth:
        if auth is None:
            raise AuthError("sign-in is not enabled on this manager")
        return auth

    def acting(request: Request) -> str | None:
        user = getattr(request.state, "user", None)
        return user.name if user else None

    @api.get("/users", response_model=list[UserOut])
    def list_users() -> list[UserOut]:
        return [UserOut.from_user(u) for u in users().users()]

    @api.post("/users", response_model=UserOut, status_code=status.HTTP_201_CREATED)
    def add_user(body: UserIn, request: Request) -> UserOut:
        if body.role == "admin" and request.state.user.role != "admin":
            raise Forbidden("only admins can grant the admin role")
        return UserOut.from_user(users().add_user(body.name, body.role, body.password))

    @api.patch("/users/{name}", response_model=UserOut)
    def update_user(name: str, body: UserUpdate, request: Request) -> UserOut:
        if (
            users().user(name).role == "admin" or body.role == "admin"
        ) and request.state.user.role != "admin":
            raise Forbidden("only admins can manage admin accounts")
        user = users().update_user(
            name,
            role=body.role,
            enabled=body.enabled,
            password=body.password,
            acting=acting(request),
            require_totp=body.require_2fa,
        )
        return UserOut.from_user(user)

    @api.delete("/users/{name}", status_code=status.HTTP_204_NO_CONTENT)
    def delete_user(name: str, request: Request) -> None:
        if users().user(name).role == "admin" and request.state.user.role != "admin":
            raise Forbidden("only admins can manage admin accounts")
        users().delete_user(name, acting=acting(request))

    @api.get("/p2v/sessions")
    def p2v_sessions() -> list[dict]:
        return [s.public() for s in p2v.list()]

    @api.post("/p2v/sessions", status_code=status.HTTP_201_CREATED)
    def p2v_open(request: Request, body: dict) -> dict:
        pool = str(body.get("pool", ""))
        local = next((m for m in cluster.compute_members() if m.local), None)
        if local is None:
            raise HTTPException(status_code=409, detail="no local compute node")
        folder = local.driver.pool_path(pool)
        if not folder:
            raise HTTPException(
                status_code=409, detail=f"{pool!r} is not a folder-based storage pool on this node"
            )
        session, token = p2v.open(pool, Path(folder))
        server = f"{request.url.scheme}://{request.url.netloc}"
        pin = f" --pin '{p2v_pin}'" if p2v_pin else ""
        fetch = f"--pinnedpubkey 'sha256//{p2v_pin}' -k" if p2v_pin else "-k"
        command = (
            f"curl -fsS {fetch} {server}/p2v-agent.sh | sudo bash -s -- --server {server} "
            f"--session {session.id} --token '{token}'{pin}"
        )
        return {
            "session": session.public(),
            "command": command,
            "agent_token": token,
            "windows_agent_url": f"{API}/p2v/sessions/{session.id}/agent.exe",
        }

    @api.get("/p2v/sessions/{sid}/agent.exe")
    def p2v_windows_agent(sid: str, request: Request, x_p2v_token: str = Header(default="")):
        from .p2v import WINDOWS_AGENT

        session = p2v_session(sid, x_p2v_token)
        if not WINDOWS_AGENT.is_file():
            raise HTTPException(
                status_code=404, detail="Windows agent is not included in this build"
            )
        config = {
            "server": f"{request.url.scheme}://{request.url.netloc}",
            "session": session.id,
            "token": x_p2v_token,
            "pin": p2v_pin,
        }
        trailer = b"\n#IBHICS-P2V#" + json.dumps(config).encode() + b"#END#"
        return Response(
            WINDOWS_AGENT.read_bytes() + trailer,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="ibhics-p2v-{session.id}.exe"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @api.delete("/p2v/sessions/{sid}", status_code=status.HTTP_204_NO_CONTENT)
    def p2v_close(sid: str) -> None:
        p2v.delete(sid)

    @api.get("/activity")
    def activity_log(
        request: Request,
        category: str = "",
        result: str = "",
        q: str = "",
        days: int = 0,
        limit: int = 500,
        offset: int = 0,
    ) -> dict:
        rows = activity.query(category, result, q, days, limit, offset)
        user = getattr(request.state, "user", None)
        if auth is not None and (user is None or user.role != Role.ADMIN):
            for row in rows:
                row["address"] = ""  # client addresses and command text are for admins
                if not row["note"].startswith("name: "):
                    row["note"] = ""
        return {"events": rows, "retention_days": activity.retention_days}

    @api.get("/activity.csv")
    def activity_csv(
        request: Request, category: str = "", result: str = "", q: str = "", days: int = 0
    ) -> Response:
        rows = activity.query(category, result, q, days, limit=5000)
        user = getattr(request.state, "user", None)
        if auth is not None and (user is None or user.role != Role.ADMIN):
            for row in rows:
                row["address"] = ""
                if not row["note"].startswith("name: "):
                    row["note"] = ""
        return Response(
            activity.to_csv(rows),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="ibhics-activity.csv"'},
        )

    @api.put("/activity/settings")
    def activity_settings(body: dict) -> dict:
        try:
            days = int(body.get("retention_days", 0))
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="retention_days must be a number") from None
        try:
            return {"retention_days": activity.set_retention(days)}
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @api.get("/audit", response_model=list[AuditOut])
    def audit_log(limit: int = 200) -> list[AuditOut]:
        return [AuditOut(**e.__dict__) for e in users().audit(min(max(limit, 1), 1000))]

    # Cluster

    @api.get("/cluster", response_model=ClusterOut)
    def cluster_status() -> ClusterOut:
        topology = cluster.topology()
        return ClusterOut(
            cluster_id=cluster.cluster_id,
            name=cluster.cluster_name,
            topology=topology,
            active_manager=active_manager,
            quorum=cluster.has_quorum(),
            ha_capable=topology in (Topology.TWO_NODE_WITNESS, Topology.CLUSTER),
            members=[
                MemberOut(
                    storage=storage_controller.attachment_status(m.name),
                    name=m.name,
                    display_name=m.display_name or m.name,
                    role=m.role,
                    address=m.address,
                    local=m.local,
                    healthy=cluster.is_healthy(m),
                    last_error=m.last_error,
                    maintenance=m.maintenance,
                )
                for m in cluster.members()
            ],
        )

    @api.get("/usage/history")
    def usage_history(
        range: str = "now", resolution: str | None = None, utc_offset: int = 0
    ) -> dict:
        if usage is None:
            return {"points": [], "range": range, "note": "Server history is not configured"}
        try:
            return usage.history(range, resolution=resolution, utc_offset=utc_offset)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @api.post("/cluster/create", response_model=ClusterOut, status_code=status.HTTP_201_CREATED)
    def create_cluster(body: ClusterCreate) -> ClusterOut:
        cluster.create_cluster(body.name)
        return cluster_status()

    @api.get("/storage/cache-health")
    def storage_cache_health() -> dict:
        return cache_health.collect()

    @api.get("/cluster/pairing")
    def cluster_pairing(request: Request, response: Response) -> dict:
        response.headers["Cache-Control"] = "no-store"
        host = request.url.hostname
        if ":" in host:
            host = f"[{host}]"
        return {**cluster.pairing(), "address": f"http://{host}:8007"}

    membership_lock = threading.Lock()

    @api.post("/cluster/nodes", response_model=MemberOut, status_code=status.HTTP_201_CREATED)
    def join_node(body: NodeJoin) -> MemberOut:
        with membership_lock:
            if body.role == "compute":
                license = settings.license()
                count = len(cluster.compute_members(healthy_only=False))
                if settings.data.get("license") and (not license or license["nodes"] < count + 1):
                    raise HTTPException(
                        status_code=403,
                        detail=(
                            "License does not cover another compute node; update the license first"
                        ),
                    )
            member = cluster.join(
                body.name,
                body.role,
                body.address,
                body.agent_token.get_secret_value() if body.agent_token else "",
            )
        if migration_tls is not None and member.role == "compute":
            migration_tls.enroll_background(member.name)
        storage = {"status": "not attached"}
        return MemberOut(
            storage=storage,
            name=member.name,
            display_name=member.display_name or member.name,
            role=member.role,
            address=member.address,
            local=member.local,
            healthy=cluster.is_healthy(member),
            last_error=None,
        )

    @api.post("/cluster/nodes/{name}/attach-storage")
    def attach_node_storage(name: str) -> dict:
        return storage_controller.attach_storage(cluster.member(name))

    @api.patch("/cluster/nodes/{name}", response_model=MemberOut)
    def update_node_display_name(name: str, body: NodeDisplayNameIn) -> MemberOut:
        member = cluster.set_display_name(name, body.display_name)
        return MemberOut(
            name=member.name,
            display_name=member.display_name or member.name,
            role=member.role,
            address=member.address,
            local=member.local,
            healthy=cluster.is_healthy(member),
            last_error=member.last_error,
            maintenance=member.maintenance,
        )

    @api.delete("/cluster/nodes/{name}", status_code=status.HTTP_204_NO_CONTENT)
    def remove_node(name: str) -> None:
        was_compute = any(m.name == name and m.role == "compute" for m in cluster.members())
        member = next((m for m in cluster.members() if m.name == name), None)
        if member is None:
            raise HTTPException(status_code=404, detail="Node not found")
        if member.local:
            raise HTTPException(status_code=400, detail="The manager node cannot be removed")
        storage_controller.detach_storage_client(member)
        cluster.remove(name)
        if migration_tls is not None and was_compute:
            migration_tls.revoke_background(name)

    @api.get("/balance")
    def balance_status() -> dict:
        return balancer.status()

    @api.put("/balance")
    def balance_settings(body: dict) -> dict:
        balancer.configure(body.get("mode"), body.get("sensitivity"))
        return balancer.status()

    @api.put("/vms/{uuid}/balance")
    def balance_vm(uuid: str, body: dict) -> dict:
        balancer.set_no_move(uuid, body.get("no_move"))
        return {"uuid": uuid, "no_move": uuid in balancer.no_move}

    @api.post("/balance/rules", status_code=201)
    def balance_rule(body: dict) -> dict:
        return balancer.add_rule(body.get("name"), body.get("vms"))

    @api.delete("/balance/rules/{rule_id}", status_code=204)
    def delete_balance_rule(rule_id: str) -> None:
        balancer.remove_rule(rule_id)

    @api.post("/balance/apply", status_code=202)
    def apply_balance(body: dict) -> dict:
        if not body.get("id") and not (body.get("uuid") and body.get("node")):
            raise ValueError("provide a recommendation id or uuid and node")
        return balancer.apply(body.get("id"), body.get("uuid"), body.get("node")).__dict__

    @api.get("/ha")
    def ha_status() -> dict:
        if ha is None:
            return {"vms": [], "moved": {}, "events": [], "available": False}
        return {**ha.status(), "available": True}

    @api.put("/vms/{uuid}/ha")
    def set_vm_ha(uuid: str, body: dict) -> dict:
        if ha is None:
            raise HTTPException(status_code=409, detail="HA restart is not available here")
        ha.set_enabled(uuid, bool(body.get("enabled")))
        return {"uuid": uuid, "enabled": uuid in ha.enabled}

    @api.get("/cluster/migration-tls")
    def migration_tls_status() -> dict:
        if migration_tls is None:
            return {"enabled": False, "nodes": {}, "events": []}
        return migration_tls.status()

    @api.post("/cluster/migration-tls/nodes/{name}/enroll", status_code=202)
    def migration_tls_enroll(name: str) -> dict:
        from .migration_tls import EnrollmentBusy

        if migration_tls is None:
            raise HTTPException(status_code=409, detail="migration TLS is not managed here")
        try:
            return migration_tls.request_enroll(name)
        except EnrollmentBusy as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @api.post("/cluster/migration-tls/renew")
    def migration_tls_renew() -> list[dict]:
        if migration_tls is None:
            raise HTTPException(status_code=409, detail="migration TLS is not managed here")
        try:
            return migration_tls.renew_all()
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @api.get("/nodes/{name}/pci")
    def node_pci(name: str) -> dict:
        return cluster.member(name).driver.pci_inventory()

    @api.get("/gpu-overview")
    def gpu_overview() -> dict:
        nodes, errors = [], []
        for member in cluster.compute_members():
            try:
                catalog = member.driver.pci_inventory()
                nodes.append(
                    {
                        "node": member.name,
                        **catalog,
                        "devices": [d for d in catalog["devices"] if d["kind"] == "gpu"],
                    }
                )
            except Exception as exc:
                errors.append({"node": member.name, "error": str(exc)})
        return {"nodes": nodes, "errors": errors}

    def check_hostdev_permission(request: Request) -> None:
        user = getattr(request.state, "user", None)
        if auth is not None and (
            user is None or (user.role != Role.ADMIN and "cluster" not in auth.permissions(user))
        ):
            raise Forbidden(
                "attaching host devices requires admin or cluster permission and VM edit permission"
            )

    @api.get("/nodes/{name}/hardware-capabilities")
    def hardware_capabilities(name: str) -> dict:
        return cluster.member(name).driver.hardware_capabilities()

    @api.get("/nodes/{name}/host", response_model=HostOut)
    def node_host(name: str) -> HostOut:
        return HostOut.from_info(cluster.member(name).driver.host_info())

    @api.get("/nodes/{name}/disks", response_model=list[LocalDiskOut])
    def node_disks(name: str) -> list[LocalDiskOut]:
        """Whole disks on the node that a new LVM pool could use."""
        return [LocalDiskOut(**asdict(d)) for d in cluster.member(name).driver.list_local_disks()]

    # The node itself: Nodes > node > Summary, Network and Settings.

    def host_of(name: str):
        return cluster.member(name).driver.host_system()

    @api.get("/nodes/{name}/summary")
    def node_summary(name: str) -> dict:
        return asdict(host_of(name).summary())

    @api.get("/nodes/{name}/lldp")
    def node_lldp(name: str) -> list[dict]:
        return host_of(name).lldp()

    @api.get("/nodes/{name}/nics")
    def node_nics(name: str) -> list[dict]:
        return [asdict(n) for n in host_of(name).nics()]

    @api.get("/nodes/{name}/hardware")
    def node_hardware(name: str) -> dict:
        return host_of(name).hardware_health()

    @api.get("/nodes/{name}/network")
    def node_network(name: str) -> dict:
        return asdict(host_of(name).network())

    @api.put("/nodes/{name}/network")
    def apply_node_network(name: str, body: HostNetworkIn) -> dict:
        """Applies at once; put back by itself unless confirmed within two minutes."""
        return asdict(host_of(name).apply_network(body.to_network(), name))

    @api.get("/nodes/{name}/network/state")
    def node_network_state(name: str) -> dict:
        return asdict(host_of(name).network_state())

    @api.post("/nodes/{name}/network/confirm")
    def confirm_node_network(name: str) -> dict:
        return asdict(host_of(name).confirm_network())

    @api.post("/nodes/{name}/network/undo")
    def undo_node_network(name: str) -> dict:
        return asdict(host_of(name).undo_network())

    @api.get("/nodes/{name}/settings")
    def node_settings(name: str) -> dict:
        return asdict(host_of(name).settings())

    @api.put("/nodes/{name}/settings")
    def update_node_settings(name: str, body: HostSettingsIn) -> dict:
        return asdict(host_of(name).update_settings(body.to_edit()))

    @api.get("/nodes/{name}/timezones")
    def node_timezones(name: str) -> list[str]:
        return host_of(name).timezones()

    @api.post("/nodes/{name}/power", status_code=status.HTTP_202_ACCEPTED)
    def node_power(name: str, body: PowerIn) -> None:
        member = cluster.member(name)
        running = [vm.spec.name for vm in member.driver.list_vms() if vm.state != VMState.STOPPED]
        if running and not body.force:
            raise InvalidState(
                f"{len(running)} VM(s) still run on {name} ({', '.join(running[:3])}): "
                "shut them down or move them first"
            )
        member.driver.host_system().power(body.action)

    from .networks import install_network_routes

    install_network_routes(api, app, cluster, edge, edge_state)
    sync_all_networks = app.state.sync_networks

    # Distributed firewall: one config for the cluster.

    @api.get("/edge", response_model=EdgeOut)
    def get_edge() -> EdgeOut:
        return EdgeOut(**edge.view())

    @api.put("/edge/rules", response_model=EdgeOut)
    def set_rules(body: list[FirewallRuleIn], safe: bool = False) -> EdgeOut:
        rules = [FirewallRule(**r.model_dump()) for r in body]
        return EdgeOut(**edge.set_rules(rules, safe=safe))

    @api.post("/edge/confirm", response_model=EdgeOut)
    def confirm_rules() -> EdgeOut:
        """Keep a safe firewall change; without this it rolls back after a minute."""
        return EdgeOut(**edge.confirm())

    @api.post("/edge/simulate")
    def simulate_flow(body: FirewallSimulateIn) -> dict:
        return edge.simulate(body.src, body.dst, body.proto, body.port)

    # Terminal (v0.8): diagnostic commands on a node, from an allowlist; admins only,
    # and each command is written to the audit log.

    @api.post("/nodes/{name}/terminal")
    def node_terminal(name: str, body: TerminalIn, request: Request) -> dict:
        request.state.audit_note = body.command[:300]
        code, output = cluster.member(name).driver.run_command(body.command)
        return {"node": name, "code": code, "output": output[-200_000:]}

    @api.post("/edge/test")
    def net_test(body: NetTestIn) -> dict:
        return edge.test(body.kind, body.target, body.network, body.node)

    # Storage pools live on each node. Shared storage (NFS, a shared LUN) is added
    # to every node that should reach it, under the same pool name.

    def distributed_capacity():
        from ..hypervisor.distributed import CONFIG, Provider
        from ..storage_distributed import provider_config

        catalog = {}
        try:
            runtime = storage_controller.status()
            catalog = runtime.get("scaleout", storage_controller._catalog())
            if runtime["created"] and catalog.get("nodes"):
                owner = cluster.member(runtime["controller_node"])
                # Capacity can be read by the manager even if it is not a data node.
                config = provider_config(
                    runtime["created"], catalog, node=owner.name, owner=owner.name
                )
                if not owner.local:
                    config.update(agent=owner.address, token=owner.agent_token or cluster._token)
                return Provider(config).capacity(catalog["replicas"])
            if CONFIG.exists():
                return Provider().capacity(catalog["replicas"])
        except Exception:
            pass
        if catalog.get("nodes"):
            return dict(capacity_gib=None, allocated_gib=None, available_gib=None)
        return None

    def combined_pool(pool, extra):
        if pool.name == "virtualstorage" and extra:
            used = (
                pool.allocation_gb + extra["allocated_gib"]
                if pool.active
                and pool.allocation_gb is not None
                and extra["allocated_gib"] is not None
                else None
            )
            # LINSTOR free space already excludes the legacy export's written blocks,
            # so the pool total adds them back once (RF2 legacy data counts once).
            total = (
                extra["capacity_gib"] + pool.allocation_gb
                if extra["capacity_gib"] is not None and used is not None
                else None
            )
            return replace(
                pool,
                capacity_gb=total,
                available_gb=max(0, total - used) if total is not None else None,
                allocation_gb=used,
            )
        return pool

    def read_pools(member):
        try:
            return member, member.driver.list_pools()
        except NodeUnavailable as exc:
            member.last_error = str(exc)
            return member, []

    @api.get("/pools", response_model=list[PoolOut])
    def list_pools() -> list[PoolOut]:
        extra = distributed_capacity()
        result = []
        for member, pools in read_members(cluster.compute_members(), read_pools):
            for pool in pools:
                pool = combined_pool(pool, extra)
                out = PoolOut.from_info(pool, member.name)
                out.storage_id, out.scope = storage_identity(member.name, pool)
                if member.local:
                    out.display_name = pool_labels.get(pool.name)
                result.append(out)
        return result

    @api.get("/storage", response_model=list[ClusterStorageOut])
    def list_storage() -> list[ClusterStorageOut]:
        extra = distributed_capacity()
        rows = []
        for member, pools in read_members(cluster.compute_members(), read_pools):
            for pool in pools:
                if member.local:
                    pool = replace(pool, display_name=pool_labels.get(pool.name))
                rows.append((member.name, combined_pool(pool, extra)))
        return [ClusterStorageOut(**asdict(storage)) for storage in group_pools(rows)]

    @api.patch("/storage/{storage_id:path}")
    def rename_storage(storage_id: str, body: NodeDisplayNameIn) -> dict:
        cluster.require_quorum()
        attachments = []
        results = []
        for member in cluster.compute_members(healthy_only=False):
            if not cluster.is_healthy(member):
                results.append(
                    {
                        "node": member.name,
                        "ok": False,
                        "error": "node is unavailable; attachments could not be inspected",
                    }
                )
                continue
            try:
                for info in member.driver.list_pools():
                    identity, scope = storage_identity(member.name, info)
                    if identity == storage_id:
                        if scope != "shared":
                            raise HTTPException(400, "rename local pools through their node")
                        attachments.append((member, info))
            except NodeUnavailable as exc:
                results.append({"node": member.name, "ok": False, "error": str(exc)})
        if not attachments:
            raise HTTPException(404, "storage does not exist or has no reachable attachments")
        for member, info in attachments:
            try:
                renamed = rename_pool(member.name, info.name, body)
                results.append(
                    {
                        "node": member.name,
                        "pool": info.name,
                        "ok": True,
                        "display_name": renamed.display_name,
                    }
                )
            except Exception as exc:
                results.append(
                    {"node": member.name, "pool": info.name, "ok": False, "error": str(exc)}
                )
        return {"storage_id": storage_id, "results": results}

    @api.patch("/nodes/{name}/pools/{pool}", response_model=PoolOut)
    def rename_pool(name: str, pool: str, body: NodeDisplayNameIn) -> PoolOut:
        cluster.require_quorum()
        member = cluster.member(name)
        info = next((p for p in member.driver.list_pools() if p.name == pool), None)
        if info is None:
            raise HTTPException(404, "storage pool does not exist")
        if member.local:
            label = pool_labels.set(pool, body.display_name)
        else:
            response = member.client.request(
                "PATCH", f"/pools/{pool}", json={"display_name": body.display_name}
            )
            response.raise_for_status()
            label = response.json()["display_name"]
        return PoolOut.from_info(info, name).model_copy(update={"display_name": label})

    @api.post("/nodes/{name}/pools", response_model=PoolOut, status_code=status.HTTP_201_CREATED)
    def create_pool(name: str, body: PoolCreate) -> PoolOut:
        cluster.require_quorum()
        member = cluster.member(name)
        return PoolOut.from_info(member.driver.create_pool(body.to_spec()), member.name)

    @api.post("/nodes/{name}/pools/{pool}/cache", response_model=PoolOut)
    def pool_cache(name: str, pool: str, body: PoolCacheIn) -> PoolOut:
        """A hybrid pool's SSD cache: add, remove (flushes dirty blocks first) or mode."""
        cluster.require_quorum()
        member = cluster.member(name)
        info = backups.run_task(
            "pool-cache", f"{body.action} {body.mode if body.action != 'remove' else ''}".strip(),
            pool, member.name, f"pool:{pool}",
            lambda: member.driver.pool_cache(pool, body.action, body.devices, body.mode,
                                             body.size_gb))  # fmt: skip
        return PoolOut.from_info(info, member.name)

    @api.delete("/nodes/{name}/pools/{pool}", status_code=status.HTTP_204_NO_CONTENT)
    def delete_pool(name: str, pool: str) -> None:
        cluster.require_quorum()
        cluster.member(name).driver.delete_pool(pool)

    # Datastore browser: the files of a folder, thin-disk or NFS pool, with folders
    # (such as "iso") that uploads go into.

    def pool_root(name: str, pool: str) -> str:
        member = cluster.member(name)
        driver = member.driver
        root = driver.pool_path(pool)
        if root is None and not member.local:
            info = next((p for p in driver.list_pools() if p.name == pool), None)
            if info is not None:
                identity, scope = storage_identity(name, info)
                if scope == "shared":
                    for local in cluster.compute_members():
                        if not local.local:
                            continue
                        for attachment in local.driver.list_pools():
                            if attachment.active and storage_identity(local.name, attachment) == (
                                identity,
                                scope,
                            ):
                                root = local.driver.pool_path(attachment.name)
                                if root is not None:
                                    return root
        if root is None:
            kind = next((p.type for p in driver.list_pools() if p.name == pool), None)
            if kind is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, f"no pool {pool!r} on {name}")
            if kind in ("lvm", "iscsi"):
                raise ValueError("an LVM pool holds VM disks only; it has no files or folders")
            raise ValueError("files of this pool can be browsed only on the node holding it")
        return root

    def pool_call(fn, *args):
        try:
            return fn(*args)
        except LookupError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from None

    @api.get("/nodes/{name}/pools/{pool}/files", response_model=list[PoolFileOut])
    def pool_files(name: str, pool: str, path: str = "") -> list[PoolFileOut]:
        entries = pool_call(datastore.listing, pool_root(name, pool), path)
        return [PoolFileOut(**asdict(e)) for e in entries]

    @api.post("/nodes/{name}/pools/{pool}/folders", status_code=status.HTTP_201_CREATED)
    def pool_folder(name: str, pool: str, body: FolderIn) -> dict:
        datastore.make_folder(pool_root(name, pool), body.path)
        return {"path": str(datastore.clean(body.path))}

    @api.put("/nodes/{name}/pools/{pool}/files", response_model=PoolFileOut)
    async def pool_upload(name: str, pool: str, path: str, request: Request) -> PoolFileOut:
        root = pool_root(name, pool)
        target = pool_call(datastore.upload_target, root, path)
        size = await receive_file(request, target)
        rel = str(target.relative_to(Path(root).resolve()))
        return PoolFileOut(name=target.name, path=rel, dir=False, size_bytes=size, modified=0)

    @api.delete("/nodes/{name}/pools/{pool}/files", status_code=status.HTTP_204_NO_CONTENT)
    def pool_delete(name: str, pool: str, path: str) -> None:
        in_use = {vm.spec.iso for _, vm in cluster.all_vms() if vm.spec.iso}
        pool_call(datastore.remove, pool_root(name, pool), path, in_use)

    # VMs: reads work without quorum so operators can see what is going on;
    # anything that changes state needs a majority of nodes.

    @api.get("/virtual-storage")
    def virtual_storage() -> dict:
        from ..hypervisor.distributed import CONFIG

        runtime = storage_controller.status()

        def probe_member(member):
            try:
                if member.local:
                    probe = software_status(
                        str(member.role),
                        controller=not runtime["created"]
                        or runtime.get("controller_node") == member.name,
                    )
                else:
                    response = member.client.request("GET", "/virtual-storage/readiness")
                    response.raise_for_status()
                    probe = response.json()
            except Exception as exc:
                probe = {"module_available": False, "resources": [], "error": str(exc)}
            return {
                "name": member.name,
                "display_name": member.display_name,
                "role": str(member.role),
                "healthy": cluster.is_healthy(member),
                **probe,
            }

        nodes = read_members(cluster.members(), probe_member)
        plan = None
        if virtual_storage_path.exists():
            plan = VirtualStoragePlan.model_validate_json(virtual_storage_path.read_text())
        resource = runtime["resource"]
        active = bool(resource and resource.get("status", {}).get("service") == "Started")
        phase = "planned" if plan else "unconfigured"
        if runtime["created"]:
            phase = "ready" if active and resource["status"].get("state") == "OK" else "degraded"
            syncing = any(
                str(peer.get("replication-state", "")).startswith("Sync")
                for node in nodes
                for r in node.get("resources", [])
                if r.get("name") == runtime["created"]["spec"]["name"]
                for connection in r.get("connections", [])
                for peer in connection.get("peer_devices", [])
            )
            if active and syncing:
                phase = "syncing"
        job = runtime["job"]
        if job and job["state"] in ("queued", "running"):
            phase = {"cache-mode": "changing-cache", "software": "preparing"}.get(
                job["kind"], "creating"
            )
        # A saved plan alone is never evidence of replicated storage being online.
        return {
            "nodes": nodes,
            "plan": plan.model_dump() if plan else None,
            "phase": phase,
            "active": active,
            "activation_supported": True,
            "cache": storage_controller.cache(),
            "distributed_default": bool(
                runtime.get("scaleout", {}).get("nodes") or CONFIG.exists()
            ),
            "capacity": storage_controller.capacity_status(
                runtime["created"], runtime.get("scaleout")
            ),
            **runtime,
        }

    @api.get("/virtual-storage/jobs")
    def virtual_storage_jobs() -> list[dict]:
        from ..storage_cluster import remote

        runtime = storage_controller.status()
        owner = runtime.get("controller_node")
        if owner and not cluster.member(owner).local:
            return (
                remote(cluster.member(owner), "GET", "/virtual-storage/manager-jobs")
                + transfer_jobs.history()
            )
        return storage_controller.jobs.history() + transfer_jobs.history()

    @api.get("/virtual-storage/inventory")
    def virtual_storage_inventory() -> dict:
        return {"nodes": list(inventories(cluster).values())}

    @api.post("/virtual-storage/software", status_code=status.HTTP_202_ACCEPTED)
    def virtual_storage_prepare() -> dict:
        return storage_controller.prepare()

    @api.post("/virtual-storage/review")
    def virtual_storage_review(body: StorageCreateSpec) -> dict:
        return storage_controller.review(body)

    @api.post("/virtual-storage/create", status_code=status.HTTP_202_ACCEPTED)
    def virtual_storage_create(body: StorageCreateConfirm) -> dict:
        return storage_controller.create(body.token, body.confirm_name, body.confirm_wipe)

    @api.post("/virtual-storage/nodes", status_code=status.HTTP_202_ACCEPTED)
    def virtual_storage_add_node(body: AddNodeIn) -> dict:
        selection = body.selection
        return storage_controller.add_storage_node(
            selection.node,
            selection.data,
            selection.cache,
            fingerprint=selection.fingerprint,
            confirm_wipe=body.confirm_wipe,
            wipe_confirm_text=body.wipe_confirm_text,
        )

    @api.put("/virtual-storage/replication", status_code=status.HTTP_202_ACCEPTED)
    def virtual_storage_replication(body: RFIn) -> dict:
        return storage_controller.set_replication(body.replicas)

    @api.post("/virtual-storage/cache", status_code=status.HTTP_202_ACCEPTED)
    def virtual_storage_cache(body: CacheModeIn) -> dict:
        return storage_controller.change_cache(body)

    @api.put("/virtual-storage/plan")
    def virtual_storage_plan(body: VirtualStoragePlan) -> dict:
        cluster.require_quorum()
        from ..cluster.topology import NodeRole

        for node in body.nodes:
            if cluster.member(node.name).role != NodeRole.COMPUTE:
                raise InvalidState(f"{node.name} is not a compute node")
        arbiter = next((m for m in cluster.members() if m.name == body.arbiter_name), None)
        if not arbiter or arbiter.role != NodeRole.WITNESS or not cluster.is_healthy(arbiter):
            raise InvalidState("add an online Arbiter witness to the cluster first")
        for member, vm in cluster.all_vms():
            if member.name in {n.name for n in body.nodes}:
                if any(d.pool == body.name for d in vm.spec.disks):
                    raise InvalidState(
                        f"{vm.spec.name} still uses {body.name}; move its disks first"
                    )
        save_plan(body, virtual_storage_path)
        return {"phase": "planned", "active": False, "configuration": body.drbd_config()}

    @api.get("/virtual-storage/configuration", response_class=Response)
    def virtual_storage_configuration() -> Response:
        if not virtual_storage_path.exists():
            raise HTTPException(404, "save a Virtual Storage plan first")
        plan = VirtualStoragePlan.model_validate_json(virtual_storage_path.read_text())
        return Response(
            plan.drbd_config(),
            media_type="text/plain",
            headers={"Content-Disposition": f'attachment; filename="{plan.name}.res"'},
        )

    @api.get("/vms", response_model=list[VMOut])
    def list_vms() -> list[VMOut]:
        return [VMOut.from_info(vm, member.name) for member, vm in cluster.all_vms()]

    @api.post("/vms", response_model=VMOut, status_code=status.HTTP_201_CREATED)
    def create_vm(body: VMCreate, request: Request) -> VMOut:
        cluster.require_quorum()
        if body.hostdevs:
            check_hostdev_permission(request)
            if not body.node:
                raise ValueError("Select a node before attaching GPU or PCI devices")
        for _, vm in cluster.all_vms():
            if vm.spec.name == body.name:
                where = " (in the recycle bin)" if vm.spec.recycled else ""
                raise VMExists(f"VM named {body.name!r} already exists in the cluster{where}")
        member = cluster.member(body.node) if body.node else cluster.pick_node(body.memory_mb)
        if body.driver_iso is None and "windows" in body.os_type.lower():
            if Path(GUEST_TOOLS_ISO).is_file():
                body.driver_iso = GUEST_TOOLS_ISO
        if body.distributed_disks or any(d.pool == "virtualstorage" for d in body.disks):
            runtime = storage_controller.status()
            catalog = runtime.get("scaleout", storage_controller._catalog())
            if "distributed_disks" not in body.model_fields_set:
                from ..hypervisor.distributed import CONFIG

                body.distributed_disks = bool(catalog.get("nodes") or CONFIG.exists())
            if body.distributed_disks:
                body.distributed_rf = catalog["replicas"]
        return VMOut.from_info(member.driver.create_vm(body.to_spec()), member.name)

    # Inventory: what the guests report about themselves (qemu-guest-agent).

    @api.get("/vms/guests", response_model=list[GuestOut])
    def vm_guests() -> list[GuestOut]:
        result = []
        for member in cluster.compute_members():
            try:
                guests = member.driver.list_guest_info()
            except NodeUnavailable as exc:
                member.last_error = str(exc)
                continue
            result.extend(GuestOut(uuid=uuid, **guest_to_json(g)) for uuid, g in guests.items())
        return result

    # Live load of running VMs, for the CPU and memory columns of the VM list.

    @api.get("/vms/stats", response_model=list[VMStatsOut])
    def vm_stats() -> list[VMStatsOut]:
        result = []
        for member in cluster.compute_members():
            try:
                stats = member.driver.list_vm_stats()
            except NodeUnavailable as exc:
                member.last_error = str(exc)
                continue
            result.extend(VMStatsOut(uuid=uuid, **asdict(s)) for uuid, s in stats.items())
        return result

    # VM groups: the folder tree beside the VM list.

    def groups_out() -> VMGroupsOut:
        return VMGroupsOut(
            groups=[VMGroupOut(**asdict(g)) for g in groups.groups()], members=groups.members()
        )

    @api.get("/vm-groups", response_model=VMGroupsOut)
    def list_groups() -> VMGroupsOut:
        return groups_out()

    @api.post("/vm-groups", response_model=VMGroupOut, status_code=status.HTTP_201_CREATED)
    def create_group(body: VMGroupIn) -> VMGroupOut:
        return VMGroupOut(**asdict(groups.create(body.name, body.parent, body.description)))

    @api.put("/vm-groups/members", response_model=VMGroupsOut)
    def move_to_group(body: GroupMembersIn) -> VMGroupsOut:
        known = {vm.uuid for _, vm in cluster.all_vms()}
        missing = [u for u in body.vms if u not in known]
        if missing:
            raise VMNotFound(missing[0])
        groups.assign(body.vms, body.group)
        return groups_out()

    @api.patch("/vm-groups/{group_id}", response_model=VMGroupOut)
    def update_group(group_id: str, body: VMGroupUpdate) -> VMGroupOut:
        return VMGroupOut(
            **asdict(groups.update(group_id, body.name, body.parent, body.description))
        )

    @api.delete("/vm-groups/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
    def delete_group(group_id: str) -> None:
        groups.delete(group_id)

    @api.get("/vms/{uuid}/guest", response_model=GuestOut)
    def vm_guest(uuid: str) -> GuestOut:
        member, _ = cluster.find_vm(uuid)
        return GuestOut(uuid=uuid, **guest_to_json(member.driver.guest_info(uuid)))

    @api.get("/vms/{uuid}", response_model=VMOut)
    def get_vm(uuid: str) -> VMOut:
        member, vm = cluster.find_vm(uuid)
        return VMOut.from_info(vm, member.name)

    @api.post("/vms/{uuid}/cdrom", response_model=VMOut)
    def insert_cdrom(uuid: str, body: CdromRequest) -> VMOut:
        cluster.require_quorum()
        member, _ = cluster.find_vm(uuid)
        return VMOut.from_info(member.driver.insert_cdrom(uuid, body.iso), member.name)

    @api.patch("/vms/{uuid}", response_model=VMOut)
    def update_vm(uuid: str, body: VMEditIn, request: Request) -> VMOut:
        """Change CPU, memory, disks, NICs, boot order and options."""
        cluster.require_quorum()
        member, _ = cluster.find_vm(uuid)
        if body.hostdevs is not None:
            check_hostdev_permission(request)
        if body.disks and any(d.index is None and d.pool == "virtualstorage" for d in body.disks):
            from ..hypervisor.distributed import CONFIG

            runtime = storage_controller.status()
            catalog = runtime.get("scaleout", storage_controller._catalog())
            for disk in body.disks:
                if disk.index is None and disk.pool == "virtualstorage":
                    if disk.distributed is None:
                        disk.distributed = bool(catalog.get("nodes") or CONFIG.exists())
                    disk.distributed_rf = catalog["replicas"]
        edit = body.to_edit()
        if edit.nics:
            # A NIC on a switch this node lacks fails deep in libvirt; say so plainly.
            here = {n.name for n in member.driver.list_networks()}
            elsewhere = {
                n.name
                for m in cluster.compute_members()
                if m.name != member.name
                for n in m.driver.list_networks()
            }
            # Only switches another node has: this node is the one missing them.
            missing = sorted(({n.network for n in edit.nics} - here) & elsewhere)
            if missing:
                raise InvalidState(
                    f"network {', '.join(missing)} is not on {member.name}: "
                    "add it to all nodes in Virtual switches first"
                )
        return VMOut.from_info(member.driver.update_vm(uuid, edit), member.name)

    from ..storage_jobs import StorageJobs

    transfer_jobs = StorageJobs(virtual_storage_path.with_name("disk-transfer-jobs"))

    def cleanup_expired_transfers():
        from ..hypervisor.storage_transfer import RETENTION

        for member, vm in cluster.all_vms():
            state = member.driver.distributed_transfer_status(vm.uuid)
            expired = state.get("state") == "done" and time.time() - state["completed"] >= RETENTION
            pending = state.get("state") == "cleaned" and not state.get("cleanup_complete")
            if expired or pending:
                distributed_storage_transfer(vm.uuid, "cleanup")
                break  # serialize with all other transfer jobs

    @api.get("/vms/{uuid}/distributed-storage")
    def distributed_storage_status(uuid: str) -> dict:
        member, _ = cluster.find_vm(uuid)
        return member.driver.distributed_transfer_status(uuid)

    def start_distributed_transfers(uuids: list[str], action: str) -> dict:
        if action not in ("move", "rollback", "cleanup"):
            raise ValueError("Unknown storage transfer action")
        if not uuids or len(uuids) != len(set(uuids)) or len(uuids) > 100:
            raise ValueError("Select 1 to 100 distinct VMs")
        cluster.require_quorum()
        selected = [cluster.find_vm(uuid) for uuid in uuids]
        for uuid, (member, vm) in zip(uuids, selected, strict=True):
            if any(
                j.vm == vm.spec.name and j.state in ("queued", "running") for j in backups.jobs()
            ):
                raise InvalidState(
                    "VM has an unfinished backup or task; wait before transferring disks"
                )
            if any(j.uuid == uuid and j.state in ("queued", "running") for j in migrations.jobs()):
                raise InvalidState("VM has an unfinished host migration")
            if member.driver.list_snapshots(uuid):
                raise InvalidState(
                    f"{vm.spec.name}: VM has snapshots; remove snapshots before transferring disks"
                )
        catalog = storage_controller.status().get("scaleout") or storage_controller._catalog()
        rf = catalog["replicas"]

        def work(update):
            result = {}
            for index, (uuid, (member, vm)) in enumerate(zip(uuids, selected, strict=True)):

                def perform(uuid=uuid, member=member):
                    cluster.require_quorum()
                    if ha is not None and action != "cleanup":
                        ha.storage_transfer(uuid, True)
                    try:
                        state = member.driver.distributed_transfer(uuid, action, rf)
                    except Exception:
                        state = member.driver.distributed_transfer_status(uuid).get("state")
                        if ha is not None and state in (None, "done", "rolled-back", "cleaned"):
                            ha.storage_transfer(uuid, False)
                        raise
                    if ha is not None and action != "cleanup":
                        ha.storage_transfer(uuid, False)
                    return state

                def progress(uuid=uuid, member=member, name=vm.spec.name, index=index):
                    now = member.driver.disk_move_progress(uuid)
                    percent = (index + (now.get("percent") or 0) / 100) * 100 / len(uuids)
                    update(f"{name}: {now.get('step', 'Preparing')}", percent)
                    return now

                update(f"{vm.spec.name}: Preparing", index * 100 / len(uuids))
                state = backups.run_task(
                    "distributed-" + action,
                    "distributed storage",
                    vm.spec.name,
                    member.name,
                    uuid,
                    perform,
                    progress=progress,
                )
                result[uuid] = state.get("state")
            update("Completed", 100)
            return result

        return transfer_jobs.start(
            "distributed-" + action,
            {"uuids": uuids, "vm": ", ".join(vm.spec.name for _, vm in selected)},
            work,
        )

    @api.post("/vms/{uuid}/distributed-storage/{action}", status_code=202)
    def distributed_storage_transfer(uuid: str, action: str) -> dict:
        return start_distributed_transfers([uuid], action)

    @api.post("/virtual-storage/move-to-distributed", status_code=202)
    def bulk_distributed_storage(uuids: list[str]) -> dict:
        return start_distributed_transfers(uuids, "move")

    @api.post("/vms/{uuid}/move-disks", response_model=VMOut)
    def move_disks(uuid: str, body: DiskMovesIn) -> VMOut:
        """Disks to other pools on the VM's node (running or not), as a task with %."""
        cluster.require_quorum()
        member, vm = cluster.find_vm(uuid)
        moves = body.as_dict()
        detail = ", ".join(f"disk {i + 1} → {p}" for i, p in moves.items())
        driver = member.driver
        info = backups.run_task("move-disks", detail, vm.spec.name, member.name, uuid,
                                lambda: driver.move_disks(uuid, moves),
                                progress=lambda: driver.disk_move_progress(uuid))  # fmt: skip
        return VMOut.from_info(info, member.name)

    @api.post("/vms/{uuid}/to-virtio", response_model=VMOut)
    def switch_to_virtio(uuid: str) -> VMOut:
        """SATA disks of a Windows VM onto VirtIO, after its guest tools are installed."""
        cluster.require_quorum()
        member, vm = cluster.find_vm(uuid)
        info = backups.run_task("to-virtio", "disks", vm.spec.name, member.name, uuid,
                                lambda: member.driver.switch_to_virtio(uuid))  # fmt: skip
        return VMOut.from_info(info, member.name)

    @api.post("/vms/{uuid}/sysprep", status_code=status.HTTP_202_ACCEPTED)
    def sysprep_vm(uuid: str) -> dict:
        """Generalize a running Windows VM (new SID per copy); it shuts down when done."""
        cluster.require_quorum()
        member, vm = cluster.find_vm(uuid)
        if "windows" not in vm.spec.os_type.lower():
            raise InvalidState("sysprep is for Windows VMs")
        backups.run_task("sysprep", "generalize", vm.spec.name, member.name, uuid,
                         lambda: member.driver.sysprep_vm(uuid))  # fmt: skip
        return {"vm": vm.spec.name, "state": "generalizing"}

    @api.post("/vms/{uuid}/rename", response_model=VMOut)
    def rename_vm(uuid: str, body: RenameIn) -> VMOut:
        """A new name for a stopped VM; backup policies follow it."""
        cluster.require_quorum()
        member, vm = cluster.find_vm(uuid)
        old = vm.spec.name
        if body.name != old:
            for _, other in cluster.all_vms():
                if other.spec.name == body.name:
                    raise VMExists(f"VM named {body.name!r} already exists in the cluster")
        info = backups.run_task(
            "rename",
            f"{old} → {body.name}",
            old,
            member.name,
            uuid,
            lambda: member.driver.rename_vm(uuid, body.name),
        )
        backups.rename_vm(old, body.name)
        return VMOut.from_info(info, member.name)

    @api.post("/vms/{uuid}/guest-tools", response_model=VMOut)
    def insert_guest_tools(uuid: str) -> VMOut:
        """The guest tools CD (virtio drivers and guest agent) in the VM's drive."""
        cluster.require_quorum()
        member, _ = cluster.find_vm(uuid)
        try:
            return VMOut.from_info(member.driver.insert_cdrom(uuid, GUEST_TOOLS_ISO), member.name)
        except ValueError as exc:
            if "is not on node" not in str(exc):
                raise
            raise InvalidState(
                f"the guest tools CD is missing on {member.name}: run the upgrade from the "
                "ibHiCS ISO on that node again, which puts it in place"
            ) from None

    @api.post("/vms/{uuid}/start", response_model=VMOut)
    def start_vm(uuid: str) -> VMOut:
        cluster.require_quorum()
        member, _ = cluster.find_vm(uuid)
        cluster.require_in_service(member)
        vm = member.driver.start_vm(uuid)
        notifications.event("vm.started", f"VM started: {vm.spec.name}", f"vm:{uuid}:start")
        return VMOut.from_info(vm, member.name)

    @api.post("/vms/{uuid}/stop", response_model=VMOut)
    def stop_vm(uuid: str, body: StopRequest | None = None) -> VMOut:
        cluster.require_quorum()
        member, _ = cluster.find_vm(uuid)
        vm = member.driver.stop_vm(uuid, force=bool(body and body.force))
        notifications.event("vm.stopped", f"VM stopped: {vm.spec.name}", f"vm:{uuid}:stop")
        return VMOut.from_info(vm, member.name)

    @api.post("/vms/{uuid}/restart", response_model=VMOut)
    def restart_vm(uuid: str, body: StopRequest | None = None) -> VMOut:
        cluster.require_quorum()
        member, vm = cluster.find_vm(uuid)
        force = bool(body and body.force)
        if vm.restart_needed:  # power off and on to apply the changes: a task, it takes a while
            cluster.require_in_service(member)
            vm = backups.run_task("restart", "apply changes", vm.spec.name, member.name, uuid,
                                  lambda: member.driver.restart_vm(uuid, force=force))  # fmt: skip
        else:
            vm = member.driver.restart_vm(uuid, force=force)
        return VMOut.from_info(vm, member.name)

    @api.delete("/vms/{uuid}", status_code=status.HTTP_204_NO_CONTENT)
    def delete_vm(uuid: str, permanent: bool = False) -> None:
        """Into the recycle bin when it is on, unless `permanent`; for good otherwise."""
        cluster.require_quorum()
        _, vm = cluster.find_vm(uuid)
        if deploys.busy(uuid):
            raise InvalidState(f"a VM is being deployed from {vm.spec.name!r}; wait for it")
        recycle.delete(uuid, permanent)

    # Recycle bin: deleted VMs, kept for `recycle_days`.

    def recycled_out(node: str, vm: VMInfo) -> RecycledOut:
        expires = recycle.expires(vm)
        return RecycledOut(
            vm=VMOut.from_info(vm, node),
            expires=expires.isoformat(timespec="seconds") if expires else None,
        )

    @api.get("/recycle-bin", response_model=RecycleBinOut)
    def recycle_bin() -> RecycleBinOut:
        return RecycleBinOut(
            days=recycle.days, vms=[recycled_out(n, vm) for n, vm in recycle.contents()]
        )

    @api.post("/recycle-bin/{uuid}/restore", response_model=VMOut)
    def restore_vm(uuid: str) -> VMOut:
        vm = recycle.restore(uuid)
        member, _ = cluster.find_vm(uuid)
        return VMOut.from_info(vm, member.name)

    @api.delete("/recycle-bin/{uuid}", status_code=status.HTTP_204_NO_CONTENT)
    def purge_vm(uuid: str) -> None:
        _, vm = cluster.find_vm(uuid)
        if not vm.spec.recycled:
            raise InvalidState(f"{vm.spec.name} is not in the recycle bin")
        recycle.delete(uuid, permanent=True)

    # Snapshots: go back to how a VM was before a change.

    @api.get("/snapshots", response_model=list[VMSnapshotOut])
    def all_snapshots() -> list[VMSnapshotOut]:
        """Every VM's snapshots, for the Backup page."""
        out = []
        for member in cluster.compute_members():
            try:
                vms = member.driver.list_vms()
            except NodeUnavailable:
                continue
            for vm in vms:
                if vm.spec.template or not vm.spec.disks:
                    continue
                try:
                    snaps = member.driver.list_snapshots(vm.uuid)
                except Exception:
                    continue
                pools = sorted({d.pool for d in vm.spec.disks if d.pool})
                out += [
                    VMSnapshotOut(
                        **asdict(s),
                        vm_uuid=vm.uuid,
                        vm_name=vm.spec.name,
                        node=member.name,
                        stored_in=", ".join(pools),
                    )
                    for s in snaps
                ]
        return out

    @api.get("/vms/{uuid}/snapshots", response_model=list[SnapshotOut])
    def list_snapshots(uuid: str) -> list[SnapshotOut]:
        member, _ = cluster.find_vm(uuid)
        return [SnapshotOut(**asdict(s)) for s in member.driver.list_snapshots(uuid)]

    @api.post(
        "/vms/{uuid}/snapshots", response_model=SnapshotOut, status_code=status.HTTP_201_CREATED
    )
    def create_snapshot(uuid: str, body: SnapshotIn) -> SnapshotOut:
        cluster.require_quorum()
        member, vm = cluster.find_vm(uuid)
        snap = backups.run_task(
            "snapshot",
            body.name,
            vm.spec.name,
            member.name,
            uuid,
            lambda: member.driver.create_snapshot(uuid, body.name, body.description, body.restart),
        )
        return SnapshotOut(**asdict(snap))

    @api.post("/vms/{uuid}/snapshots/{name}/revert", response_model=VMOut)
    def revert_snapshot(uuid: str, name: str) -> VMOut:
        cluster.require_quorum()
        member, vm = cluster.find_vm(uuid)
        info = backups.run_task(
            "snapshot-restore",
            name,
            vm.spec.name,
            member.name,
            uuid,
            lambda: member.driver.revert_snapshot(uuid, name),
        )
        return VMOut.from_info(info, member.name)

    @api.delete("/vms/{uuid}/snapshots/{name}", status_code=status.HTTP_204_NO_CONTENT)
    def delete_snapshot(uuid: str, name: str) -> None:
        cluster.require_quorum()
        member, vm = cluster.find_vm(uuid)
        backups.run_task(
            "snapshot-delete",
            name,
            vm.spec.name,
            member.name,
            uuid,
            lambda: member.driver.delete_snapshot(uuid, name),
        )

    # Templates: convert a stopped VM, and deploy new VMs from it (VMware-style).

    @api.post("/vms/{uuid}/template", response_model=VMOut)
    def set_template(uuid: str, body: TemplateRequest) -> VMOut:
        cluster.require_quorum()
        member, vm = cluster.find_vm(uuid)
        if deploys.busy(uuid):
            raise InvalidState(f"a VM is being deployed from {vm.spec.name!r}; wait for it")
        if body.pool is not None:
            if not body.template:
                raise InvalidState("choose storage when converting to a template")
            if vm.state != VMState.STOPPED:
                raise InvalidState("shut the VM down before converting it to a template")
            if not any(p.name == body.pool and p.active for p in member.driver.list_pools()):
                raise InvalidState(f"no active pool named {body.pool!r} on {member.name}")
            moves = {i: body.pool for i, d in enumerate(vm.spec.disks) if d.pool != body.pool}
            if moves:
                backups.run_task(
                    "move-disks",
                    f"template storage → {body.pool}",
                    vm.spec.name,
                    member.name,
                    uuid,
                    lambda: member.driver.move_disks(uuid, moves),
                    progress=lambda: member.driver.disk_move_progress(uuid),
                )
        return VMOut.from_info(member.driver.set_template(uuid, body.template), member.name)

    @api.post("/vms/{uuid}/clone", response_model=DeployOut, status_code=status.HTTP_202_ACCEPTED)
    def clone_vm(uuid: str, body: CloneIn) -> DeployOut:
        """Deploy a VM from a template, or clone a stopped VM. Runs as a task."""
        try:
            job = deploys.start(uuid, body.to_clone(), body.power_on, body.node)
        except DeployPlacementError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return DeployOut(**asdict(job))

    @api.get("/deploys", response_model=list[DeployOut])
    def list_deploys() -> list[DeployOut]:
        return [DeployOut(**asdict(j)) for j in deploys.jobs()]

    # Live migration. Moving a VM changes where it runs, so it needs quorum like any change.

    @api.post(
        "/vms/{uuid}/migrate", response_model=MigrationOut, status_code=status.HTTP_202_ACCEPTED
    )
    def migrate_vm(uuid: str, body: MigrateRequest | None = None) -> MigrationOut:
        body = body or MigrateRequest()
        pools = {d.index: d.pool for d in body.disks} if body.disks else None
        job = migrations.start(uuid, body.node, body.copy_storage, body.bandwidth_mib, pools)
        return MigrationOut(**job.__dict__)

    @api.get("/migrations", response_model=list[MigrationOut])
    def list_migrations() -> list[MigrationOut]:
        return [MigrationOut(**job.__dict__) for job in migrations.jobs()]

    @api.post("/nodes/{name}/maintenance")
    def node_maintenance(name: str, body: MaintenanceIn) -> dict:
        """Enter maintenance: no new VMs land here; with evacuate, running VMs move away
        (stopped ones too). Exit: back in service."""
        cluster.require_quorum()
        member = cluster.set_maintenance(name, body.on)
        jobs = migrations.evacuate(name) if body.on and body.evacuate else []
        return {
            "node": member.name,
            "maintenance": member.maintenance,
            "moves": [MigrationOut(**j.__dict__).model_dump() for j in jobs],
        }

    @api.post(
        "/nodes/{name}/evacuate",
        response_model=list[MigrationOut],
        status_code=status.HTTP_202_ACCEPTED,
    )
    def evacuate_node(name: str) -> list[MigrationOut]:
        return [MigrationOut(**job.__dict__) for job in migrations.evacuate(name)]

    # ibHiCS Migrate: bring VMs over from VMware, OVA exports and disk images.

    @api.get("/migrate/sources", response_model=list[SourceOut])
    def list_sources() -> list[SourceOut]:
        return [SourceOut(name=s.name, type=s.type, settings=s.masked()) for s in imports.sources()]

    @api.post("/migrate/sources", response_model=SourceOut, status_code=status.HTTP_201_CREATED)
    def add_source(body: SourceIn) -> SourceOut:
        cluster.require_quorum()
        source = imports.add_source(body.to_source())
        return SourceOut(name=source.name, type=source.type, settings=source.masked())

    @app.exception_handler(RequestValidationError)
    async def source_test_validation(request: Request, exc: RequestValidationError):
        from .fixes import explain

        if request.url.path.startswith(f"{API}/migrate/sources/") and request.url.path.endswith(
            "/test"
        ):
            # Pydantic's default errors include the rejected password or entire input body.
            return JSONResponse(
                status_code=422,
                content={
                    "detail": "Invalid source test input",
                    "help": explain("Invalid source test input", 422),
                },
            )
        if request.url.path.startswith(
            (f"{API}/auth/", f"{API}/users", f"{API}/settings", f"{API}/share-users")
        ):
            return JSONResponse(
                status_code=422,
                content={
                    "detail": "Invalid request fields",
                    "help": explain("Invalid request fields", 422),
                },
            )
        return await validation_error(request, exc)

    @api.post("/migrate/sources/test", response_model=SourceTestOut)
    def test_unsaved_source(body: SourceIn) -> dict:
        return imports.test_source(body.to_source())

    @api.post("/migrate/sources/{name}/test", response_model=SourceTestOut)
    def test_saved_source(name: str) -> dict:
        return imports.test_source(name)

    @api.delete("/migrate/sources/{name}", status_code=status.HTTP_204_NO_CONTENT)
    def remove_source(name: str) -> None:
        cluster.require_quorum()
        imports.remove_source(name)

    # ISO library: install media for new VMs and the CD/DVD drive, kept on the manager.

    @api.get("/isos", response_model=list[IsoOut])
    def list_isos() -> list[IsoOut]:
        files = sorted(iso_dir.iterdir()) if iso_dir.is_dir() else []
        local_node = next((m.name for m in cluster.compute_members() if m.local), "")
        isos = [
            IsoOut(name=p.name, path=str(p), size_bytes=p.stat().st_size, node=local_node)
            for p in files
            if p.is_file() and not p.name.startswith(".") and p.suffix.lower() == ".iso"
        ]
        # .iso files kept in storage pools (for example SSD01/iso) on this node.
        for member in cluster.compute_members():
            try:
                pools = member.driver.list_pools()
            except NodeUnavailable:
                continue
            for pool in pools:
                try:
                    root = member.driver.pool_path(pool.name)
                except Exception:  # a pool that went away: just skip it
                    continue
                if not root:
                    continue
                for p in datastore.find_isos(root):
                    rel = p.relative_to(root)
                    isos.append(
                        IsoOut(
                            name=p.name,
                            path=str(p),
                            size_bytes=p.stat().st_size,
                            pool=pool.name,
                            node=member.name,
                            storage_id=storage_identity(member.name, pool)[0],
                            folder=str(rel.parent) if rel.parent.parts else "",
                        )
                    )
        tools = Path(GUEST_TOOLS_ISO)
        if tools.is_file():
            isos.append(
                IsoOut(name="ibHiCS guest tools", path=str(tools), size_bytes=tools.stat().st_size)
            )
        return isos

    # Keep the upload response compatible; GET /isos supplies owner/storage metadata.
    @api.put(
        "/isos/{filename}", response_model=IsoOut, response_model_exclude={"node", "storage_id"}
    )
    async def upload_iso(filename: str, request: Request) -> IsoOut:
        target = iso_path(iso_dir, filename)
        size = await receive_file(request, target)
        return IsoOut(name=target.name, path=str(target), size_bytes=size)

    @api.delete("/isos/{filename}", status_code=status.HTTP_204_NO_CONTENT)
    def delete_iso(filename: str) -> None:
        target = iso_path(iso_dir, filename)
        if not target.is_file():
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"no ISO named {filename!r}")
        in_use = [vm.spec.name for _, vm in cluster.all_vms() if vm.spec.iso == str(target)]
        if in_use:
            names = ", ".join(in_use)
            raise ValueError(f"{filename} is in the CD/DVD drive of {names}; eject it first")
        target.unlink()

    # Files uploaded from the browser (OVA, VMDK, VHD/VHDX, QCOW2, raw): for VMs from any
    # platform that can export them. They appear under the built-in "uploads" source.

    @api.get("/migrate/uploads", response_model=list[UploadOut])
    def list_uploads() -> list[UploadOut]:
        folder = imports.upload_dir
        files = sorted(folder.iterdir()) if folder.is_dir() else []
        return [
            UploadOut(name=p.name, size_bytes=p.stat().st_size)
            for p in files
            if p.is_file() and not p.name.startswith(".")
        ]

    @api.put("/migrate/uploads/{filename}", response_model=UploadOut)
    async def upload(filename: str, request: Request) -> UploadOut:
        target = upload_path(imports.upload_dir, filename)
        length = request.headers.get("content-length", "")
        imports.require_data_storage(
            target.parent, required_bytes=int(length) if length.isdecimal() else 0
        )
        size = await receive_file(request, target, storage_guard=imports.require_data_storage)
        return UploadOut(name=target.name, size_bytes=size)

    @api.delete("/migrate/uploads/{filename}", status_code=status.HTTP_204_NO_CONTENT)
    def delete_upload(filename: str) -> None:
        target = upload_path(imports.upload_dir, filename)
        if not target.is_file():
            raise SourceNotFound(f"uploads: no file {filename!r}")
        target.unlink()

    @api.get("/migrate/sources/{name}/vms", response_model=list[SourceVMOut])
    def source_vms(name: str) -> list[SourceVMOut]:
        return [
            SourceVMOut(**vm.to_dict(), staged_nodes=imports.staged_nodes(name, vm))
            for vm in imports.source_vms(name)
        ]

    @api.post("/migrate/jobs", response_model=ImportJobOut, status_code=status.HTTP_202_ACCEPTED)
    def start_import(body: ImportRequest) -> ImportJobOut:
        job = imports.start(
            body.source,
            body.vm,
            body.name,
            body.node,
            body.pool,
            body.network,
            body.vcpus,
            body.memory_mb,
            body.start,
            clear_hibernation=body.clear_hibernation,
            optimize_drivers=body.optimize_drivers,
            disks=[d.model_dump() for d in body.disks] if body.disks is not None else None,
            nics=[n.model_dump() for n in body.nics] if body.nics is not None else None,
            cpu_sockets=body.cpu_sockets,
            cpu_cores=body.cpu_cores,
        )
        return ImportJobOut(**job.__dict__)

    @api.post("/migrate/jobs/{job_id}/cancel", response_model=ImportJobOut)
    def cancel_import(job_id: str) -> ImportJobOut:
        try:
            return ImportJobOut(**imports.cancel(job_id).__dict__)
        except KeyError:
            raise HTTPException(status_code=404, detail="no such import") from None

    @api.post("/migrations/{job_id}/cancel")
    def cancel_migration(job_id: str) -> dict:
        try:
            job = migrations.cancel(job_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="no such migration") from None
        return {"id": job.id, "state": job.state, "error": job.error}

    @api.get("/migrate/jobs/{job_id}/log")
    def import_log(job_id: str, format: str | None = None, download: bool = False):
        if download:
            # The job ID is generated locally and contains only digits.
            return Response(
                imports.job_log(job_id),
                media_type="text/plain",
                headers={"Content-Disposition": f'attachment; filename="import-{job_id}.log"'},
            )
        if format == "summary":
            return imports.job_log_summary(job_id)
        if format is not None:
            raise HTTPException(422, "format must be summary")
        return {"log": imports.job_log(job_id)}

    @api.get("/migrate/jobs", response_model=list[ImportJobOut])
    def list_imports() -> list[ImportJobOut]:
        return [ImportJobOut(**job.__dict__) for job in imports.jobs()]

    from . import replication_api

    replication_api.install(api, replications)

    # VM console: the browser's noVNC WebSocket is relayed to the VM's VNC display, on this
    # node directly or through the agent of the VM's node.

    @app.websocket("/api/v1/vms/{uuid}/console")
    async def vm_console(ws: WebSocket, uuid: str) -> None:
        await console.accept(ws)
        if auth is not None:
            # Cookies ride along on WebSocket handshakes from any page, so also insist the
            # page that opened it is our own.
            origin = ws.headers.get("origin")
            if origin and origin.split("://", 1)[-1] != ws.headers.get("host"):
                await console.refuse(ws, "console opened from another site")
                return
            try:
                user = auth.authenticate(session_token(ws.headers, ws.cookies))
            except AuthError as exc:
                await console.refuse(ws, str(exc))
                return
            if (
                user.must_change_password
                or "vms" not in auth.permissions(user)
                or ((auth.require_2fa or user.require_totp) and not user.totp_secret)
            ):
                await console.refuse(ws, "the console needs the operator role")
                return
        try:
            member, vm = await asyncio.to_thread(cluster.find_vm, uuid)
        except VMNotFound:
            await console.refuse(ws, "VM not found")
            return
        if vm.state != VMState.RUNNING:
            await console.refuse(ws, "start the VM to open its console")
            return
        try:
            if member.local:
                host, port = await asyncio.to_thread(member.driver.console_address, uuid)
                await console.bridge_tcp(ws, host, port)
            else:
                async with member.client.open_console(uuid) as remote:
                    await console.bridge_ws(ws, remote)
        except (InvalidState, NotImplementedError) as exc:
            await console.refuse(ws, str(exc) or "this node has no console")
        except Exception as exc:  # unreachable node or display: tell the browser why
            await console.refuse(ws, f"console unavailable: {exc}")

    # Backup. Targets and policies are cluster configuration and need quorum to change;
    # taking a backup does not, so VMs stay protected while a node is down.

    @api.get("/backup/targets", response_model=list[BackupTargetOut])
    def list_targets() -> list[BackupTargetOut]:
        return [
            BackupTargetOut.from_target(t, shared=backups.effective_shared(t))
            for t in backups.targets()
        ]

    @api.post(
        "/backup/targets", response_model=BackupTargetOut, status_code=status.HTTP_201_CREATED
    )
    def add_target(body: BackupTargetIn) -> BackupTargetOut:
        cluster.require_quorum()
        target = body.to_target()
        if target.pool:
            repository_in_pool(target)
        backups.add_target(target)
        return BackupTargetOut.from_target(target, shared=backups.effective_shared(target))

    def repository_in_pool(target: BackupTarget) -> None:
        """A backup repository carved out of a storage pool: a folder in the pool, with
        the reserved size checked against the pool's free space."""
        if target.type != TargetType.LOCAL:
            raise InvalidState("only a local repository can live in a storage pool")
        for member in cluster.compute_members():
            try:
                pool = next((p for p in member.driver.list_pools() if p.name == target.pool), None)
                root = pool and member.driver.pool_path(pool.name)
            except NodeUnavailable:
                continue
            if not pool:
                continue
            if not root:
                raise InvalidState(f"pool {target.pool} has no folder to keep backups in")
            if target.quota_gb and target.quota_gb > pool.available_gb:
                raise InvalidState(
                    f"pool {target.pool} has {pool.available_gb:.0f} GB free, "
                    f"less than the {target.quota_gb} GB asked for"
                )
            target.path = f"{root}/backup/{target.name}"
            return
        raise InvalidState(f"no storage pool named {target.pool}")

    @api.put("/backup/targets/{name}/immutability", response_model=BackupTargetOut)
    def set_target_immutability(name: str, body: dict) -> BackupTargetOut:
        cluster.require_quorum()
        try:
            target = backups.set_immutability(name, body.get("days"))
            return BackupTargetOut.from_target(target, shared=backups.effective_shared(target))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

    @api.delete("/backup/targets/{name}", status_code=status.HTTP_204_NO_CONTENT)
    def remove_target(name: str) -> None:
        cluster.require_quorum()
        backups.remove_target(name)

    @api.get("/backup/targets/{name}/backups", response_model=list[BackupOut])
    def list_backups(name: str) -> list[BackupOut]:
        return [BackupOut.from_info(info, node) for node, info in backups.list_backups(name)]

    @api.delete(
        "/backup/targets/{name}/backups/{backup_id}", status_code=status.HTTP_204_NO_CONTENT
    )
    def delete_backup(name: str, backup_id: str, node: str | None = None) -> None:
        cluster.require_quorum()
        backups.delete_backup(name, backup_id, node)

    @api.post(
        "/backup/targets/{name}/backups/{backup_id}/restore",
        response_model=JobOut,
        status_code=status.HTTP_202_ACCEPTED,
    )
    def restore_backup(name: str, backup_id: str, body: RestoreRequest) -> JobOut:
        cluster.require_quorum()
        job = backups.start_restore(
            name, backup_id, body.name, body.node, body.pool, body.source_node
        )
        return JobOut(**job.__dict__)

    @api.get("/backup/targets/{name}/usage")
    def backup_usage(name: str) -> list[dict]:
        return backups.usage(name)

    @api.get("/backup/capabilities")
    def backup_capabilities() -> dict:
        return {
            "verification": {
                "mode": "isolated_restore_boot",
                "probe": "guest_agent_ping",
                "queue_limit": 1,
                "node": "backup source node",
            },
            "immutability": {
                "mode": "metadata_with_best_effort_native_lock",
                "warning": "Soft lock cannot resist host root or storage administrators",
            },
            "recovery": {
                "instant": False,
                "mode": "full_restore_then_boot",
                "finalize_required": False,
                "reason": "Dedup chunks require reconstruction before boot; no live finalize",
            },
        }

    @api.get("/backup/targets/{name}/backups/{backup_id}/evidence")
    def backup_evidence(name: str, backup_id: str, node: str | None = None) -> dict:
        return backups.evidence(name, backup_id, node)

    @api.post(
        "/backup/targets/{name}/backups/{backup_id}/recover",
        response_model=JobOut,
        status_code=status.HTTP_202_ACCEPTED,
    )
    def recover_backup(name: str, backup_id: str, body: RestoreRequest) -> JobOut:
        cluster.require_quorum()
        return JobOut(
            **backups.start_restore(
                name, backup_id, body.name, body.node, body.pool, body.source_node, recovery=True
            ).__dict__
        )

    @api.post("/vms/{uuid}/backup", response_model=JobOut, status_code=status.HTTP_202_ACCEPTED)
    def backup_vm(uuid: str, body: BackupRequest) -> JobOut:
        return JobOut(**backups.start_backup(uuid, body.target, body.keep_last, body.mode).__dict__)

    @api.post(
        "/backup/targets/{name}/backups/{backup_id}/synthetic",
        response_model=JobOut,
        status_code=status.HTTP_202_ACCEPTED,
    )
    def synthetic_backup(name: str, backup_id: str, body: BackupOperation) -> JobOut:
        cluster.require_quorum()
        return JobOut(**backups.start_repository_job(name, backup_id, body.node).__dict__)

    @api.post(
        "/backup/targets/{name}/backups/{backup_id}/copy",
        response_model=JobOut,
        status_code=status.HTTP_202_ACCEPTED,
    )
    def copy_backup(name: str, backup_id: str, body: BackupOperation) -> JobOut:
        cluster.require_quorum()
        if not body.destination:
            raise ValueError("Destination repository is required")
        return JobOut(
            **backups.start_repository_job(
                name, backup_id, body.node, body.destination, body.archive
            ).__dict__
        )

    @api.get("/backup/jobs", response_model=list[JobOut])
    def list_jobs() -> list[JobOut]:
        return [JobOut(**job.__dict__) for job in backups.jobs()]

    @api.post(
        "/backup/jobs/{job_id}/cancel", response_model=JobOut, status_code=status.HTTP_202_ACCEPTED
    )
    def cancel_backup_job(job_id: str) -> JobOut:
        return JobOut(**backups.cancel(job_id).__dict__)

    @api.get("/backup/jobs/{job_id}/report")
    def export_backup_report(job_id: str, format: str = "json"):
        from ..backup.report import backup_report

        job = next((j for j in backups.jobs() if j.id == job_id), None)
        if job is None:
            raise HTTPException(status_code=404, detail="Backup job not found")
        report = backup_report(job)
        if format == "json":
            return JSONResponse(report)
        if format != "csv":
            raise ValueError("Report format must be csv or json")
        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=list(report))
        writer.writeheader()
        # Escape spreadsheet formula prefixes in textual values.
        writer.writerow(
            {
                k: "'" + v if isinstance(v, str) and v.startswith(("=", "+", "-", "@")) else v
                for k, v in report.items()
            }
        )
        return Response(
            "\ufeff" + output.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="backup-job-{job.id}.csv"'},
        )

    @api.get("/backup/policies", response_model=list[PolicyOut])
    def list_policies() -> list[PolicyOut]:
        return [PolicyOut(**p.__dict__) for p in backups.policies()]

    @api.post("/backup/policies", response_model=PolicyOut, status_code=status.HTTP_201_CREATED)
    def add_policy(body: PolicyIn) -> PolicyOut:
        cluster.require_quorum()
        return PolicyOut(**backups.add_policy(Policy(**body.model_dump())).__dict__)

    @api.put("/backup/policies/{name}", response_model=PolicyOut)
    def update_policy(name: str, body: PolicyIn) -> PolicyOut:
        cluster.require_quorum()
        updated = backups.update_policy(name, Policy(**body.model_dump()))
        return PolicyOut(**updated.__dict__)

    @api.delete("/backup/policies/{name}", status_code=status.HTTP_204_NO_CONTENT)
    def remove_policy(name: str) -> None:
        cluster.require_quorum()
        backups.remove_policy(name)

    @api.post(
        "/backup/policies/{name}/run",
        response_model=list[JobOut],
        status_code=status.HTTP_202_ACCEPTED,
    )
    def run_policy(name: str) -> list[JobOut]:
        return [JobOut(**job.__dict__) for job in backups.run_policy(name)]

    from . import containers_api

    containers_api.install(api, cluster, backups, container_ha)

    from . import settings_api

    settings_api.install(api, settings, auth)
    from .assistant import install as install_assistant

    install_assistant(api, app, settings, auth, cluster, backups, assistant, migrations=migrations)
    app.include_router(public)
    from .fileshares import register as register_fileshares

    fileshare_monitor = register_fileshares(
        api, cluster, storage_controller, notifications=notifications
    )
    app.include_router(api)
    app.mount("/", ConsoleFiles(directory=STATIC_DIR, html=True), name="console")
    return app
