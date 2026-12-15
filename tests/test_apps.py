"""ibHiCS Apps phase 1: a Docker image or Compose file as a managed container."""

import json

import pytest

from ibhics.hypervisor.containers import ContainerSpec, app_compose, catalog, first_boot_script


def spec(**app):
    return ContainerSpec(name="web", template="app:image", app=app)


def test_image_app_validates_and_turns_nesting_on():
    s = spec(image="nginx:1.27", ports=[80, 8080], env={"TZ": "Asia/Bangkok"}, data_path="/data")
    s.validate()
    assert s.nesting is True
    compose = json.loads(app_compose(s.app))["services"]["app"]
    assert compose == {
        "image": "nginx:1.27",
        "restart": "unless-stopped",
        "ports": ["80:80", "8080:8080"],
        "environment": {"TZ": "Asia/Bangkok"},
        "volumes": ["/srv/app-data:/data"],
    }


@pytest.mark.parametrize(
    "app",
    [
        {},
        {"image": "nginx", "compose": "services: {}"},
        {"image": "-bad"},
        {"image": "nginx; rm -rf /"},
        {"image": "nginx", "ports": [0]},
        {"image": "nginx", "ports": list(range(1, 12))},
        {"image": "nginx", "env": {"1BAD": "x"}},
        {"image": "nginx", "data_path": "relative"},
        {"compose": "version: 3"},
    ],
)
def test_bad_apps_are_refused(app):
    with pytest.raises(ValueError):
        spec(**app).validate()


def test_app_settings_need_the_app_template():
    with pytest.raises(ValueError):
        ContainerSpec(name="web", template="debian-13", app={"image": "nginx"}).validate()


def test_first_boot_writes_compose_quoted_and_starts_it():
    s = spec(image="wordpress", ports=[80], env={"WORDPRESS_DB_PASSWORD": "it's $secret"})
    s.validate()
    script = first_boot_script(s)
    assert "docker.io docker-compose" in script
    assert "/opt/ibhics-app/docker-compose.yml" in script
    assert "docker-compose up -d" in script
    assert "'\"'\"'" in script  # the single quote in the value is shell-quoted


def test_compose_app_is_written_as_given():
    text = "services:\n  web:\n    image: nginx\n"
    s = spec(compose=text)
    s.validate()
    assert app_compose(s.app) == text


def test_public_view_hides_values_and_compose():
    s = spec(image="mariadb", env={"MARIADB_ROOT_PASSWORD": "pw"})
    public = s.public()
    assert public["app"]["env"] == ["MARIADB_ROOT_PASSWORD"]
    assert "pw" not in json.dumps(public)
    assert (
        spec(compose="services: {a: {image: x, environment: [P=pw]}}").public()["app"]["compose"]
        is True
    )


def test_old_containers_load_without_app():
    data = ContainerSpec(name="old", template="debian-13").public()
    data.pop("app")
    assert ContainerSpec(**data).app == {}


def test_catalog_offers_the_app_template():
    assert any(t["id"] == "app:image" and t["kind"] == "app" for t in catalog())


def test_api_create_passes_app_and_hides_env_on_validation_error():
    from fastapi.testclient import TestClient

    from ibhics.hypervisor.fake import FakeDriver
    from ibhics.manager.app import create_app

    client = TestClient(create_app(FakeDriver(demo_console=False)))
    bad = client.post(
        "/api/v1/containers",
        json={"name": "web", "template": "app:image", "app": {"image": "nginx", "env": {"A": 5}}},
    )
    assert bad.status_code == 422
    ok = client.post(
        "/api/v1/containers",
        json={
            "name": "web",
            "template": "app:image",
            "app": {"image": "nginx", "ports": [80], "env": {"PW": "s3cret-value"}},
        },
    )
    assert ok.status_code == 202, ok.text
    refused = client.post(
        "/api/v1/containers",
        json={"name": "web2", "template": "app:image", "app": {"image": "bad image"}},
    )
    assert refused.status_code in (400, 409, 422)
    assert "s3cret" not in refused.text


def test_nesting_keeps_generated_profile_after_nesting_conf():
    from ibhics.hypervisor.containers import lxc_config

    s = spec(image="nginx")
    s.validate()
    text = lxc_config(s, lambda net: "br0")
    include = text.index("nesting.conf")
    assert text.rindex("lxc.apparmor.profile = generated") > include
    assert "mount options=(rw, rbind)," in text


def test_compose_ports_for_open_links():
    from ibhics.hypervisor.containers import compose_ports

    text = (
        "services:\n  web:\n    image: wordpress\n    ports: [\"80:80\", '8443:443/tcp']\n"
        '  admin:\n    image: x\n    ports:\n      - 127.0.0.1:81:81\n      - "9000:9000"\n'
        "    environment:\n      - TIME=12:30\n"
    )
    assert compose_ports(text) == [80, 8443, 81, 9000]
    assert spec(compose=text).public()["app"]["ports"] == [80, 8443, 81, 9000]


def test_docker_bridge_addresses_are_hidden():
    from ibhics.hypervisor.containers import _docker_bridge

    assert _docker_bridge("172.17.0.1") and _docker_bridge("172.18.0.1")
    assert not _docker_bridge("172.16.12.175") and not _docker_bridge("172.17.5.1")
    assert not _docker_bridge("10.0.0.1")


def test_public_view_of_a_remote_public_spec_is_stable():
    first = spec(compose='services:\n  web:\n    image: nginx\n    ports: ["8080:80"]\n').public()
    again = ContainerSpec(**first).public()
    assert again["app"]["compose"] is True and again["app"]["ports"] == [8080]
