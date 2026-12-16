"""Request-local concurrency, console compression and nonblocking frontend reads."""

import shutil
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ibhics.cluster import NodeUnavailable
from ibhics.cluster.registry import Cluster
from ibhics.manager.app import ConsoleFiles


def test_all_vms_parallel_order_and_last_error():
    barrier = threading.Barrier(3)

    def read(name):
        barrier.wait(timeout=3)
        if name == "down":
            raise NodeUnavailable("offline")
        return [name + "-vm"]

    members = [
        SimpleNamespace(
            name=n, driver=SimpleNamespace(list_vms=lambda n=n: read(n)), last_error="old"
        )
        for n in ("first", "down", "last")
    ]
    cluster = SimpleNamespace(compute_members=lambda: members)
    assert Cluster.all_vms(cluster) == [(members[0], "first-vm"), (members[2], "last-vm")]
    assert members[1].last_error == "offline"
    assert members[0].last_error == "old"


def test_static_gzip_cache_conditional_range_head(tmp_path):
    data = b"const value = 'hello';\n" * 200
    asset = tmp_path / "app.js"
    asset.write_bytes(data)
    (tmp_path / "index.html").write_bytes(data)
    (tmp_path / "small.css").write_bytes(b"a{}")
    (tmp_path / "image.png").write_bytes(data)
    files = ConsoleFiles(directory=tmp_path, html=True)
    app = FastAPI()
    app.mount("/", files)
    with TestClient(app) as client:
        r = client.get("/app.js", headers={"Accept-Encoding": "gzip"})
        assert r.content == data
        assert r.headers["content-encoding"] == "gzip"
        assert int(r.headers["content-length"]) < len(data)
        assert r.headers["cache-control"] == "no-cache"
        assert r.headers["vary"] == "Accept-Encoding"
        assert len(files._gzip_cache) == 1
        head = client.head("/app.js", headers={"Accept-Encoding": "gzip"})
        assert head.content == b""
        assert head.headers["content-length"] == r.headers["content-length"]
        assert head.headers["content-encoding"] == "gzip"
        cached = client.get("/app.js", headers={"If-None-Match": r.headers["etag"]})
        assert cached.status_code == 304
        assert cached.headers["cache-control"] == "no-cache"
        assert "Accept-Encoding" in cached.headers["vary"]
        partial = client.get("/app.js", headers={"Range": "bytes=0-9"})
        assert partial.status_code == 206
        assert partial.content == data[:10]
        assert "content-encoding" not in partial.headers
        for encoding in ("identity", "gzip;q=0", "gzip;q=0.0"):
            plain = client.get("/app.js", headers={"Accept-Encoding": encoding})
            assert "content-encoding" not in plain.headers
            assert int(plain.headers["content-length"]) == len(data)
        for path in ("/small.css", "/image.png"):
            assert "content-encoding" not in client.get(path).headers
        assert client.get("/").headers["content-encoding"] == "gzip"
        asset.write_bytes(data + b"changed")
        changed = client.get("/app.js")
        assert changed.content == data + b"changed"
        assert changed.headers["etag"] != r.headers["etag"]
        assert len(files._gzip_cache) == 2  # app.js plus index.html


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_frontend_nonblocking_loads():
    script = Path(__file__).with_name("js") / "test_manager_performance.cjs"
    result = subprocess.run(["node", str(script)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_single_node_read_does_not_create_pool(monkeypatch):
    from ibhics.cluster import registry

    def unexpected_pool(**kwargs):
        raise AssertionError("single-node read must not create a pool")

    monkeypatch.setattr(registry, "ThreadPoolExecutor", unexpected_pool)
    assert registry.read_members(["local"], str.upper) == ["LOCAL"]
    assert registry.read_members([], str.upper) == []


def test_static_compression_runs_outside_event_loop(tmp_path):
    (tmp_path / "app.js").write_bytes(b"var x = 1;" * 300)

    class CheckedFiles(ConsoleFiles):
        async def get_response(self, path, scope):
            self.event_thread = threading.get_ident()
            return await super().get_response(path, scope)

        def _compressed(self, response):
            assert threading.get_ident() != self.event_thread
            return super()._compressed(response)

    app = FastAPI()
    app.mount("/", CheckedFiles(directory=tmp_path))
    with TestClient(app) as client:
        assert client.get("/app.js").headers["content-encoding"] == "gzip"
