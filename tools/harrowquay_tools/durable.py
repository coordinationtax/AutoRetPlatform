"""A durable workflow engine for the lab: Temporal's execution model, small enough to read.

A workflow is a Python generator. It never does anything itself: it yields commands, and the
engine carries them out.

    def my_workflow(ctx, inp):
        terms = yield ctx.activity("get-terms", inp["sku"])         # run side effects elsewhere
        approval = yield ctx.signal("approval", until=ctx.now() + timedelta(hours=1))
        if approval is None: ...                                    # the deadline passed first

Every command and its result is appended to the workflow's history, a JSON-lines file. When a
process dies and another starts, the engine runs the workflow again from the top and feeds it
the recorded results instead of repeating the work, until it reaches the first command with
no result. That is why the workflow must be deterministic: given the same history, it must
yield the same commands in the same order. It may not read the clock, generate random numbers
or touch the network; ctx.now() is the time of the history record being replayed. If a replay
yields a different command from the one recorded, the engine stops with NonDeterminismError
rather than guess.

An activity whose start was recorded but whose result was not (the process died in between)
runs again: activities run at least once, so every one that changes something carries an
idempotency key. Production uses Temporal, whose model this follows: see temporal_adapter.py.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Generator


class NonDeterminismError(Exception):
    pass


class ActivityFailed(Exception):
    """Raised inside the workflow when an activity has failed on every attempt."""

    def __init__(self, name: str, message: str):
        super().__init__(f"{name}: {message}")
        self.name = name
        self.message = message


class NonRetryable(Exception):
    """Raised by an activity for a failure that another attempt cannot fix: a refusal, a bad request.
    The engine records it at once instead of retrying. Chapter 14."""


class Crash(BaseException):
    """For tests: the process dies here. BaseException, so no workflow or activity code catches it."""


@dataclass(frozen=True)
class Activity:
    name: str
    args: tuple
    attempts: int = 3

    def fingerprint(self) -> str:
        return hashlib.sha256(json.dumps([self.name, self.args], sort_keys=True, default=str).encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Signal:
    name: str
    until: str | None          # ISO time; None waits for ever

    def fingerprint(self) -> str:
        return hashlib.sha256(json.dumps(["signal", self.name, self.until]).encode()).hexdigest()[:16]


class Ctx:
    def __init__(self, started_at: str):
        self._now = datetime.fromisoformat(started_at)

    def now(self) -> datetime:
        return self._now

    def activity(self, name: str, *args, attempts: int = 3) -> Activity:
        return Activity(name, tuple(args), attempts)

    def signal(self, name: str, until: datetime | None = None) -> Signal:
        return Signal(name, until.isoformat() if until else None)


Workflow = Callable[[Ctx, dict], Generator[Any, Any, Any]]


class Runtime:
    def __init__(self, directory: str | Path, workflows: dict[str, Workflow],
                 activities: dict[str, Callable[..., Any]], clock):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.workflows = workflows
        self.activities = activities
        self.clock = clock
        self._running: set[str] = set()

    # ------------------------------------------------------------------ history
    def _path(self, wid: str) -> Path:
        return self.dir / f"{wid}.jsonl"

    def history(self, wid: str) -> list[dict]:
        p = self._path(wid)
        return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()] if p.exists() else []

    def _append(self, wid: str, record: dict) -> dict:
        record = {"at": self.clock.now().isoformat(), **record}
        with self._path(wid).open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, sort_keys=True, default=str) + "\n")
        return record

    # ------------------------------------------------------------------ the API
    def start(self, workflow_type: str, wid: str, inp: dict) -> bool:
        """Start a workflow once. Starting the same id again does nothing and returns False."""
        if self.history(wid):
            return False
        self._append(wid, {"kind": "started", "type": workflow_type, "input": inp})
        self.run(wid)
        return True

    def signal(self, wid: str, name: str, payload: Any) -> bool:
        """Deliver a signal. A finished or unknown workflow takes none, and False says so."""
        if self.status(wid) != "running":
            return False
        self._append(wid, {"kind": "signal", "name": name, "payload": payload})
        if wid not in self._running:       # a signal sent from inside an activity waits for the run in progress
            self.run(wid)
        return True

    def status(self, wid: str) -> str:
        h = self.history(wid)
        return h[-1]["kind"] if h and h[-1]["kind"] in ("completed", "failed") else ("running" if h else "unknown")

    def result(self, wid: str) -> Any:
        h = self.history(wid)
        return h[-1].get("result") if h and h[-1]["kind"] == "completed" else None

    def open_workflows(self) -> list[str]:
        return [p.stem for p in sorted(self.dir.glob("*.jsonl")) if self.status(p.stem) == "running"]

    def tick(self) -> None:
        """Run every open workflow, so that deadlines that have passed fire."""
        for wid in self.open_workflows():
            self.run(wid)

    # ------------------------------------------------------------------ replay and advance
    def run(self, wid: str) -> str:
        self._running.add(wid)
        try:
            return self._run(wid)
        finally:
            self._running.discard(wid)

    def _run(self, wid: str) -> str:
        history = self.history(wid)
        started = history[0]
        ctx = Ctx(started["at"])
        gen = self.workflows[started["type"]](ctx, started["input"])
        commands = [r for r in history if r["kind"] in ("scheduled", "waiting")]
        outcomes = {r["step"]: r for r in history if r["kind"] in ("activity-done", "activity-failed",
                                                                    "signal-taken", "deadline-passed")}
        taken = {r["signal"] for r in history if r["kind"] == "signal-taken"}
        signals = [(i, r) for i, r in enumerate(history) if r["kind"] == "signal"]
        step, send, throw = 0, None, None
        while True:
            try:
                command = gen.throw(throw) if throw else gen.send(send)
            except StopIteration as stop:
                if history[-1]["kind"] != "completed":
                    self._append(wid, {"kind": "completed", "result": stop.value})
                return "completed"
            except ActivityFailed as e:
                self._append(wid, {"kind": "failed", "error": str(e)})
                return "failed"
            send, throw = None, None
            if step < len(commands):
                recorded = commands[step]
                if recorded["fingerprint"] != command.fingerprint():
                    raise NonDeterminismError(
                        f"{wid} step {step}: the workflow now asks for {_describe(command)}, "
                        f"but its history recorded {recorded['describe']}")
            else:
                kind = "scheduled" if isinstance(command, Activity) else "waiting"
                self._append(wid, {"kind": kind, "step": step, "fingerprint": command.fingerprint(),
                                   "describe": _describe(command)})
            done = outcomes.get(step)
            if done is None:
                done = self._advance(wid, step, command, signals, taken)
                if done is None:
                    return "waiting"
                if done["kind"] == "signal-taken":
                    taken.add(done["signal"])
            ctx._now = datetime.fromisoformat(done["at"])
            if done["kind"] == "activity-done":
                send = done["result"]
            elif done["kind"] == "activity-failed":
                throw = ActivityFailed(command.name, done["error"])
            elif done["kind"] == "signal-taken":
                send = history_payload(self.history(wid), done["signal"])
            else:
                send = None
            step += 1

    def _advance(self, wid, step, command, signals, taken):
        if isinstance(command, Activity):
            fn = self.activities[command.name]
            error = None
            for attempt in range(1, command.attempts + 1):
                try:
                    result = fn(*command.args)
                    return self._append(wid, {"kind": "activity-done", "step": step, "result": result})
                except Exception as e:          # Crash is a BaseException and passes straight through
                    error = f"{type(e).__name__}: {e}"
                    self._append(wid, {"kind": "activity-attempt-failed", "step": step, "attempt": attempt,
                                       "error": error})
                    if isinstance(e, NonRetryable):
                        break
            return self._append(wid, {"kind": "activity-failed", "step": step, "error": error})
        signals = [(i, r) for i, r in enumerate(self.history(wid)) if r["kind"] == "signal"]   # including any just sent
        for index, record in signals:
            if record["name"] == command.name and index not in taken:
                return self._append(wid, {"kind": "signal-taken", "step": step, "signal": index})
        if command.until and self.clock.now() >= datetime.fromisoformat(command.until):
            return self._append(wid, {"kind": "deadline-passed", "step": step})
        return None


def history_payload(history: list[dict], index: int) -> Any:
    return history[index]["payload"]


def _describe(command) -> str:
    if isinstance(command, Activity):
        return f"activity {command.name}"
    return f"signal {command.name}" + (f" until {command.until}" if command.until else "")
