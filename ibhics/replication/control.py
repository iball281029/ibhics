"""Cooperative cancellation and credential-free phase timing."""

import logging
import time
from datetime import UTC, datetime


class SyncStopped(Exception):
    """The operator paused a running sync."""


class CleanupFailed(RuntimeError):
    def __init__(self, message=None):
        super().__init__(
            message or "Replication cleanup failed; inspect the execution node and source snapshot"
        )


def noop(*args):
    pass


class PhaseReporter:
    def __init__(self, callback=noop):
        self.callback = callback
        self.phase = None
        self.started = None
        self.durations = {}

    def __call__(self, phase):
        if phase == self.phase:
            return
        now = time.monotonic()
        if self.phase:
            elapsed = now - self.started
            self.durations[self.phase] = elapsed
            logging.getLogger(__name__).info("Replication phase %s took %.3fs", self.phase, elapsed)
        self.phase, self.started = phase, now
        self.callback(phase, datetime.now(UTC).isoformat() if phase else None, dict(self.durations))
