"""Enroll, renew and revoke compute nodes' live-migration certificates.

The original CA node keeps the migration CA key. Each node makes its keys itself and sends
only certificate requests; the CA node signs them with the names and address the
cluster has on record and sends back public certificates.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime
from urllib.parse import urlparse

from ..cluster import Cluster, Member, NodeRole
from ..cluster.migration_pki import MigrationPKI, PKIError, schedule_activate
from .events import publish


class EnrollmentBusy(RuntimeError):
    """Another certificate operation owns the rolling activation lock."""


class _LocalNode:
    def __init__(self, pki: MigrationPKI, activate) -> None:
        self.pki, self._activate = pki, activate

    def prepare(self, name):
        return self.pki.prepare(name)

    def install(self, name, address, ca, certs, peers):
        return self.pki.install(name, address, ca, certs, peers)

    def set_peers(self, peers):
        return self.pki.set_peers(peers)

    def activate(self):
        self._activate()

    def status(self):
        return self.pki.status()


class _RemoteNode:
    def __init__(self, member: Member) -> None:
        self._client = member.client

    def _call(self, method, path, body=None):
        resp = self._client.request(
            method, f"/migration-tls{path}", json=body, timeout=5 if method == "GET" else 120
        )
        if resp.status_code == 404:
            raise PKIError(f"{self._client.address} has no certificate support; update it")
        if resp.status_code >= 400:
            detail = resp.json().get("detail", resp.text) if resp.content else resp.status_code
            raise PKIError(f"{self._client.address}: {detail}")
        self.instance = getattr(resp, "headers", {}).get("X-Ibhics-Agent-Instance")
        return resp.json()

    def ca_cert(self):
        return self._call("GET", "/ca")["ca"]

    def sign(self, csr, name, address, purpose):
        return self._call(
            "POST",
            "/sign",
            {
                "csr": csr,
                "name": name,
                "address": address,
                "purpose": purpose,
            },
        )["cert"]

    def prepare(self, name):
        return self._call("POST", "/prepare", {"name": name})

    def install(self, name, address, ca, certs, peers):
        body = {"name": name, "address": address, "ca": ca, "certs": certs, "peers": peers}
        return self._call("POST", "/install", body)

    def set_peers(self, peers):
        return self._call("POST", "/peers", {"peers": peers})

    def activate(self):
        return self._call("POST", "/activate").get("instance")

    def status(self):
        return self._call("GET", "")


class MigrationTLS:
    def __init__(
        self,
        cluster: Cluster,
        local_address: str,
        pki: MigrationPKI | None = None,
        activate=schedule_activate,
        tls_known: bool = False,
        activation_timeout: float = 90,
        poll_interval: float = 0.5,
    ) -> None:
        self._cluster = cluster
        self._local_address = local_address
        self._pki = pki or MigrationPKI()
        self._local = _LocalNode(self._pki, activate)
        self._lock = threading.Lock()
        self._activation_timeout = activation_timeout
        self._poll_interval = poll_interval
        self._tls_known = tls_known
        self._ca_nodes: set[str] = set()
        self.events: list[dict] = []  # last results, newest last; nothing secret

    @property
    def enabled(self) -> bool:
        """Stay enabled when a TLS cluster's CA owner is temporarily unavailable."""
        try:
            self._inspect()
        except PKIError:
            self._tls_known = True  # Conflicting CAs still describe a TLS cluster.
        return self._tls_known

    def _inspect(self):
        signers = []
        certs = set()
        if self._pki.has_ca():
            self._tls_known = True
            signers.append(self._pki)
            certs.add(self._pki.ca_cert().strip())
        for member in self._computes():
            try:
                status = self._node(member).status()
                if any(status.get(p) for p in ("ca", "control", "migration")):
                    self._tls_known = True
                if status.get("has_ca") is not True:
                    continue  # Older agents are never signers.
                self._tls_known = True
                self._ca_nodes.add(member.name)
                if member.local:
                    continue
                remote = self._node(member)
                ca = remote.ca_cert()
                certs.add(ca.strip())
                if self._cluster.is_healthy(member):
                    signers.append(remote)
            except Exception:
                continue
        if len(certs) > 1:
            raise PKIError(
                "different migration CAs found; restore the original CA before enrolling"
            )
        return signers

    def _signers(self):
        signers = self._inspect()
        if not signers:
            owners = ", ".join(sorted(self._ca_nodes))
            hint = (
                f"start CA node(s) {owners}" if owners else "locate and start the original CA node"
            )
            raise PKIError(f"no migration CA signer reachable; {hint}, then retry enrollment")
        return signers

    def node_status(self, member):
        return self._node(member).status()

    def enroll_background(self, name):
        """Join stays fast; enrollment and rolling activation retain the same lock."""

        def work():
            try:
                if self.enabled:
                    self.enroll(name)
            except Exception as exc:
                message = (
                    f"Migration certificate missing on node {name}: {exc}. "
                    "Start the original CA node, then press Fix it to issue certificates "
                    "before live migration."
                )
                self._record("join", name, message)
                publish(self, "node.migration_cert_missing", message, name)

        threading.Thread(target=work, name=f"migration-cert-{name}", daemon=True).start()

    def request_enroll(self, name: str) -> dict:
        """Validate now and reserve the operation until background activation ends."""
        if not self._lock.acquire(blocking=False):
            raise EnrollmentBusy(
                "Migration certificate operation is already in progress; "
                "wait for it to finish before retrying"
            )
        try:
            if not any(m.name == name for m in self._computes()):
                raise PKIError(f"no compute node named {name!r}")
            self._signers()

            def work():
                try:
                    self._enroll_recorded(name, activate=True)
                except Exception as exc:
                    publish(
                        self,
                        "node.migration_cert_missing",
                        f"Migration certificate missing on node {name}: {exc}. "
                        "Start the original CA node, then press Fix it to retry.",
                        name,
                    )
                finally:
                    self._lock.release()

            threading.Thread(target=work, name=f"migration-cert-{name}", daemon=True).start()
        except Exception:
            self._lock.release()
            raise
        return {"node": name, "status": "accepted"}

    def revoke_background(self, name: str) -> None:
        """Node removal must not wait for peer updates and rolling restarts."""

        def work():
            try:
                if self.enabled:
                    self.revoke(name)
            except Exception as exc:
                self._record("revoke-background", name, str(exc) or type(exc).__name__)

        threading.Thread(target=work, name=f"migration-revoke-{name}", daemon=True).start()

    def _computes(self) -> list[Member]:
        return [m for m in self._cluster.members() if m.role == NodeRole.COMPUTE]

    def _node(self, member: Member):
        return self._local if member.local else _RemoteNode(member)

    def _address(self, member: Member) -> str:
        return self._local_address if member.local else urlparse(member.address).hostname or ""

    def _record(self, action: str, node: str, error: str | None = None) -> None:
        self.events.append(
            {
                "at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "action": action,
                "node": node,
                "ok": error is None,
                "error": error,
            }
        )
        del self.events[:-50]

    def _wait_ready(self, member, instance=None):
        # A changed process marker proves the delayed restart completed, even if
        # it was too brief to observe an outage. Older agents require an outage.
        deadline = time.monotonic() + self._activation_timeout
        restarted = False
        while time.monotonic() < deadline:
            try:
                health = member.client.health()
                if instance:
                    remote = self._node(member)
                    remote.status()
                    restarted = bool(remote.instance and remote.instance != instance)
                if restarted and health.get("name") == member.name:
                    return
            except Exception:
                restarted = True
            time.sleep(self._poll_interval)
        raise PKIError(
            f"{member.name} did not return healthy after migration TLS activation; "
            "check its agent and libvirtd before retrying"
        )

    def _activate_all(self, members: list[Member]) -> None:
        # Stable sorting keeps the new node first, with the local manager last.
        for member in sorted(members, key=lambda m: m.local):
            try:
                instance = self._node(member).activate()
                if not member.local:
                    self._wait_ready(member, instance)
            except Exception as exc:
                self._record("activate", member.name, str(exc))
                raise
            self._record("activate", member.name)

    def enroll(self, name: str, activate: bool = True) -> dict:
        """Issue certificates for one compute node and let every compute trust it."""
        with self._lock:
            return self._enroll_recorded(name, activate)

    def _enroll_recorded(self, name: str, activate: bool) -> dict:
        try:
            result = self._enroll(name, activate)
        except Exception as exc:
            self._record("enroll", name, str(exc) or type(exc).__name__)
            raise
        self._record("enroll", name)
        return result

    def _enroll(self, name: str, activate: bool) -> dict:
        signers = self._signers()
        member = next((m for m in self._computes() if m.name == name), None)
        if member is None:
            raise PKIError(f"no compute node named {name!r}")
        address = self._address(member)
        node = self._node(member)
        csrs = node.prepare(name)
        for signer in signers:
            try:
                ca = signer.ca_cert()
                certs = {p: signer.sign(csr, name, address, p) for p, csr in csrs.items()}
                break
            except Exception as exc:
                last_error = exc
        else:
            owners = ", ".join(sorted(self._ca_nodes)) or "the original CA node"
            raise PKIError(
                f"no migration CA signer reachable; start {owners}, then retry "
                f"enrollment ({last_error})"
            )

        peers = sorted(m.name for m in self._computes())
        result = node.install(name, address, ca, certs, peers)
        others = [m for m in self._computes() if m.name != name]
        for other in others:
            self._node(other).set_peers(peers)
        if activate:
            self._activate_all([member, *others])
        return {"node": name, "peers": peers, "backup": result.get("backup")}

    def renew_all(self) -> list[dict]:
        """New certificates for every compute node (same keys), then one restart each."""
        with self._lock:
            members, results = self._computes(), []
            for member in members:
                try:
                    results.append(self._enroll(member.name, activate=False))
                except Exception as exc:
                    self._record("renew", member.name, str(exc) or type(exc).__name__)
                    raise
                self._record("renew", member.name)
            self._activate_all(members)
            return results

    def revoke(self, name: str) -> list[str]:
        """After a node leaves: only the remaining computes may connect to libvirtd."""
        with self._lock:
            remaining = [m for m in self._computes() if m.name != name]
            peers = sorted(m.name for m in remaining)
            try:
                for member in remaining:
                    self._node(member).set_peers(peers)
                self._activate_all(remaining)
            except Exception as exc:
                self._record("revoke", name, str(exc) or type(exc).__name__)
                raise
            self._record("revoke", name)
            return peers

    def status(self) -> dict:
        nodes = {}
        for member in self._computes():
            try:
                nodes[member.name] = self._node(member).status()
            except Exception as exc:
                nodes[member.name] = {"error": str(exc) or type(exc).__name__}
        error = None
        try:
            self._inspect()
            enabled = self._tls_known
        except PKIError as exc:
            enabled, error = True, str(exc)
        return {"enabled": enabled, "nodes": nodes, "events": list(self.events), "error": error}
