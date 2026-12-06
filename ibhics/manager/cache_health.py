"""Read node cache observations and publish cache health transitions."""

from __future__ import annotations

import threading
import time

from .events import publish


class CacheHealth:
    def __init__(self, cluster, clock=time.monotonic):
        self.cluster, self.clock = cluster, clock
        self.event = None
        self._next = 0
        self._previous = {}
        self._lock = threading.RLock()

    def collect(self):
        result = {"caches": [], "nodes": []}
        for member in self.cluster.compute_members(healthy_only=False):
            try:
                if not self.cluster.is_healthy(member):
                    raise RuntimeError("Node is offline; cache health is unavailable")
                snapshot = dict(member.driver.cache_guard_status())
                checked = snapshot.get("checked_at")
                if checked is not None and time.time() - checked > 120:
                    snapshot["error"] = snapshot.get("error") or "Cache guard telemetry is stale"
                result["nodes"].append({"node": member.name, **snapshot})
                result["caches"].extend(
                    {
                        **row,
                        "node": member.name,
                        "checked_at": snapshot.get("checked_at"),
                        "error": snapshot.get("error"),
                    }
                    for row in snapshot.get("caches", [])
                )
            except Exception as exc:
                result["nodes"].append({"node": member.name, "caches": [], "error": str(exc)})
        return result

    def tick(self):
        with self._lock:
            if self.clock() < self._next:
                return
            self._next = self.clock() + 60
            data = self.collect()
            for row in data["caches"]:
                if row.get("error"):
                    continue
                state = "bypassed" if row.get("bypassed") else row["state"]
                key = (row["node"], row["vg"])
                if self._previous.get(key) == state:
                    continue
                if state in ("failed", "bypassed", "degraded"):
                    publish(
                        self,
                        f"storage.cache_{state}",
                        f"{row['node']} / {row['vg']}: {row.get('message', '')}",
                        f"cache:{row['node']}:{row['vg']}",
                        details=row,
                    )
                self._previous[key] = state
            observed = {(row["node"], row["vg"]) for row in data["caches"]}
            valid_nodes = {node["node"] for node in data["nodes"] if not node.get("error")}
            for key in list(self._previous):
                if key[0] in valid_nodes and key not in observed:
                    del self._previous[key]
