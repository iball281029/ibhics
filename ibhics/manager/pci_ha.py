"""Remap saved HA device identities without contacting the failed node."""

import json
import uuid
import xml.etree.ElementTree as ET

from ..hypervisor.base import InvalidState
from ..hypervisor.domain_xml import apply_hostdevs_xml
from ..hypervisor.pci import check


def has_hostdevs(definition: str) -> bool:
    if definition.lstrip().startswith("{"):
        return bool(json.loads(definition).get("hostdevs"))
    return ET.fromstring(definition).find("devices/hostdev") is not None


def remap_definition(definition: str, requirements: list[dict], catalog: dict) -> str:
    def assign(index, mapped, used, slots):
        if index == len(requirements):
            try:
                check(mapped, catalog)
                return mapped
            except InvalidState:
                return None
        requirement = requirements[index]
        config = requirement["config"]
        source_slot = config["address"].rsplit(".", 1)[0]
        for d in catalog["devices"]:
            if (
                d["eligibility"] != "ready"
                or d["vendor"] != requirement["vendor"]
                or d["device"] != requirement["device"]
                or (config["kind"] == "pci" and d["address"] in used)
                or (source_slot in slots and d["address"].rsplit(".", 1)[0] != slots[source_slot])
                or (
                    config["kind"] == "mdev"
                    and not any(
                        p["id"] == config["mdev_type"] and p["available_instances"] > 0
                        for p in d["mdev_types"]
                    )
                )
            ):
                continue
            new = {**config, "address": d["address"]}
            new_slots = dict(slots)
            new_used = set(used)
            if config["kind"] == "pci":
                new_used.add(d["address"])
                new_slots[source_slot] = d["address"].rsplit(".", 1)[0]
            else:
                new["mdev_uuid"] = str(uuid.uuid4())
            result = assign(index + 1, [*mapped, new], new_used, new_slots)
            if result is not None:
                return result
        return None

    mapped = assign(0, [], set(), {})
    if mapped is None:
        identities = ", ".join(
            f"{r['vendor']}:{r['device']} / {r['config'].get('mdev_type', 'PCI')}"
            for r in requirements
        )
        raise InvalidState(f"no matching ready passthrough {identities}")
    if definition.lstrip().startswith("{"):
        data = json.loads(definition)
        data["hostdevs"] = mapped
        return json.dumps(data)
    from ..hypervisor.libvirt_driver import _spec_from_xml

    spec = _spec_from_xml(definition)
    spec.hostdevs = mapped
    root = ET.fromstring(definition)
    apply_hostdevs_xml(root, spec)
    return ET.tostring(root, encoding="unicode")
