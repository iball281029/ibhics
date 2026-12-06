"""Writeback preflight must happen before erasing any selected device."""

import json
from types import SimpleNamespace

import pytest

from ibhics.hypervisor import cache_guard, hybrid
from ibhics.hypervisor.base import PoolSpec, PoolType
from ibhics.hypervisor.libvirt_driver import LibvirtDriver


@pytest.mark.parametrize("action", ["create", "add"])
def test_libvirt_writeback_rejects_before_clear_disks(action):
    driver = object.__new__(LibvirtDriver)
    erased, commands = [], []
    driver.clear_disks = erased.append
    driver._pool_names = lambda: []
    driver._pool = lambda _: SimpleNamespace(
        XMLDesc=lambda _: (
            '<pool type="fs"><name>test</name><source><device path="/dev/ibhc-test/data"/>'
            '<format type="xfs"/></source><target><path>/pools/test</path></target></pool>'
        )
    )

    def run(args):
        commands.append(args)
        assert args[0] == "lsblk"
        return json.dumps({"blockdevices": [{"name": "ssd", "type": "disk"}]})

    driver.lvm = run
    with pytest.raises(ValueError, match="Writeback with one SSD"):
        if action == "create":
            driver.create_pool(
                PoolSpec(
                    "test",
                    PoolType.DISK,
                    devices=["/dev/hdd"],
                    cache_devices=["/dev/ssd"],
                    cache_mode="writeback",
                    confirm_wipe=True,
                )
            )
        else:
            driver.pool_cache("test", "add", ["/dev/ssd"], "writeback")
    assert not erased
    assert all(c[0] == "lsblk" for c in commands)


@pytest.mark.parametrize("degraded", [False, True])
def test_writeback_requires_healthy_mirror(degraded):
    mutations = []

    def run(args):
        if args[0] == "lsblk":
            return '{"blockdevices":[{"name":"md0","type":"raid1"}]}'
        if args[0] == "mdadm":
            return (
                "Raid Level : raid1\nRaid Devices : 2\nFailed Devices : 0\n"
                f"Active Devices : {1 if degraded else 2}\n"
                f"State : {'degraded' if degraded else 'clean'}\n"
            )
        if args[0] == "lvs":
            return "1000000"
        mutations.append(args)
        return ""

    if degraded:
        with pytest.raises(ValueError, match="Writeback with one SSD"):
            hybrid.build(run, "test", ["/dev/hdd"], ["/dev/md0"], "writeback", None)
        assert not mutations
    else:
        hybrid.build(run, "test", ["/dev/hdd"], ["/dev/md0"], "writeback", None)
        assert any("--cachemode" in c and "writeback" in c for c in mutations)


def test_two_linear_ssds_are_not_a_mirror():
    def run(_):
        return '{"blockdevices":[{"name":"ssd","type":"disk"}]}'

    with pytest.raises(ValueError, match="Writeback with one SSD"):
        cache_guard.require_writeback_redundancy(run, ["/dev/ssd1", "/dev/ssd2"])
