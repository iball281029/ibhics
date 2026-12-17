"""Deterministic recovery guidance and compatibility at API boundaries."""

import asyncio
import json
import re
from dataclasses import asdict

import pytest
import test_settings
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel

from ibhics.hypervisor import InvalidState
from ibhics.manager.errors import _handler, install_driver_errors
from ibhics.manager.fixes import RULES, explain, with_help
from ibhics.manager.schemas import DeployOut, ImportJobOut, JobOut, MigrationOut


@pytest.fixture(name="env")
def error_env(tmp_path):
    return test_settings.env.__wrapped__(tmp_path)


@pytest.mark.parametrize("rule", RULES, ids=lambda r: r.code)
def test_catalog_examples(rule):
    result = explain(rule.example)
    assert result["code"] == rule.code
    assert result["title"] and result["cause"] and result["steps"]
    assert len(result["steps"]) >= 2
    assert explain(InvalidState(rule.example)) == result
    result["steps"].clear()
    assert explain(rule.example)["steps"]


@pytest.mark.parametrize("status", [401, 403, 404, 422, 502, 503, None, 500])
def test_fallback(status):
    result = explain("unrecognized error", status)
    assert result["title"] and result["cause"] and len(result["steps"]) >= 2
    assert result["code"] == (f"http_{status}" if status else "unknown")


def test_fixes_are_safe_and_api_route_exists(env):
    client = env[0]
    for rule in RULES:
        fix = explain(rule.example)["fix"]
        if fix is None:
            continue
        assert fix["kind"] in {"navigate", "api"}
        if fix["kind"] == "navigate":
            assert fix["hash"] in {
                "#cluster",
                "#storage",
                "#tasks",
                "#backup",
                "#migrate",
                "#network",
                "#containers",
                "#system",
            }
        else:
            assert fix["method"] == "POST"
            if rule.code == "migration_certificate_missing":
                assert fix["body"] == {}
                assert re.fullmatch(r"/cluster/migration-tls/nodes/[\w.-]+/enroll", fix["path"])
                route = "/api/v1/cluster/migration-tls/nodes/{name}/enroll"
            else:
                assert fix["body"] == {"on": False}
                assert re.fullmatch(r"/nodes/[\w.-]+/maintenance", fix["path"])
                route = "/api/v1/nodes/{name}/maintenance"
            assert "post" in client.app.openapi()["paths"][route]
    # The offered action still passes through the existing admin-only guard.
    from test_settings import browser

    viewer = browser(env, "viewer")
    response = viewer.post("/api/v1/nodes/local/maintenance", json={"on": False})
    assert response.status_code == 403
    assert response.json()["help"]


@pytest.mark.parametrize("node", ["n1", "compute-2.example", "NODE_3"])
def test_migration_certificate_fix_names_node(node):
    help = explain(f"node.migration_cert_missing: Migration certificate missing on node {node}: CA")
    assert help["fix"] == {
        "kind": "api",
        "label": "Fix it · Issue certificates",
        "method": "POST",
        "path": f"/cluster/migration-tls/nodes/{node}/enroll",
        "body": {},
    }
    assert "Press Fix it" in help["steps"][1]


@pytest.mark.parametrize(
    "detail",
    [
        "node.migration_cert_missing",
        "no migration CA signer reachable",
        "different migration CAs found",
        "Migration certificate missing on node n1/../../bad",
        "Migration certificate missing on node ..",
        'Migration certificate missing on node n1" onclick=bad',
    ],
)
def test_migration_certificate_fix_without_safe_node_opens_cluster(detail):
    assert explain(detail)["fix"]["hash"] == "#cluster"


def test_domain_handler_preserves_detail_exactly():
    text = "mixed\ntext 'with' \"quotes\" ไทย"
    response = asyncio.run(_handler(409, "prefix: ")(None, InvalidState(text)))
    body = json.loads(response.body)
    assert body["detail"] == "prefix: " + text
    assert body["help"]["steps"]


def test_http_and_validation_detail_unchanged():
    app = FastAPI()
    install_driver_errors(app)

    @app.get("/http")
    def http():
        raise HTTPException(403, {"reason": "denied"}, headers={"X-Test": "kept"})

    class Input(BaseModel):
        value: int

    @app.post("/validate")
    def validate(body: Input):
        return body

    client = TestClient(app)
    response = client.get("/http")
    assert response.json()["detail"] == {"reason": "denied"}
    assert response.headers["X-Test"] == "kept"
    assert response.json()["help"]["code"] == "http_403"
    response = client.post("/validate", json={"value": "invalid"})
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "value"]
    assert response.json()["detail"][0]["input"] == "invalid"
    assert response.json()["help"]["code"] == "http_422"


