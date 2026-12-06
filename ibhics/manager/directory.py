"""Private directory configuration and fail-closed group based authentication."""

import copy
import json
import re
import ssl
import threading
from pathlib import Path

from .auth import AuthError
from .ldap_client import (
    LDAPClient,
    LDAPError,
    LDAPUnavailable,
    encode_filter,
    escape_filter,
    validate_url,
)
from .settings import private_json


class PrivateConfig:
    secret_field = ""
    defaults = {}

    def __init__(self, path: Path | None, auth):
        self.path, self.auth = path, auth
        self.lock = threading.RLock()
        self.data = copy.deepcopy(self.defaults)
        if path and path.exists():
            self.data.update(json.loads(path.read_text()))

    def snapshot(self):
        with self.lock:
            return copy.deepcopy(self.data)

    def view(self):
        result = self.snapshot()
        result[self.secret_field] = "set" if result.get(self.secret_field) else ""
        return result

    def configure(self, changes):
        if set(changes) - set(self.defaults):
            raise ValueError("Unknown sign-in configuration field")
        with self.lock:
            candidate = self.snapshot()
            candidate.update(changes)
            if changes.get(self.secret_field) == "set":
                candidate[self.secret_field] = self.data.get(self.secret_field, "")
            self.validate(candidate)
            if self.path:
                private_json(self.path, candidate)
            self.data = candidate
        return self.view()


def validate_types(data, defaults):
    for name, default in defaults.items():
        if type(data[name]) is not type(default):
            raise ValueError(f"Invalid sign-in field: {name}")
        if isinstance(data[name], str) and len(data[name]) > 65536:
            raise ValueError(f"Sign-in field too long: {name}")
    if len(json.dumps(data)) > 131072:
        raise ValueError("Sign-in configuration exceeds size limit")


def mapped_role(values, mappings, key, auth, fold=False):
    values = {v.casefold() if fold else v for v in values if isinstance(v, str)}
    # Admin-defined row order is the explicit precedence, including custom roles.
    for mapping in mappings:
        value = mapping[key].casefold() if fold else mapping[key]
        if value in values:
            auth.validate_role(mapping["role"])
            return mapping["role"]
    raise AuthError("Account is not in a mapped sign-in group")


def validate_mappings(mappings, key, auth):
    if len(mappings) > 100:
        raise ValueError("At most 100 sign-in mappings are allowed")
    for row in mappings:
        if not isinstance(row, dict) or set(row) != {key, "role"}:
            raise ValueError("Each mapping requires a group/value and role")
        if not isinstance(row[key], str) or not row[key] or not isinstance(row["role"], str):
            raise ValueError("Invalid sign-in mapping")
        auth.validate_role(row["role"])


