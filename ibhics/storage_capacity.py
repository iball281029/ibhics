"""Read-only LVM capacity telemetry, including PVs already used by storage."""

from .hypervisor.cache_guard import command, rows
from .storage_create import NAME


def node_capacity(name, run=command):
    import re

    if not re.fullmatch(NAME, name):
        raise ValueError("Invalid Virtual Storage name")
    vg = "ibhv-" + name
    options = ["--reportformat", "json", "--units", "b", "--nosuffix", "-o"]
    pvs = rows(run(["pvs", *options, "pv_name,vg_name,pv_size,pv_missing"]), "pv")
    lvs = rows(run(["lvs", *options, "lv_name,segtype,lv_size", vg]), "lv")
    thin = [r for r in lvs if r["lv_name"] == "thin" and r["segtype"] == "thin-pool"]
    if len(thin) != 1:
        raise ValueError("Virtual Storage thin pool is unavailable")
    physical = [r for r in pvs if r["vg_name"] == vg]
    if not physical or any(r["pv_missing"] not in ("0", "no", "") for r in physical):
        raise ValueError("Virtual Storage PV telemetry is incomplete")
    # Kernel names (sda/sdb...) can change across reboots, so the PVs selected at
    # creation time are not trusted: data PVs are the ones backing the thin data LV.
    segments = rows(run(["lvs", "-a", "--reportformat", "json", "-o", "lv_name,devices", vg]), "lv")
    data = set()
    for row in segments:
        if row["lv_name"].strip("[]") in ("thin_tdata", "thin_tdata_corig"):
            for device in row.get("devices", "").split(","):
                path = re.sub(r"\(\d+\)$", "", device.strip())
                if path.startswith("/dev/"):
                    data.add(path)
    sizes = {r["pv_name"]: float(r["pv_size"]) / 1024**3 for r in physical}
    if not data or not data <= set(sizes):
        raise ValueError("Virtual Storage data PVs are unknown")
    return {
        "pvs_gib": sizes,
        "data_gib": sum(sizes[p] for p in data),
        "thin_mib": int(float(thin[0]["lv_size"]) / 1024**2),
    }
