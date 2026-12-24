"""Run the decision workflow on Temporal. Chapter 13.

    pip install temporalio
    temporal server start-dev                                   # Temporal's own local server
    python -m harrowquay_tools.temporal_adapter worker --address localhost:7233

The decision workflow (decision_workflow.py) yields commands; the lab's engine carries them out
from a JSON-lines history. This adapter carries out the same commands with Temporal: an
activity command becomes workflow.execute_activity, a signal command waits on a Temporal signal
with a timeout, and ctx.now() is workflow.now(). Temporal keeps the event history, replays the
workflow after a failure and enforces determinism, which is what the lab engine imitates.

Not exercised by `make check`: the lab has no Temporal server. See the chapter's pre-print list.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime, timedelta

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from .decision_workflow import decision_workflow
    from .durable import Activity, ActivityFailed, Ctx

TASK_QUEUE = "harrowquay-decisions"


class TemporalCtx(Ctx):
    def __init__(self):
        super().__init__(workflow.now().isoformat())

    def now(self) -> datetime:
        return workflow.now()


@workflow.defn(name="decision")
class DecisionWorkflow:
    def __init__(self) -> None:
        self.signals: dict[str, list] = {"approval": [], "verification": []}

    @workflow.signal(name="approval")
    def approval(self, payload: dict) -> None:
        self.signals["approval"].append(payload)

    @workflow.signal(name="verification")
    def verification(self, payload: dict) -> None:
        self.signals["verification"].append(payload)

    @workflow.run
    async def run(self, inp: dict) -> dict:
        gen = decision_workflow(TemporalCtx(), inp)
        send, throw = None, None
        while True:
            try:
                command = gen.throw(throw) if throw else gen.send(send)
            except StopIteration as stop:
                return stop.value
            send, throw = None, None
            if isinstance(command, Activity):
                try:
                    send = await workflow.execute_activity(
                        command.name, args=list(command.args), start_to_close_timeout=timedelta(minutes=5),
                        retry_policy=RetryPolicy(initial_interval=timedelta(seconds=1), backoff_coefficient=2.0,
                                                 maximum_interval=timedelta(minutes=1),
                                                 maximum_attempts=command.attempts,
                                                 non_retryable_error_types=["NonRetryable"]))
                except ActivityError as e:
                    throw = ActivityFailed(command.name, str(e.cause or e))
                continue
            queue = self.signals[command.name]
            timeout = None
            if command.until:
                timeout = max((datetime.fromisoformat(command.until) - workflow.now()).total_seconds(), 0.0)
            try:
                await workflow.wait_condition(lambda: bool(queue), timeout=timeout)
                send = queue.pop(0)
            except asyncio.TimeoutError:
                send = None


def activities_for(platform) -> list:
    """Temporal activities, one per lab activity, under the names the workflow uses."""
    out = []
    for name, fn in platform.activities().items():
        def make(fn=fn, name=name):
            @activity.defn(name=name)
            def run(*args):
                return fn(*args)
            return run
        out.append(make())
    return out


async def worker(address: str, platform) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from temporalio.client import Client
    from temporalio.worker import Worker

    client = await Client.connect(address)
    with ThreadPoolExecutor(max_workers=1) as pool:          # the lab estate is one SQLite connection
        await Worker(client, task_queue=TASK_QUEUE, workflows=[DecisionWorkflow],
                     activities=activities_for(platform), activity_executor=pool).run()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_tools.temporal_adapter")
    parser.add_argument("command", choices=["worker"])
    parser.add_argument("--address", default="localhost:7233")
    args = parser.parse_args(argv)
    # The lab's platform: a seeded in-memory estate and the lab services. In production, a
    # Platform whose activities call the case, context, task and gateway services over the network.
    from harrowquay_estate.db import connect
    from harrowquay_estate.domain import Estate
    from harrowquay_estate.seed import seed

    from .workflows import ROOT, Platform

    conn = connect(":memory:")
    seed(conn)
    asyncio.run(worker(args.address, Platform(Estate(conn), ROOT / "build/temporal")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