class Directory(PrivateConfig):
    secret_field = "bind_password"
    defaults = {
        "enabled": False,
        "kind": "ad",
        "urls": [],
        "base_dn": "",
        "bind_dn": "",
        "bind_password": "",
        "user_filter": "(&(objectClass=user)(sAMAccountName={username}))",
        "group_attr": "memberOf",
        "ca_pem": "",
        "insecure": False,
        "nested_groups": False,
        "group_mappings": [],
        "default_role": "none",
    }

    def __init__(self, path, auth, client_factory=LDAPClient):
        super().__init__(path, auth)
        self.client_factory = client_factory

    def validate(self, data):
        validate_types(data, self.defaults)
        if data["kind"] not in ("ad", "ldap") or data["default_role"] != "none":
            raise ValueError("Directory requires ad/ldap kind and default role none")
        if len(data["urls"]) > 10:
            raise ValueError("At most ten LDAP servers are allowed")
        for url in data["urls"]:
            if not isinstance(url, str):
                raise ValueError("LDAP URL must be text")
            validate_url(url)
        if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9-]*", data["group_attr"]):
            raise ValueError("Invalid LDAP group attribute")
        if "{username}" not in data["user_filter"] or (
            "{" in data["user_filter"].replace("{username}", "")
            or "}" in data["user_filter"].replace("{username}", "")
        ):
            raise ValueError("LDAP user filter needs {username}")
        encode_filter(data["user_filter"].replace("{username}", "test"))
        if data["ca_pem"]:
            try:
                ssl.create_default_context(cadata=data["ca_pem"])
            except (ValueError, ssl.SSLError):
                raise ValueError("LDAP certificate CA PEM is invalid") from None
        validate_mappings(data["group_mappings"], "group_dn", self.auth)
        if data["enabled"] and not all(
            data[k] for k in ("urls", "base_dn", "bind_dn", "bind_password")
        ):
            raise ValueError("LDAP needs servers, base DN and service bind credentials")

    def identity(self, username, password, steps=None):
        steps = steps if steps is not None else []
        data = self.snapshot()
        if not data["enabled"]:
            raise AuthError("LDAP sign-in is disabled")
        if not username or not password or len(username) > 256 or len(password) > 4096:
            raise AuthError("LDAP empty or invalid user credentials rejected")
        for url in data["urls"]:
            stage = "Connect using TLS" if not data["insecure"] else "Connect (lab mode)"
            try:
                with self.client_factory(url, data["ca_pem"], data["insecure"]) as client:
                    steps.append({"step": stage, "ok": True})
                    stage = "LDAP service bind"
                    try:
                        client.bind(data["bind_dn"], data["bind_password"])
                    except LDAPError as exc:
                        raise AuthError("LDAP service bind rejected") from exc
                    steps.append({"step": stage, "ok": True})
                    stage = "Find a unique user DN"
                    entries = client.search(
                        data["base_dn"],
                        data["user_filter"].replace("{username}", escape_filter(username)),
                        [data["group_attr"], "displayName", "mail"],
                    )
                    if len(entries) != 1:
                        raise AuthError("LDAP user search did not find one unique account")
                    entry = entries[0]
                    dn = entry["dn"][0]
                    steps.append({"step": stage, "ok": True})
                    stage = "Verify user password"
                    client.bind(dn, password)
                    steps.append({"step": stage, "ok": True})
                    # Read groups with service permissions after password verification.
                    stage = "Read group membership"
                    client.bind(data["bind_dn"], data["bind_password"])
                    groups = entry.get(data["group_attr"].lower(), [])
                    if data["kind"] == "ad" and data["nested_groups"]:
                        groups += [
                            g["dn"][0]
                            for g in client.search(
                                data["base_dn"],
                                "(member:1.2.840.113556.1.4.1941:=" + escape_filter(dn) + ")",
                                ["dn"],
                            )
                        ]
                    steps.append({"step": stage, "ok": True})
                    stage = "Map group to a permitted role"
                    role = mapped_role(groups, data["group_mappings"], "group_dn", self.auth, True)
                    steps.append({"step": stage, "ok": True, "role": role})
                    return {"subject": dn.casefold(), "username": username, "role": role}
            except (LDAPUnavailable, OSError) as exc:
                message = (
                    "LDAP certificate verification failed"
                    if isinstance(exc, ssl.SSLError) or "certificate" in str(exc)
                    else "LDAP connection unavailable"
                )
                steps.append({"step": stage, "ok": False, "detail": message})
                continue
            except (LDAPError, AuthError, ValueError):
                steps.append({"step": stage, "ok": False})
                raise AuthError(
                    "Account is not in a mapped sign-in group"
                    if stage.startswith("Map")
                    else "LDAP service bind rejected"
                    if stage == "LDAP service bind"
                    else "LDAP sign-in verification failed"
                ) from None
        raise AuthError("LDAP connection or certificate unavailable")

    def test(self, username, password):
        steps = []
        try:
            self.identity(username, password, steps)
            return {"ok": True, "steps": steps}
        except AuthError as exc:
            from .fixes import explain

            return {"ok": False, "steps": steps, "detail": str(exc), "help": explain(str(exc))}
