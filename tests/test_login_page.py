"""Public login contracts and redirect protection, independent of WebGL."""

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

STATIC = Path(__file__).parents[1] / "ibhics/manager/static"


class LoginParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []
        self.scripts = []
        self.script = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.tags.append((tag, attrs))
        if tag == "script":
            self.script = [attrs, ""]

    def handle_data(self, data):
        if self.script is not None:
            self.script[1] += data

    def handle_endtag(self, tag):
        if tag == "script":
            self.scripts.append(self.script)
            self.script = None


def page():
    result = LoginParser()
    result.feed((STATIC / "login.html").read_text())
    return result


def run_node(code):
    if not shutil.which("node"):
        pytest.skip("Node.js required for JavaScript contract checks")
    result = subprocess.run(["node", "-e", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_login_fields_and_autocomplete_contract():
    tags = page().tags
    ids = [attrs["id"] for _, attrs in tags if "id" in attrs]
    assert len(ids) == len(set(ids))
    assert {
        "login",
        "code-row",
        "error",
        "directory-hint",
        "sso-providers",
        "sso-code",
        "sso-error",
        "change",
        "error2",
    } <= set(ids)
    fields = [a for tag, a in tags if tag == "input"]
    assert [a["name"] for a in fields] == [
        "username",
        "password",
        "code",
        "code",
        "new",
        "confirm",
    ]
    assert [a["autocomplete"] for a in fields] == [
        "username",
        "current-password",
        "one-time-code",
        "one-time-code",
        "new-password",
        "new-password",
    ]


def test_local_resources_and_module_independence():
    parsed = page()
    for _, attrs in parsed.tags:
        for key in ("src", "href"):
            if key in attrs:
                assert not re.match(r"(?:[a-z]+:|//)", attrs[key], re.I)
    scripts = parsed.scripts
    plain = "\n".join(body for attrs, body in scripts if "type" not in attrs)
    assert 'document.getElementById("login").addEventListener("submit"' in plain
    assert 'document.getElementById("change").addEventListener("submit"' in plain
    assert 'document.getElementById("sso-code").addEventListener("submit"' in plain
    assert "import(" not in plain and "createScene" not in plain
    assert any(a.get("type") == "module" and a.get("src") == "login-scene.js" for a, _ in scripts)
    resources = [a.get("href") for t, a in parsed.tags if t == "link"]
    assert resources == ["login.css"]
    for attrs, body in scripts:
        if attrs.get("type") == "importmap":
            assert all(v.startswith("./") for v in json.loads(body)["imports"].values())
    for name in ("login.css", "login-scene.js", "scene-kit.js"):
        source = (STATIC / name).read_text()
        assert not re.search(r"(?:https?:)?//[\w.-]+\.[a-z]{2,}", source, re.I)
    assert "fetch(" not in (STATIC / "login-scene.js").read_text()


def test_next_rejects_cross_origin_paths():
    script = next(body for _, body in page().scripts if "const next =" in body)
    next_source = script[script.index("const next =") : script.index("const post =")]
    run_node(
        "const assert=require('node:assert/strict');let location={};"
        + next_source
        + r"""
for(const [target,expected] of [
  ['//evil.example','/'], ['/\\evil.example','/'],
  ['https://evil.example','/'], ['/home?view=compute','/home?view=compute'],
  ['','/'], [' /bad','/'], ['/\n/evil.example','/']
]) {
  location.search='?next='+encodeURIComponent(target);next();
  assert.equal(location.href,expected,target);
}
"""
    )


def test_theme_storage_failure_and_default():
    source = page().scripts[0][1]
    run_node(
        "const assert=require('node:assert/strict');"
        + "const document={documentElement:{dataset:{}}};let localStorage={getItem:()=>null};"
        + source
        + "assert.equal(document.documentElement.dataset.theme,'dark');"
        + "localStorage.getItem=()=>{throw Error('blocked');};"
        + source
        + "assert.equal(document.documentElement.dataset.theme,'dark');"
        + "localStorage.getItem=()=>'light';"
        + source
        + "assert.equal(document.documentElement.dataset.theme,'light');"
    )
