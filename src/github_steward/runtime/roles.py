"""Composition-neutral entry functions for the two authorized runtime roles."""

from __future__ import annotations

from typing import Final

from github_steward.application.runtime import ReadWorkerRuntime, ReconcilerRuntime

READ_WORKER_ROLE: Final = "read-worker"
RECONCILER_ROLE: Final = "reconciler"


def run_read_worker(runtime: ReadWorkerRuntime) -> None:
    """Run one read-worker loop; supervision and daemonization remain external."""

    runtime.run()


def run_reconciler(runtime: ReconcilerRuntime) -> None:
    """Run the network-free reconciler loop; supervision remains external."""

    runtime.run()