@pytest.mark.parametrize("model", [DeployOut, MigrationOut, JobOut, ImportJobOut])
def test_failed_job_response_models(model):
    # Synthesize only unrelated required fields; validation executes the real serializer hook.
    values = {}
    for name, field in model.model_fields.items():
        if field.is_required():
            values[name] = (
                False
                if field.annotation is bool
                else 0
                if field.annotation in (int, float)
                else "example"
            )
    values.update(state="failed", error="pool 'data' on n1 has no room for 80 GB")
    output = model(**values).model_dump()
    assert output["error"] == values["error"]
    assert output["help"]["code"] == "storage_full"
    values["state"] = "done"
    assert model(**values).help is None


def test_replication_history_is_enriched_without_mutation():
    data = {
        "state": "failed",
        "error": "conversion failed: qemu-img",
        "history": [
            {"state": "failed", "error": "cannot connect to esxi"},
            {"state": "done"},
        ],
    }
    result = with_help(data)
    assert "help" not in data and "help" not in data["history"][0]
    assert result["help"]["code"] == "conversion"
    assert result["history"][0]["help"]["code"] == "source_unreachable"
    assert "help" not in result["history"][1]


def test_explain_without_ai_license_or_provider(env):
    client = env[0]
    assistant = client.app.state.assistant
    assert not assistant.enabled
    from test_settings import browser

    viewer = browser(env, "viewer")
    response = viewer.post(
        "/api/v1/assistant/explain",
        json={
            "error": "conversion failed: qemu-img",
            "context": "Import job 123",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["code"] == "conversion"
    assert response.headers["Cache-Control"] == "no-store"
    assert viewer.post("/api/v1/assistant/explain", json={"error": "x" * 16001}).status_code == 422


def test_replication_view_uses_help(env):
    import inspect

    from ibhics.manager.replications import ReplicationJob

    # Use actual view without creating a worker or contacting a source.
    manager = env[0].app.state.replications
    required = inspect.signature(ReplicationJob).parameters
    values = {
        name: "example"
        for name, value in required.items()
        if value.default is inspect.Parameter.empty
    }
    job = ReplicationJob(**values)
    job.state = "failed"
    job.error = "conversion failed: test"
    before = asdict(job)
    assert manager.view(job)["help"]["code"] == "conversion"
    assert asdict(job) == before


def test_remote_relay_ignores_additive_help():
    import httpx

    from ibhics.cluster.remote import AgentClient, RemoteDriver

    detail = "exact original detail\nไทย"
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            409,
            json={"detail": detail, "help": explain(detail)},
            request=request,
        )
    )
    with httpx.Client(base_url="http://agent.invalid", transport=transport) as http:
        driver = RemoteDriver(AgentClient("http://agent.invalid", "test-only", http=http))
        with pytest.raises(InvalidState) as error:
            driver.start_vm("example")
        assert str(error.value) == detail


@pytest.mark.parametrize(
    "model,manager_name,path",
    [
        (DeployOut, "deploys", "/deploys"),
        (MigrationOut, "migrations", "/migrations"),
        (JobOut, "backups", "/backup/jobs"),
        (ImportJobOut, "imports", "/migrate/jobs"),
    ],
)
def test_failed_job_list_endpoints(env, monkeypatch, model, manager_name, path):
    from dataclasses import make_dataclass

    values = {}
    for name, field in model.model_fields.items():
        if field.is_required():
            values[name] = (
                False
                if field.annotation is bool
                else 0
                if field.annotation in (int, float)
                else "example"
            )
    values.update(state="failed", error="conversion failed: test")
    job_type = make_dataclass("FailedJob", list(values))
    job = job_type(**values)
    monkeypatch.setattr(getattr(env[0].app.state, manager_name), "jobs", lambda: [job])
    response = env[0].get("/api/v1" + path)
    assert response.status_code == 200, response.text
    assert response.json()[0]["error"] == values["error"]
    assert response.json()[0]["help"]["code"] == "conversion"


def test_failed_container_command_endpoint_has_help(env, monkeypatch):
    from ibhics.hypervisor.containers import ContainerSpec

    client = env[0]
    backend = client.app.state.cluster.members()[0].driver.containers()
    backend.create(ContainerSpec("help-test"))
    output = {"output": "permission denied", "offset": 17, "done": True, "code": 1}
    monkeypatch.setattr(backend, "exec_read", lambda *args: output)
    response = client.get("/api/v1/containers/help-test/jobs/example")
    assert response.status_code == 200, response.text
    for key, value in output.items():
        assert response.json()[key] == value
    assert response.json()["help"]["code"] == "permission"
    assert "help" not in output


def test_manager_validation_adds_help_without_exposing_secrets(env):
    client = env[0]
    secret = "do-not-echo-this-invalid-password"
    response = client.post("/api/v1/auth/login", json={"password": secret})
    assert response.status_code == 422
    assert response.json()["detail"] == "Invalid request fields"
    assert secret not in response.text
    assert response.json()["help"]["code"] == "http_422"
    response = client.post("/api/v1/assistant/explain", json={})
    assert response.json()["help"]["code"] == "http_422"
    assert isinstance(response.json()["detail"], list)
