"""Map domain errors to HTTP responses for the manager and agent APIs."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from ..backup import BackupNotFound, RepositoryBusy, TargetUnavailable
from ..hypervisor import (
    InvalidState,
    MigrationFailed,
    PoolNotFound,
    SnapshotNotFound,
    VMExists,
    VMNotFound,
)
from .fixes import explain


def _handler(status: int, prefix: str = ""):
    async def handle(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(
            status_code=status,
            content={"detail": f"{prefix}{exc}", "help": explain(f"{prefix}{exc}", status)},
        )

    return handle


async def http_error(_: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        headers=exc.headers,
        content={"detail": exc.detail, "help": explain(exc.detail, exc.status_code)},
    )


SECRET_FIELDS = {"password", "env", "compose", "client_secret", "bind_password", "ssh_key"}


async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    if request.url.path.startswith(("/api/v1/share-users", "/agent/v1/fileshares")):
        # Never echo submitted passwords or hashes back.
        detail = [
            {"loc": list(e["loc"]), "msg": "invalid file service field", "type": e["type"]}
            for e in exc.errors()
        ]
    else:
        detail = jsonable_encoder(exc.errors())
        for error in detail:
            # Secrets (passwords, app variables, Compose files) are never echoed back.
            if SECRET_FIELDS & {str(part) for part in error.get("loc", [])}:
                error.pop("input", None)
                error.pop("ctx", None)
    return JSONResponse(status_code=422, content={"detail": detail, "help": explain(detail, 422)})


def install_driver_errors(app: FastAPI) -> None:
    app.add_exception_handler(HTTPException, http_error)
    app.add_exception_handler(RequestValidationError, validation_error)
    app.add_exception_handler(VMNotFound, _handler(404, "VM not found: "))
    app.add_exception_handler(PoolNotFound, _handler(404, "storage pool not found: "))
    app.add_exception_handler(BackupNotFound, _handler(404, "backup not found: "))
    app.add_exception_handler(SnapshotNotFound, _handler(404, "snapshot not found: "))
    from ..hypervisor.containers import ContainerNotFound

    app.add_exception_handler(ContainerNotFound, _handler(404, "container not found: "))
    app.add_exception_handler(VMExists, _handler(409))
    app.add_exception_handler(RepositoryBusy, _handler(409))
    app.add_exception_handler(TargetUnavailable, _handler(502, "backup target unavailable: "))
    app.add_exception_handler(InvalidState, _handler(409))
    app.add_exception_handler(MigrationFailed, _handler(502, "migration failed: "))

    from ..importer import ConversionFailed, SourceNotFound, SourceUnavailable

    app.add_exception_handler(ConversionFailed, _handler(502, "conversion failed: "))
    app.add_exception_handler(SourceUnavailable, _handler(502, "source unavailable: "))
    app.add_exception_handler(SourceNotFound, _handler(404, "migrate source not found: "))
    # Validation the driver does beyond the request schema.
    app.add_exception_handler(ValueError, _handler(422))
    try:
        import libvirt
    except ImportError:
        pass
    else:
        # What libvirt or QEMU refused, e.g. a disk image QEMU may not open, instead of a
        # bare "Internal Server Error". 409 also travels from an agent to the manager.
        app.add_exception_handler(libvirt.libvirtError, _handler(409))


def install_cluster_errors(app: FastAPI) -> None:
    from ..cluster import MembershipError, NodeUnavailable, NoQuorum
    from .auth import AuthError, Forbidden, UserNotFound
    from .backups import PolicyNotFound, TargetNotFound
    from .vmgroups import GroupNotFound

    app.add_exception_handler(AuthError, _handler(401))
    app.add_exception_handler(Forbidden, _handler(403))
    app.add_exception_handler(UserNotFound, _handler(404, "user not found: "))

    app.add_exception_handler(TargetNotFound, _handler(404, "backup target not found: "))
    app.add_exception_handler(PolicyNotFound, _handler(404, "backup policy not found: "))
    app.add_exception_handler(GroupNotFound, _handler(404, "VM group not found: "))
    app.add_exception_handler(NoQuorum, _handler(503))
    app.add_exception_handler(NodeUnavailable, _handler(503))
    app.add_exception_handler(MembershipError, _handler(400))
