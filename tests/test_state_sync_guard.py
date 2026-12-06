"""Every manager state file must reach the standby manager, or a takeover loses it.

balance.json, directory.json and sso.json were once missing: Auto balance settings and
AD/SSO sign-in vanished when the manager moved to the other node."""

import re
from argparse import Namespace
from pathlib import Path

from ibhics.manager.__main__ import _state_files

MANAGER = Path(__file__).resolve().parents[1] / "ibhics" / "manager"
# Files that belong to one node on purpose.
NODE_LOCAL = {
    "pool-labels.json",  # names this node's own pools
    "initial-admin-password",  # first-boot secret, shown once on the node
}


def test_every_manager_state_file_is_synced(tmp_path):
    args = Namespace(
        state_file=tmp_path / "state.json",
        backup_state_file=tmp_path / "backup.json",
        users_file=tmp_path / "users.json",
        groups_file=tmp_path / "groups.json",
        migrate_state_file=tmp_path / "migrate.json",
    )
    synced = {p.name for p in _state_files(args)}
    found = set()
    pattern = re.compile(r'with_name\("([\w.-]+\.(?:json|key|sqlite3))"\)')
    for source in MANAGER.glob("*.py"):
        found |= set(pattern.findall(source.read_text()))
    missing = sorted(found - synced - NODE_LOCAL)
    assert not missing, f"add to _state_files (or NODE_LOCAL with a reason): {missing}"


def test_new_identity_and_balance_files_are_synced(tmp_path):
    args = Namespace(
        state_file=tmp_path / "state.json",
        backup_state_file=tmp_path / "backup.json",
        users_file=tmp_path / "users.json",
        groups_file=tmp_path / "groups.json",
        migrate_state_file=tmp_path / "migrate.json",
    )
    files = set(_state_files(args))
    for name in ("balance.json", "directory.json", "sso.json"):
        assert tmp_path / name in files


def test_error_help_has_english_for_every_rule_and_thai_for_ib():
    from ibhics.manager.fixes import RULES, explain
    from ibhics.manager.fixes_en import EN

    assert {r.code for r in RULES} <= set(EN)
    for status in (401, 403, 404, 422, 502, 503, None):
        assert explain("zz unmatched zz", status)["code"] in EN
    help = explain("Samba unavailable on n2; run: apt install samba")
    assert help["title"].startswith("This node has no Samba")
    assert help["th"]["title"].startswith("Node ยังไม่มี Samba")
    assert help["fix"]["label"] == "Fix it · Open the related page"
