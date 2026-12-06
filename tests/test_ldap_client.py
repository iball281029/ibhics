"""LDAP wire protocol using an injected in-process peer (no network access)."""

import ssl
from unittest.mock import patch

import pytest

from ibhics.manager.ldap_client import (
    LDAPClient,
    LDAPError,
    LDAPUnavailable,
    ber,
    children,
    decode,
    encode_filter,
    escape_filter,
    integer,
    octet,
)


def result(mid, tag, code=0):
    return ber(0x30, integer(mid) + ber(tag, integer(code, 10) + octet("") + octet("")))


class Peer:
    def __init__(self):
        self.incoming = b""
        self.sent = []
        self.closed = False

    def sendall(self, message):
        self.sent.append(message)
        _, body, _ = decode(message)
        parts = children(body)
        mid = int.from_bytes(parts[0][1])
        tag, operation = parts[1]
        if tag == 0x60:
            assert children(operation)[0] == (2, b"\x03")
            self.incoming += result(mid, 0x61)
        elif tag == 0x63:
            attrs = ber(0x30, ber(0x30, octet("memberOf") + ber(0x31, octet("cn=ops"))))
            self.incoming += ber(0x30, integer(mid) + ber(0x64, octet("uid=alice") + attrs))
            self.incoming += result(mid, 0x65)
        else:
            raise AssertionError(tag)

    def recv(self, size):
        # Fragment every wire read, as a TCP stream can do.
        chunk, self.incoming = self.incoming[:1], self.incoming[1:]
        return chunk

    def settimeout(self, timeout):
        assert 0 < timeout <= 10

    def close(self):
        self.closed = True


@pytest.mark.parametrize("size", [0, 1, 127, 128, 255, 256, 65536])
def test_ber_roundtrip(size):
    value = b"a" * size
    assert decode(ber(4, value)) == (4, value, b"")


@pytest.mark.parametrize("raw", [b"", b"\x30", b"\x30\x80", b"\x30\x85abcde", b"\x04\x03x"])
def test_malformed_ber(raw):
    with pytest.raises(LDAPError):
        decode(raw)


def test_filters():
    escaped = escape_filter("x*)(uid=*)\\\0é")
    assert escaped == r"x\2a\29\28uid=\2a\29\5c\00\c3\a9"
    assert encode_filter(f"(&(objectClass=user)(sAMAccountName={escaped}))")[0] == 0xA0
    assert encode_filter("(|(uid=x)(uid=y))")[0] == 0xA1
    assert encode_filter("(member:1.2.840.113556.1.4.1941:=cn=x)")[0] == 0xA9
    for expression in ["(uid=*)", "(uid=x)(uid=y)", "(&(uid=x)", "(uid=\\zz)", "()"]:
        with pytest.raises(LDAPError):
            encode_filter(expression)


def test_bind_search_transport():
    peer = Peer()
    with LDAPClient("ldap://localhost", transport=peer) as client:
        with pytest.raises(LDAPError, match="empty"):
            client.bind("uid=a", "")
        assert not peer.sent
        client.bind("cn=service", "not-a-real-secret")
        assert client.search("dc=example", "(uid=alice)") == [
            {"dn": ["uid=alice"], "memberof": ["cn=ops"]}
        ]
    assert peer.closed


def test_starttls_before_credentials():
    peer = Peer()

    def extended(message):
        peer.sent.append(message)
        peer.incoming += result(1, 0x78)

    peer.sendall = extended
    context = type("TLS", (), {"wrap_socket": lambda self, sock, **kw: sock})()
    with (
        patch("socket.create_connection", return_value=peer),
        patch("ssl.create_default_context", return_value=context),
    ):
        with LDAPClient("ldap://localhost"):
            assert children(decode(peer.sent[0])[1])[1][0] == 0x77


def test_certificate_failure_closes_transport():
    peer = Peer()
    context = type(
        "TLS",
        (),
        {
            "wrap_socket": lambda *a, **kw: (_ for _ in ()).throw(
                ssl.SSLCertVerificationError("untrusted")
            )
        },
    )()
    with (
        patch("socket.create_connection", return_value=peer),
        patch("ssl.create_default_context", return_value=context),
    ):
        with pytest.raises(LDAPUnavailable, match="certificate"):
            with LDAPClient("ldaps://localhost"):
                pass
    assert peer.closed
