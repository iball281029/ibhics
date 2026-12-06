"""Small, bounded LDAPv3 transport. TLS precedes every credential by default."""

from __future__ import annotations

import re
import socket
import ssl
import time
from urllib.parse import urlsplit

TIMEOUT = 10
MAX_PACKET = 4 * 1024 * 1024


class LDAPError(ValueError):
    pass


class LDAPUnavailable(LDAPError):
    pass


def ber(tag: int, value: bytes) -> bytes:
    size = len(value)
    length = bytes([size]) if size < 128 else (size.to_bytes((size.bit_length() + 7) // 8))
    if size >= 128:
        length = bytes([0x80 | len(length)]) + length
    return bytes([tag]) + length + value


def integer(value: int, tag: int = 2) -> bytes:
    if value < 0:
        raise ValueError("negative BER integer")
    raw = value.to_bytes(max(1, (value.bit_length() + 7) // 8))
    return ber(tag, b"\0" + raw if raw[0] & 128 else raw)


def octet(value: str) -> bytes:
    return ber(4, value.encode())


def decode(data: bytes) -> tuple[int, bytes, bytes]:
    if len(data) < 2:
        raise LDAPError("LDAP truncated BER")
    tag, size, offset = data[0], data[1], 2
    if size & 128:
        count = size & 127
        if not 1 <= count <= 4 or len(data) < 2 + count:
            raise LDAPError("LDAP invalid BER length")
        size, offset = int.from_bytes(data[2 : 2 + count]), 2 + count
    if size > MAX_PACKET or len(data) < offset + size:
        raise LDAPError("LDAP truncated or oversized BER")
    return tag, data[offset : offset + size], data[offset + size :]


def children(data: bytes) -> list[tuple[int, bytes]]:
    result = []
    while data:
        tag, value, data = decode(data)
        result.append((tag, value))
    return result


def escape_filter(value: str) -> str:
    # Escaping UTF-8 octets also handles non-ASCII and NUL without ambiguity.
    return "".join(
        f"\\{c:02x}" if c in (0, 40, 41, 42, 92) or c >= 128 else chr(c) for c in value.encode()
    )


def encode_filter(expression: str) -> bytes:
    """Only equality, conjunction/disjunction, and AD's fixed nested membership rule."""
    pos = 0

    def parse(depth=0):
        nonlocal pos
        if depth > 20 or pos >= len(expression) or expression[pos] != "(":
            raise LDAPError("LDAP invalid search filter")
        pos += 1
        if pos < len(expression) and expression[pos] in "&|":
            operator = expression[pos]
            pos += 1
            parts = []
            while pos < len(expression) and expression[pos] == "(":
                parts.append(parse(depth + 1))
            if not parts:
                raise LDAPError("LDAP empty filter")
            result = ber(0xA0 if operator == "&" else 0xA1, b"".join(parts))
        else:
            end = expression.find(")", pos)
            if end < 0 or "=" not in expression[pos:end]:
                raise LDAPError("LDAP invalid equality filter")
            attribute, value = expression[pos:end].split("=", 1)
            nested = attribute.endswith(":1.2.840.113556.1.4.1941:")
            name = attribute.split(":")[0] if nested else attribute
            if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9-]*", name):
                raise LDAPError("LDAP invalid filter attribute")
            raw = bytearray()
            i = 0
            while i < len(value):
                if value[i] == "\\":
                    if not re.fullmatch(r"[0-9a-fA-F]{2}", value[i + 1 : i + 3]):
                        raise LDAPError("LDAP invalid filter escape")
                    raw.append(int(value[i + 1 : i + 3], 16))
                    i += 3
                else:
                    if value[i] in "(*\0":
                        raise LDAPError("LDAP unsupported filter character")
                    raw.extend(value[i].encode())
                    i += 1
            if nested:
                result = ber(
                    0xA9,
                    ber(0x81, b"1.2.840.113556.1.4.1941")
                    + ber(0x82, name.encode())
                    + ber(0x83, bytes(raw)),
                )
            else:
                result = ber(0xA3, octet(name) + ber(4, bytes(raw)))
            pos = end
        if pos >= len(expression) or expression[pos] != ")":
            raise LDAPError("LDAP invalid filter ending")
        pos += 1
        return result

    result = parse()
    if pos != len(expression):
        raise LDAPError("LDAP trailing filter data")
    return result


def validate_url(url: str):
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ("ldap", "ldaps")
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("LDAP URL must be ldap://host[:port] or ldaps://host[:port]")
    port = parsed.port  # validate numeric port
    if port is not None and port == 0:
        raise ValueError("LDAP port must be positive")
    return parsed


class LDAPClient:
    def __init__(self, url, ca_pem="", insecure=False, transport=None):
        self.url = validate_url(url)
        self.ca_pem, self.insecure = ca_pem, insecure
        self.socket = transport
        self.message_id = 0

    def __enter__(self):
        try:
            if self.socket is None:
                self.socket = socket.create_connection(
                    (
                        self.url.hostname,
                        self.url.port or (636 if self.url.scheme == "ldaps" else 389),
                    ),
                    timeout=TIMEOUT,
                )
                self.socket.settimeout(TIMEOUT)
                if self.url.scheme == "ldaps":
                    self._tls()
                elif not self.insecure:
                    self._send(ber(0x77, ber(0x80, b"1.3.6.1.4.1.1466.20037")))
                    tag, value = self._receive()
                    if tag != 0x78:
                        raise LDAPError("LDAP StartTLS rejected")
                    self._result(value)
                    self._tls()
            return self
        except ssl.SSLError:
            self.close()
            raise LDAPUnavailable("LDAP certificate verification failed") from None
        except OSError:
            self.close()
            raise LDAPUnavailable("LDAP connection unavailable") from None
        except Exception:
            self.close()
            raise

    def _tls(self):
        context = ssl.create_default_context(cadata=self.ca_pem or None)
        # insecure permits plain ldap only; LDAPS certificates are always verified.
        self.socket = context.wrap_socket(self.socket, server_hostname=self.url.hostname)
        self.socket.settimeout(TIMEOUT)

    def close(self):
        if self.socket:
            self.socket.close()
            self.socket = None

    def __exit__(self, *args):
        self.close()

    def _send(self, operation):
        self.message_id += 1
        self.socket.sendall(ber(0x30, integer(self.message_id) + operation))

    def _receive(self, deadline=None):
        deadline = deadline or time.monotonic() + TIMEOUT

        def read(size):
            data = bytearray()
            while len(data) < size:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LDAPUnavailable("LDAP connection timeout")
                self.socket.settimeout(remaining)
                part = self.socket.recv(size - len(data))
                if not part:
                    raise LDAPUnavailable("LDAP connection closed")
                data.extend(part)
            return bytes(data)

        header = read(2)
        if header[0] != 0x30:
            raise LDAPError("LDAP invalid message")
        size = header[1]
        if size & 128:
            count = size & 127
            if not 1 <= count <= 4:
                raise LDAPError("LDAP invalid message length")
            size = int.from_bytes(read(count))
        if size > MAX_PACKET:
            raise LDAPError("LDAP response exceeds size limit")
        parts = children(read(size))
        if len(parts) < 2 or parts[0][0] != 2:
            raise LDAPError("LDAP invalid response")
        if int.from_bytes(parts[0][1]) != self.message_id:
            raise LDAPError("LDAP mismatched response")
        return parts[1]

    @staticmethod
    def _result(value):
        parts = children(value)
        if not parts or parts[0][0] != 10:
            raise LDAPError("LDAP malformed result")
        if int.from_bytes(parts[0][1]) != 0:
            # Never expose server diagnostics: these can contain credentials or filters.
            raise LDAPError("LDAP bind or search rejected")

    def bind(self, dn, password):
        if not dn or not password:
            raise LDAPError("LDAP empty bind credentials rejected")
        self._send(ber(0x60, integer(3) + octet(dn) + ber(0x80, password.encode())))
        tag, value = self._receive()
        if tag != 0x61:
            raise LDAPError("LDAP invalid bind response")
        self._result(value)

    def search(self, base, expression, attributes=None, scope=2):
        attributes = attributes or ["memberOf", "displayName", "mail"]
        self._send(
            ber(
                0x63,
                octet(base)
                + integer(scope, 10)
                + integer(0, 10)
                + integer(100)
                + integer(TIMEOUT)
                + ber(1, b"\0")
                + encode_filter(expression)
                + ber(0x30, b"".join(octet(a) for a in attributes)),
            )
        )
        deadline = time.monotonic() + TIMEOUT
        entries = []
        while True:
            tag, value = self._receive(deadline)
            if tag == 0x65:
                self._result(value)
                return entries
            if tag != 0x64 or len(entries) >= 100:
                # Referrals are never followed: credentials stay on configured hosts.
                raise LDAPError("LDAP search referral or result limit rejected")
            parts = children(value)
            entry = {"dn": [parts[0][1].decode()]}
            for _, attribute in children(parts[1][1]):
                pair = children(attribute)
                entry[pair[0][1].decode().lower()] = [v.decode() for _, v in children(pair[1][1])]
            entries.append(entry)
