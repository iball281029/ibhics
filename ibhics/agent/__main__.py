"""Run a node agent: python -m ibhics.agent --role compute|witness"""

from __future__ import annotations

import argparse
import os
import socket
from pathlib import Path

import uvicorn

from ..backup import NodeBackup
from ..cluster.topology import NodeRole
from ..hypervisor import load_driver
from ..hypervisor.edge import restore_edge
from .app import create_agent_app


def main() -> None:
    parser = argparse.ArgumentParser(prog="ibhics-agent")
    parser.add_argument("--name", default=os.environ.get("IBHICS_NODE_NAME", socket.gethostname()))
    parser.add_argument(
        "--role",
        choices=[r.value for r in NodeRole],
        default=os.environ.get("IBHICS_ROLE", NodeRole.COMPUTE.value),
    )
    parser.add_argument("--host", default=os.environ.get("IBHICS_AGENT_HOST", "0.0.0.0"))
    parser.add_argument(
        "--port", type=int, default=int(os.environ.get("IBHICS_AGENT_PORT", "8007"))
    )
    parser.add_argument(
        "--driver", choices=["fake", "libvirt"], default=os.environ.get("IBHICS_DRIVER", "libvirt")
    )
    parser.add_argument(
        "--libvirt-uri", default=os.environ.get("IBHICS_LIBVIRT_URI", "qemu:///system")
    )
    args = parser.parse_args()
    os.environ["IBHICS_NODE_NAME"] = args.name

    token = os.environ.get("IBHICS_CLUSTER_TOKEN", "")
    if not token:
        parser.error("set IBHICS_CLUSTER_TOKEN to the cluster's shared token")

    role = NodeRole(args.role)
    driver = backups = None
    if role == NodeRole.COMPUTE:
        driver = load_driver(args.driver, args.libvirt_uri)
        backups = NodeBackup(driver)
        backups.cleanup()  # detach backup targets a crash may have left attached
        restore_edge(driver)
    migration_pki = None
    if driver is not None and type(driver).__name__ == "LibvirtDriver":
        from ..cluster.migration_pki import MigrationPKI

        migration_pki = MigrationPKI()
    from ..updater import NodeApplicationUpdater

    app = create_agent_app(
        args.name,
        role,
        token,
        driver,
        backups,
        pool_labels_path=Path("/var/lib/ibhics/pool-labels.json"),
        migration_pki=migration_pki,
        application_updater=NodeApplicationUpdater(role=str(role))
        if args.driver == "libvirt"
        else None,
    )
    recovery = None
    if (
        driver is not None
        and type(driver).__name__ == "LibvirtDriver"
        and os.environ.get("IBHICS_IO_AUTORECOVER", "1") != "0"
    ):
        # Resume guests paused by a storage I/O error once the shared storage is back.
        import libvirt

        from ..hypervisor.io_recovery import IORecovery

        recovery = IORecovery(lambda: libvirt.open(args.libvirt_uri))
        recovery.start()
    if driver is not None and type(driver).__name__ == "LibvirtDriver":
        from ..hypervisor.cache_guard import start

        def recover_cached_guests():
            # Local hybrid pools can use a custom mount path. Only admit roots of
            # managed hybrid pools, preserving IORecovery's path boundary checks.
            roots = set(recovery.allowed_roots)
            for pool in driver.list_pools():
                if pool.hybrid:
                    path = driver.pool_path(pool.name)
                    if path:
                        roots.add(os.path.realpath(path).rstrip("/") + "/")
            recovery.allowed_roots = tuple(roots)
            recovery.trigger()

        start(recover=recover_cached_guests if recovery else None)
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
