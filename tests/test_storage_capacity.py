"""Live capacity probes use only LVM reports and exclude cache at aggregation."""

import json

import pytest

from ibhics.storage_capacity import node_capacity


@pytest.mark.parametrize("missing,pool", [(False, True), (True, True), (False, False)])
def test_live_pv_and_thin_capacity(missing, pool):
    calls = []

    def run(args):
        calls.append(args)
        if args[0] == "pvs":
            return json.dumps(
                {
                    "report": [
                        {
                            "pv": [
                                {
                                    "pv_name": path,
                                    "vg_name": "ibhv-test",
                                    "pv_size": str(size * 1024**3),
                                    "pv_missing": "1" if missing else "0",
                                }
                                for path, size in [("/dev/sdb", 100), ("/dev/sdc", 20)]
                            ]
                        }
                    ]
                }
            )
        if "-a" in args:
            # Cached thin data on sdb; sdc holds cache_cvol only. Names are the
            # current kernel names, not the ones recorded at creation.
            return json.dumps(
                {
                    "report": [
                        {
                            "lv": [
                                {"lv_name": "[cache_cvol]", "devices": "/dev/sdc(0)"},
                                {"lv_name": "[thin_tdata]", "devices": "thin_tdata_corig(0)"},
                                {"lv_name": "[thin_tdata_corig]", "devices": "/dev/sdb(512)"},
                                {"lv_name": "[thin_tmeta]", "devices": "/dev/sdc(9)"},
                            ]
                        }
                    ]
                }
            )
        return json.dumps(
            {
                "report": [
                    {
                        "lv": [
                            {
                                "lv_name": "thin",
                                "segtype": "thin-pool",
                                "lv_size": str(81 * 1024**3),
                            },
                        ]
                        if pool
                        else []
                    }
                ]
            }
        )

    if missing or not pool:
        with pytest.raises(ValueError, match="unavailable|incomplete"):
            node_capacity("test", run)
    else:
        assert node_capacity("test", run) == {
            "pvs_gib": {"/dev/sdb": 100, "/dev/sdc": 20},
            "data_gib": 100,
            "thin_mib": 81 * 1024,
        }
    assert all(c[0] in ("pvs", "lvs") for c in calls)


def test_capacity_agent_endpoint_requires_authentication(monkeypatch):
    from fastapi.testclient import TestClient

    from ibhics.agent.app import create_agent_app
    from ibhics.cluster.topology import NodeRole
    from ibhics.hypervisor.fake import FakeDriver

    calls = []
    expected = {"pvs_gib": {"/dev/sdb": 100}, "thin_mib": 81 * 1024}

    def probe(name):
        calls.append(name)
        return expected

    monkeypatch.setattr("ibhics.storage_capacity.node_capacity", probe)
    client = TestClient(create_agent_app("node1", NodeRole.COMPUTE, "test-token", FakeDriver()))
    url = "/agent/v1/virtual-storage/capacity/virtualstorage"
    assert client.get(url).status_code == 401
    assert not calls
    response = client.get(url, headers={"X-Ibhics-Token": "test-token"})
    assert response.status_code == 200 and response.json() == expected
    assert calls == ["virtualstorage"]
