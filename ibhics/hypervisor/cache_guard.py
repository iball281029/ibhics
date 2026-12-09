"""Bounded SSD cache monitoring. Never repair Virtual Storage below DRBD.

Unknown dirty counts, unknown PV ownership and failed probes are not permission to
remove storage. The forced missing-PV fallback requires a complete, disjoint map.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import subprocess
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)
FIELDS = (
    "lv_name,vg_name,segtype,lv_health_status,cache_mode,cache_dirty_blocks,devices,lv_attr,"
    "lv_uuid,cache_policy"
)
REPLACE = "Replace the SSD, then add the cache again in Storage."
WRITEBACK_ERROR = (
    "Writeback with one SSD can lose data if the SSD fails. "
    "Add a second SSD (mirrored) or use Writethrough."
)


def command(args):
    result = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=120 if args[0] in ("lvconvert", "lvchange", "vgreduce") else 15,
        stdin=subprocess.DEVNULL,
    )
    # smartctl uses bits 3..7 to report unhealthy media, with valid JSON on stdout.
    if result.returncode and not (args[0] == "smartctl" and result.stdout.strip().startswith("{")):
        raise RuntimeError(f"{args[0]}: {(result.stderr or result.stdout)[-500:]}")
    return result.stdout


def rows(raw, key):
    return [
        {k: str(v).strip() for k, v in row.items()}
        for report in json.loads(raw)["report"]
        for row in report.get(key, [])
    ]


def devices(row):
    return set(re.findall(r"(/dev/[^,()\s]+)\(\d+\)", row.get("devices", "")))


def cache_devices(lvs):
    return set().union(*(devices(r) for r in lvs if is_cache_lv(r)))


def is_cache_lv(row):
    return row.get("lv_name", "").strip("[]") in {
        "cache",
        "cache_cvol",
        "cache_cdata",
        "cache_cmeta",
    }


def mirrored_ssd(run, device):
    """Only a healthy RAID1 is a mirror; two linear SSD extents are not redundancy."""
    try:
        facts = json.loads(run(["lsblk", "-J", "-o", "NAME,TYPE", device]))["blockdevices"]
        if len(facts) != 1 or facts[0]["type"] != "raid1":
            return False
        detail = run(["mdadm", "--detail", device])
        facts = dict(re.findall(r"^\s*([^:\n]+?)\s*:\s*([^\n]+)", detail, re.M))
        count = int(facts.get("Raid Devices", "0"))
        return (
            facts.get("Raid Level") == "raid1"
            and count >= 2
            and int(facts.get("Active Devices", "0")) == count
            and int(facts.get("Failed Devices", "1")) == 0
            and "degraded" not in facts.get("State", "degraded")
        )
    except (RuntimeError, ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired):
        return False


def require_writeback_redundancy(run, paths):
    if not paths or not all(mirrored_ssd(run, path) for path in paths):
        raise ValueError(WRITEBACK_ERROR)


def drbd_state(run, resource, *, allow_unassigned=False):
    """Resolve generated LINSTOR names by their lower LV, never by a guessed name."""
    text = run(["drbdadm", "status"])
    headers = list(re.finditer(r"^([A-Za-z0-9_.+-]+)\s+role:", text, re.M))
    vg = "ibhv-" + resource
    prefixes = ("/dev/" + vg + "/", "/dev/mapper/" + vg.replace("-", "--") + "-")
    matches = []
    for i, header in enumerate(headers):
        name = header.group(1)
        lower = run(["drbdadm", "sh-ll-dev", name])
        if not any(path.startswith(prefixes) for path in lower.split()):
            continue
        section = text[header.end() : headers[i + 1].start() if i + 1 < len(headers) else len(text)]
        local = re.findall(r"^\s*(?:volume:\d+\s+)?disk:(\w+)", section, re.M)
        peers = re.findall(r"peer-disk:(\w+)", section)
        # Diskless witness does not count as a durable copy. A failed connection
        # anywhere in the resource means the abbreviated status is insufficient.
        connected = not re.search(r"connection:(?!Connected\b)\w+", section)
        peer = bool(peers) and all(p in ("UpToDate", "Diskless") for p in peers)
        peer = peer and "UpToDate" in peers and connected
        disk = next(
            (d for d in local if d in ("Diskless", "Failed")), local[0] if local else "Unknown"
        )
        matches.append({"resource": name, "disk": disk, "peer_up_to_date": peer})
    if not matches:
        if allow_unassigned:
            return {"disk": "Unassigned", "peer_up_to_date": False, "resources": []}
        raise RuntimeError("No DRBD resource mapped to " + vg + "; peer safety is unknown")
    disk = next(
        (m["disk"] for m in matches if m["disk"] in ("Diskless", "Failed")), matches[0]["disk"]
    )
    return {
        "disk": disk,
        "peer_up_to_date": all(m["peer_up_to_date"] for m in matches),
        "resources": matches,
    }


class CacheGuard:
    def __init__(
        self,
        run=command,
        path=Path("/var/lib/ibhics/cache-guard.json"),
        recover=None,
        clock=time.time,
        sleep=time.sleep,
    ):
        self.run, self.path = run, Path(path) if path else None
        self.recover, self.clock, self.sleep = recover, clock, sleep
        self._lock = threading.RLock()
        self._pass = threading.Lock()
        self._state = {"caches": [], "actions": [], "checked_at": None, "error": None}
        self._smart = {}
        self._topology = {}
        if self.path:
            try:
                saved = json.loads(self.path.read_text())
                self._smart = saved.get("smart_history", {})
                self._topology = saved.get("cache_topology", {})
                self._state["actions"] = saved.get("actions", [])[-100:]
                self._state["caches"] = saved.get("caches", [])
            except (OSError, ValueError, TypeError):
                pass

    def snapshot(self):
        with self._lock:
            return copy.deepcopy(self._state)

    def _action(self, row, action, error=None):
        record = {"at": self.clock(), "vg": row["vg"], "action": action, "error": error}
        with self._lock:
            self._state["actions"] = (self._state["actions"] + [record])[-100:]
        row["last_action"] = record
        log.warning("cache-guard %s", record)

    def _smart_health(self, paths):
        warnings, errors = [], []
        physical = set()
        for path in paths:
            try:
                tree = json.loads(self.run(["lsblk", "-J", "-s", "-p", "-o", "NAME,TYPE", path]))

                def disks(nodes):
                    for node in nodes:
                        if node.get("type") == "disk":
                            physical.add(node["name"])
                        disks(node.get("children", []))

                disks(tree["blockdevices"])
            except (
                RuntimeError,
                ValueError,
                KeyError,
                TypeError,
                OSError,
                subprocess.TimeoutExpired,
            ) as exc:
                errors.append(f"Cannot resolve SSD hardware for {path}: {exc}")
        for path in sorted(physical or paths):
            try:
                data = json.loads(self.run(["smartctl", "-H", "-A", "-i", "-j", path]))
                if int(data.get("smartctl", {}).get("exit_status", 0)) & 7:
                    raise RuntimeError("SMART device query failed")
                if not any(
                    key in data
                    for key in (
                        "smart_status",
                        "nvme_smart_health_information_log",
                        "ata_smart_attributes",
                    )
                ):
                    raise RuntimeError("No SMART health data")
                nvme = data.get("nvme_smart_health_information_log", {})
                counters = {"media": int(nvme.get("media_errors", 0))}
                wear = int(nvme.get("percentage_used", 0))
                for attr in data.get("ata_smart_attributes", {}).get("table", []):
                    value = int((attr.get("raw") or {}).get("value", 0))
                    if attr.get("id") in (5, 187, 197, 198):
                        counters[str(attr["id"])] = value
                    if attr.get("name") in (
                        "Percent_Lifetime_Remain",
                        "SSD_Life_Left",
                        "Wear_Leveling_Count",
                        "Media_Wearout_Indicator",
                    ):
                        wear = max(wear, 100 - int(attr.get("value", 100)))
                    if attr.get("name") in (
                        "Percent_Lifetime_Used",
                        "Percentage_Used_Endurance_Indicator",
                    ):
                        wear = max(wear, value)
                identity = path + ":" + data.get("serial_number", "unknown")
                previous = self._smart.get(identity, {"counters": {}, "warning": False})
                increased = previous["warning"] or any(
                    v > previous["counters"].get(k, v) for k, v in counters.items()
                )
                self._smart[identity] = {"counters": counters, "warning": increased}
                if data.get("smart_status", {}).get("passed") is False or wear >= 90 or increased:
                    warnings.append(
                        f"{path}: SMART warning (wear {wear}%, media/reallocated counters)"
                    )
            except (RuntimeError, ValueError, TypeError, OSError, subprocess.TimeoutExpired) as exc:
                errors.append(f"SMART unavailable for {path}: {exc}")
        return warnings, errors

    def _cache_paths(self, vg, vgrows, pvs):
        """Resolve a disappeared cache PV only through recorded PV and LV UUIDs.

        LVM usually replaces a missing PV's path with [unknown]. A device name
        alone is not identity; require the same internal cache LV and PV UUID.
        Non-cache unknown extents are still rejected by _safe_missing.
        """
        paths = cache_devices(vgrows)
        missing = [p for p in pvs if p.get("pv_missing") in ("1", "yes", "missing")]
        current_ids = {r.get("lv_uuid") for r in vgrows if is_cache_lv(r) and r.get("lv_uuid")}
        if not missing:
            self._topology[vg] = [
                {"lv_uuid": r["lv_uuid"], "pv_uuid": p["pv_uuid"], "path": p["pv_name"]}
                for r in vgrows
                if is_cache_lv(r) and r.get("lv_uuid")
                for p in pvs
                if p.get("pv_uuid") and p.get("pv_name") in devices(r)
            ]
        else:
            for pv in missing:
                candidates = [
                    entry
                    for entry in self._topology.get(vg, [])
                    if entry["lv_uuid"] in current_ids and entry["pv_uuid"] == pv.get("pv_uuid")
                ]
                recorded = {entry["path"] for entry in candidates}
                if len(recorded) == 1:
                    path = recorded.pop()
                    if pv.get("pv_name", "").startswith("/dev/") and pv["pv_name"] != path:
                        continue
                    pv["pv_name"] = path
                    paths.add(path)
        return paths

    @staticmethod
    def _safe_missing(vgrows, pvs, cache_pvs):
        missing = {p["pv_name"] for p in pvs if p.get("pv_missing") in ("1", "yes", "missing")}
        origins = [
            r
            for r in vgrows
            if r["lv_name"].strip("[]") == "data_corig"
            or (r["lv_name"].strip("[]") == "data" and r.get("segtype") != "cache")
        ]
        data = set().union(*(devices(r) for r in origins))
        known = {p["pv_name"] for p in pvs if p.get("pv_missing") in ("0", "no", "")}
        # Do not infer ownership from [unknown], or remove a PV with any non-cache extent.
        exclusive = all(
            not (devices(r) & missing) and "unknown" not in r.get("devices", "").lower()
            for r in vgrows
            if not is_cache_lv(r) and r.get("segtype") != "cache"
        )
        return bool(data and data <= known and missing and missing <= cache_pvs and exclusive)

    def _writethrough(self, vg, row, dirty):
        """Drain through cleaner before switching, retaining the configured policy."""
        lv = f"{vg}/data"
        cleaning = dirty != 0
        policy = row.get("cache_policy")
        if cleaning and not policy:
            raise RuntimeError("Cannot flush safely without the original cache policy")
        try:
            if cleaning:
                self.run(["lvchange", "--cachepolicy", "cleaner", "-y", lv])
                for _ in range(60):
                    actual = rows(
                        self.run(["lvs", "-a", "--reportformat", "json", "-o", FIELDS, vg]), "lv"
                    )
                    data = [r for r in actual if r["lv_name"].strip("[]") == "data"]
                    if len(data) == 1 and data[0].get("cache_dirty_blocks") == "0":
                        break
                    self.sleep(2)
                else:
                    raise RuntimeError("Cache is still flushing; Writeback mode was not changed")
            self.run(["lvchange", "--cachemode", "writethrough", "-y", lv])
            after = rows(self.run(["lvs", "-a", "--reportformat", "json", "-o", FIELDS, vg]), "lv")
            actual = [r for r in after if r["lv_name"].strip("[]") == "data"]
            if (
                len(actual) != 1
                or actual[0].get("cache_mode") != "writethrough"
                or actual[0].get("cache_dirty_blocks") != "0"
            ):
                raise RuntimeError("Writethrough flush verification failed")
        finally:
            if cleaning:
                self.run(["lvchange", "--cachepolicy", policy, "-y", lv])

    def _inspect(self, row, vgrows, pvs):
        vg, lv = row["vg_name"], row["lv_name"].strip("[]")
        mode = row.get("cache_mode", "")
        try:
            dirty = int(row["cache_dirty_blocks"])
        except (KeyError, ValueError):
            dirty = None
        if lv != ("data" if vg.startswith("ibhc-") else "thin_tdata"):
            raise ValueError("Unexpected cache LV; automatic repair is not supported")
        paths = self._cache_paths(vg, vgrows, pvs)
        warnings, errors = self._smart_health(paths)
        result = {
            "vg": vg,
            "lv": lv,
            "pool": vg[5:],
            "kind": "local" if vg.startswith("ibhc-") else "virtual",
            "state": "degraded" if warnings else "ok",
            "mode": mode,
            "dirty_blocks": dirty,
            "warnings": warnings,
            "probe_errors": errors,
            "bypassed": False,
            "message": " ".join(warnings)
            + (
                " Plan SSD replacement. Use Writethrough until the SSD is replaced."
                if warnings
                else ""
            ),
            "last_action": None,
        }
        health = " ".join(
            r.get("lv_health_status", "") for r in vgrows if is_cache_lv(r) or r is row
        ).lower()
        missing = [p for p in pvs if p.get("pv_missing") in ("1", "yes", "missing")]
        failed = bool(missing or any(s in health for s in ("fail", "partial", "refresh", "check")))
        mapper = vg.replace("-", "--") + "-" + lv.replace("-", "--")
        try:
            status = self.run(["dmsetup", "status", "--noflush", mapper])
            failed |= bool(re.search(r"\b(Fail|Error|ro|needs_check)\b", status, re.I))
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            result["probe_errors"].append(str(exc))
        if failed:
            result.update(state="failed", message=REPLACE)
        if result["kind"] == "virtual":
            remedy = (
                "Replace the SSD and rebuild this node's replica from a healthy DRBD peer. "
                "SSD thin metadata may also be lost; do not force uncache."
            )
            if failed:
                result["message"] = remedy
            try:
                result["drbd"] = drbd_state(
                    self.run,
                    vg[5:],
                    # A newly added satellite can have a cached provider without
                    # any thin volumes yet. Failed probes still propagate.
                    allow_unassigned=not any(r.get("segtype") == "thin" for r in vgrows),
                )
                if result["drbd"]["disk"] in ("Diskless", "Failed"):
                    result["state"] = "failed"
                    result["message"] = remedy + (
                        " node นี้อ่านเขียนผ่าน node อีกตัวอยู่"
                        if result["drbd"]["peer_up_to_date"]
                        else " Local disk unavailable; verify peer connectivity and quorum."
                    )
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                result["probe_errors"].append(str(exc))
            if warnings and mode == "writeback":
                result["message"] += " Switch to Writethrough after reviewing the DRBD peer."
            return result
        if failed:
            if mode != "writethrough" and dirty != 0:
                result["message"] = (
                    "Critical: dirty or unknown Writeback data may exist only on the SSD. "
                    "Do not detach or force removal. Restore the SSD or recover from backup "
                    "with an operator before replacing the cache."
                )
                return result
            origins = [r for r in vgrows if r["lv_name"].strip("[]") == "data_corig"]
            if any(r.get("lv_health_status") for r in origins):
                result["message"] += " Data origin is unhealthy; operator required."
                return result
            # Missing origin/data PVs must never trigger even the initial uncache.
            if missing and not self._safe_missing(vgrows, pvs, paths):
                result["message"] += (
                    " Cannot prove missing PVs belong only to cache; operator required."
                )
                return result
            try:
                try:
                    self.run(["lvconvert", "--uncache", "--force", "-y", f"{vg}/data"])
                except RuntimeError:
                    if not self._safe_missing(vgrows, pvs, paths):
                        raise
                    self.run(["lvconvert", "--splitcache", "--force", "-y", f"{vg}/data"])
                    # Re-read immediately before the VG-wide force operation. A data
                    # PV can fail while splitcache runs; the earlier map is no longer
                    # sufficient authority to remove every currently missing PV.
                    fresh_lvs = rows(
                        self.run(["lvs", "-a", "--reportformat", "json", "-o", FIELDS, vg]), "lv"
                    )
                    fresh_pvs = rows(
                        self.run(
                            [
                                "pvs",
                                "--reportformat",
                                "json",
                                "-o",
                                "pv_name,vg_name,pv_missing,pv_uuid",
                            ]
                        ),
                        "pv",
                    )
                    fresh_pvs = [p for p in fresh_pvs if p["vg_name"] == vg]
                    known_ids = {p.get("pv_uuid"): p["pv_name"] for p in pvs if p.get("pv_uuid")}
                    for pv in fresh_pvs:
                        if pv.get("pv_uuid") in known_ids and not pv["pv_name"].startswith("/dev/"):
                            pv["pv_name"] = known_ids[pv["pv_uuid"]]
                    if not self._safe_missing(fresh_lvs, fresh_pvs, paths):
                        raise RuntimeError(
                            "Missing PV ownership changed; refusing forced VG repair"
                        ) from None
                    self.run(["vgreduce", "--removemissing", "--force", "-y", vg])
                # A command's exit code alone is insufficient proof that data is active.
                after = rows(
                    self.run(["lvs", "-a", "--reportformat", "json", "-o", FIELDS, vg]), "lv"
                )
                data = [r for r in after if r["lv_name"].strip("[]") == "data"]
                if (
                    len(data) != 1
                    or data[0]["segtype"] == "cache"
                    or data[0].get("lv_health_status")
                    or data[0].get("lv_attr", "")[4:5] != "a"
                ):
                    raise RuntimeError("Cache bypass verification failed; inspect data LV")
                result["bypassed"] = True
                result["message"] = "Running on HDD. " + REPLACE
                self._action(result, "bypassed")
                if self.recover:
                    try:
                        self.recover()
                    except Exception as exc:
                        self._action(result, "vm_recovery_failed", str(exc))
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                self._action(result, "bypass_failed", str(exc))
                result["message"] += " Automatic bypass failed; inspect LVM before retrying."
        elif warnings and mode == "writeback":
            try:
                self._writethrough(vg, row, dirty)
                result["mode"], result["dirty_blocks"] = "writethrough", 0
                self._action(result, "writethrough")
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                self._action(result, "mode_change_failed", str(exc))
        return result

    def run_once(self):
        if os.environ.get("IBHICS_CACHE_GUARD", "1") == "0":
            return self.snapshot()
        with self._pass:
            try:
                lvs = rows(self.run(["lvs", "-a", "--reportformat", "json", "-o", FIELDS]), "lv")
                pvs = rows(
                    self.run(
                        [
                            "pvs",
                            "--reportformat",
                            "json",
                            "-o",
                            "pv_name,vg_name,pv_missing,pv_uuid",
                        ]
                    ),
                    "pv",
                )
                current = []
                for row in lvs:
                    vg = row.get("vg_name", "")
                    if (
                        re.fullmatch(r"ibh[cv]-[A-Za-z0-9_.+-]+", vg)
                        and row.get("segtype") == "cache"
                    ):
                        try:
                            current.append(
                                self._inspect(
                                    row,
                                    [r for r in lvs if r["vg_name"] == vg],
                                    [p for p in pvs if p["vg_name"] == vg],
                                )
                            )
                        except Exception as exc:
                            current.append(
                                {
                                    "vg": vg,
                                    "state": "failed",
                                    "message": str(exc),
                                    "bypassed": False,
                                    "probe_errors": [str(exc)],
                                }
                            )
                previous = {r["vg"]: r for r in self._state["caches"]}
                for record in current:
                    if not record.get("last_action"):
                        record["last_action"] = previous.get(record["vg"], {}).get("last_action")
                seen = {r["vg"] for r in current}
                # Keep bypass visible until a new cache is attached, only while data LV exists.
                for old in self._state["caches"]:
                    if not old.get("bypassed") or old["vg"] in seen:
                        continue
                    data = [
                        r
                        for r in lvs
                        if r["vg_name"] == old["vg"] and r["lv_name"].strip("[]") == "data"
                    ]
                    if not data:
                        continue
                    kept = copy.deepcopy(old)
                    if any(
                        r.get("lv_health_status") or r.get("lv_attr", "")[4:5] != "a" for r in data
                    ):
                        kept.update(
                            bypassed=False,
                            state="failed",
                            message="HDD data LV is unhealthy or inactive. "
                            "Inspect data disks before resuming VMs.",
                        )
                    current.append(kept)
                with self._lock:
                    self._state.update(caches=current, checked_at=self.clock(), error=None)
            except Exception as exc:
                with self._lock:
                    self._state["error"] = str(exc)
                log.exception("cache-guard pass failed")
            if self.path:
                try:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = self.path.with_suffix(".tmp")
                    tmp.write_text(
                        json.dumps(
                            {
                                **self.snapshot(),
                                "smart_history": self._smart,
                                "cache_topology": self._topology,
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                    tmp.chmod(0o600)
                    tmp.replace(self.path)
                except OSError:
                    log.exception("Cannot persist cache-guard status")
            return self.snapshot()

    def start(self, every=30):
        if os.environ.get("IBHICS_CACHE_GUARD", "1") == "0":
            return None

        def loop():
            while True:
                self.run_once()
                self.sleep(every)

        thread = threading.Thread(target=loop, name="cache-guard", daemon=True)
        thread.start()
        return thread


_default_guard = None


def status():
    if os.environ.get("IBHICS_CACHE_GUARD", "1") == "0":
        return {
            "caches": [],
            "actions": [],
            "checked_at": None,
            "error": "Cache guard is disabled",
            "enabled": False,
        }
    if _default_guard:
        return _default_guard.snapshot()
    # The local manager and agent run in separate processes.
    try:
        return json.loads(Path("/var/lib/ibhics/cache-guard.json").read_text())
    except (OSError, ValueError):
        return {
            "caches": [],
            "actions": [],
            "checked_at": None,
            "error": "Cache guard has not reported yet",
        }


def start(recover=None):
    global _default_guard
    _default_guard = CacheGuard(recover=recover)
    return _default_guard.start()
