"""Observability: one trace per case, platform metrics, and service levels. Chapter 21.

    python -m harrowquay_tools.observe trace   DIR CASE     # the case as a span tree, with durations
    python -m harrowquay_tools.observe otlp    DIR CASE     # the same spans as OTLP/JSON, for any trace store
    python -m harrowquay_tools.observe metrics DIR          # Prometheus exposition text for every case in DIR
    python -m harrowquay_tools.observe slo     DIR          # each service level: good / measured, and whether it holds
    python -m harrowquay_tools.observe render               # Collector config and PrometheusRule into build/observability
    python -m harrowquay_tools.observe check                # SLOs name stamps that exist; rendered files are current

Nothing here adds a journal. In the lab, spans are derived from the journals the platform already
keeps (Chapter 20's decision record reads the same ones), so the trace and the record can never
disagree. In the cluster, every component emits its spans directly through the OpenTelemetry SDK
with the same names and attributes, and the Collector sends them to the trace store; the journals
stay the system of record and the trace is how people find their way around them.

Span names and attributes follow the OpenTelemetry GenAI semantic conventions where one exists
(invoke_agent, execute_tool, chat; gen_ai.agent.name, gen_ai.request.model, gen_ai.usage.*), and
use harrowquay.* attributes for what is the platform's own: case, decision, contract, run, ledger
sequence. No span carries a prompt, a completion or a tool result: the Collector drops those
attributes if anything tries (Chapter 20: traces are kept two years and may not hold personal data).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime
from pathlib import Path

import yaml

from .gateway import ROOT
from .record import _jsonl, assemble

SLOS = ROOT / "platform/observability/slos.yaml"
OUT = ROOT / "build/observability"
STAMPS = ["change_observed", "event_registered", "context_ready", "decision_made", "actions_committed",
          "outcome_verified"]
FORBIDDEN = ["gen_ai.input.messages", "gen_ai.output.messages", "gen_ai.system_instructions",
             "gen_ai.tool.call.arguments", "gen_ai.tool.call.result"]


def _t(at: str) -> datetime:
    return datetime.fromisoformat(at)


def _ns(at: str) -> int:
    return int(_t(at).timestamp()) * 1_000_000_000


def _id(*parts, n=16) -> str:
    return hashlib.sha256("/".join(map(str, parts)).encode()).hexdigest()[:n]


def duration(spec: str) -> int:
    """'5m' -> 300 seconds."""
    m = re.fullmatch(r"(\d+)([smhd])", spec)
    return int(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


# ====================================================================== the trace
def spans(directory: Path, case: str) -> list[dict]:
    """The case as spans: {spanId, parentId, name, start, end, attributes, events}. Times are ISO strings."""
    rec = assemble(directory, case)
    opened = next(h for h in rec["caseHistory"] if h["kind"] == "opened")
    last = rec["caseHistory"][-1]["at"]
    decision = opened["decision"]
    out: list[dict] = []

    def add(name, start, end, parent, attrs, key=None, events=None):
        s = {"spanId": _id(case, name, start, key or len(out)), "parentId": parent, "name": name,
             "start": start, "end": max(end, start), "attributes": attrs, "events": events or []}
        out.append(s)
        return s

    root = add(f"decide {decision}", opened["trigger"]["time"], last, None,
               {"harrowquay.case.id": case, "harrowquay.decision": decision,
                "harrowquay.trigger.type": opened["trigger"]["type"]}, key="root",
               events=[{"at": h["at"], "name": f"case -> {h['to']}"} for h in rec["caseHistory"]
                       if h["kind"] == "transition"])
    # workflow steps: activities and waits, from the durable workflow's history; consecutive waits for the
    # same signal (one approval, then the next) are one span
    steps: list[dict] = []
    for r in rec["workflow"]:
        if r["kind"] in ("scheduled", "waiting"):
            what = r["describe"].split(" ")[1]
            prev = steps[-1] if steps else None
            if r["kind"] == "waiting" and prev and prev["kind"] == "waiting" and prev["what"] == what:
                prev["open"] = True
                continue
            steps.append({"step": r["step"], "start": r["at"], "what": what, "kind": r["kind"], "open": True})
        elif r["kind"] in ("activity-done", "signal-taken") and steps and steps[-1]["open"]:
            steps[-1]["end"] = r["at"]
            steps[-1]["open"] = False
            steps[-1]["result"] = r.get("result")
    runs = 0
    activity_spans: list[tuple[dict, str]] = []
    for s in steps:
        what = s["what"]
        if what == "case.transition":
            continue                                          # already events on the root span
        end = s.get("end", last)
        attrs = {"harrowquay.workflow.step": s["step"]}
        if s["kind"] == "waiting":
            name = f"wait for {what}"
        else:
            name = what
            if what == "agent.run":
                runs += 1
                attrs["harrowquay.run"] = f"run-{runs}"
        span = add(name, s["start"], end, root["spanId"], attrs, key=f"step-{s['step']}")
        if isinstance(s.get("result"), dict) and "ledger" in s["result"]:
            span["_seq"] = s["result"]["ledger"]
        activity_spans.append((span, what))
    # agent runs: invoke_agent, with the model calls, delegations and preparations inside them
    run_spans = [sp for sp, what in activity_spans if what == "agent.run"]
    agent = next(iter(rec["intents"].values()))["metadata"]["agent"].rsplit("/", 1)[-1] if rec["intents"] else None
    for i, rs in enumerate(run_spans, 1):
        doc = rec["intents"].get(i)
        inv = add(f"invoke_agent {agent}", rs["start"], rs["end"], rs["spanId"],
                  {"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": agent,
                   "gen_ai.conversation.id": f"{case}/run-{i}", "harrowquay.run": f"run-{i}",
                   **({"harrowquay.intent.outcome": doc["spec"]["outcome"],
                       "harrowquay.intent.confidence": doc["spec"]["confidence"]} if doc else {})}, key=f"run-{i}")
        rs["_invoke"] = inv
        for d in rec["delegations"]:
            if d["run"] == f"run-{i}":
                h = add(f"invoke_agent {d['helper']}", d["at"], d["at"], inv["spanId"],
                        {"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": d["helper"],
                         "harrowquay.a2a.skill": d["skill"], "harrowquay.a2a.state": d["state"],
                         "harrowquay.run": f"run-{i}"}, key=f"ask-{i}-{d['helper']}")
                d["_span"] = h
    for n, c in enumerate(rec["modelCalls"]):
        owner = None
        for i, rs in enumerate(run_spans, 1):
            if rs["start"] <= c["at"] <= rs["end"]:
                inv = rs["_invoke"]
                owner = inv
                if c["caller"] != agent:
                    owner = next((d["_span"] for d in rec["delegations"]
                                  if d["run"] == f"run-{i}" and d["helper"] == c["caller"] and "_span" in d), inv)
        add(f"chat {c['deployment']}", c["at"], c["at"], (owner or root)["spanId"],
            {"gen_ai.operation.name": "chat", "gen_ai.request.model": c["alias"],
             "gen_ai.response.model": f"{c['deployment']}@{c['revision']}",
             "gen_ai.usage.input_tokens": c["inputTokens"], "gen_ai.usage.output_tokens": c["outputTokens"],
             "harrowquay.model.outcome": c["outcome"], "harrowquay.caller": c["caller"]}, key=f"chat-{n}")
    for e in rec["ledger"]:
        if e.get("kind") in ("suspend", "resume") or e.get("caseId") != case:
            continue
        cls = e["class"]
        if cls == "prepare":
            owner = next((rs["_invoke"] for rs in run_spans if rs["start"] <= e["at"] <= rs["end"]), root)
        elif cls == "commit":
            # the commit activity names the ledger entry it committed; the authorization just before it is its own
            committed = e["seq"] if e["outcome"] == "committed" else next(
                (x["seq"] for x in rec["ledger"] if x.get("seq", 0) > e["seq"] and x.get("capability") == e["capability"]
                 and x.get("outcome") == "committed"), None)
            owner = next((sp for sp, what in activity_spans if sp.get("_seq") == committed), root)
        else:
            want = {"abandon": "gateway.abandon", "compensate": "gateway.compensate"}.get(cls)
            owner = next((sp for sp, what in activity_spans if what == want and sp["start"] <= e["at"] <= sp["end"]),
                         root)
        add(f"execute_tool {e['capability']}", e["at"], e["at"], owner["spanId"],
            {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": e["capability"],
             "harrowquay.capability.class": cls, "harrowquay.ledger.seq": e["seq"],
             "harrowquay.ledger.outcome": e["outcome"], "harrowquay.contract.version": e.get("contractVersion", "")},
            key=f"ledger-{e['seq']}")
    # approvals: from the task being created to the person's answer
    created = {t["task"]: t for t in rec["tasks"] if t["kind"] == "created"}
    for t in rec["tasks"]:
        if t["kind"] in ("approved", "rejected", "refused", "expired", "cancelled") and t["task"] in created:
            c = created[t["task"]]
            viewed = [{"at": v["at"], "name": "task viewed"} for v in rec["tasks"]
                      if v["kind"] == "viewed" and v["task"] == t["task"]]
            wait = next((sp for sp, what in activity_spans if what == "approval" and
                         sp["start"] <= c["at"] <= sp["end"] and t["at"] <= sp["end"]), root)
            add(f"approval {t['task']}", c["at"], t["at"], wait["spanId"],
                {"harrowquay.task.id": t["task"], "harrowquay.task.role": c.get("target", ""),
                 "harrowquay.task.answer": t["kind"], "enduser.pseudo.id": _id(t.get("person", ""), n=12)},
                key=f"task-{t['task']}", events=viewed)
    for g in rec["guardrails"]:
        root["events"].append({"at": g["at"], "name": f"guardrail {g['action']}",
                               "attributes": {"harrowquay.guard.where": g["where"], "harrowquay.guard.kind": g["kind"]}})
    for s in out:
        s.pop("_invoke", None)
        s.pop("_seq", None)
    return out


def tree(directory: Path, case: str) -> list[str]:
    """The span tree, one line a span: start, duration, name, and the attributes that matter most."""
    ss = spans(directory, case)
    kids: dict[str | None, list[dict]] = {}
    for s in ss:
        kids.setdefault(s["parentId"], []).append(s)
    first = ss[0]["start"][:10]
    lines = []

    def label(s):
        a = s["attributes"]
        bits = []
        for k in ("harrowquay.case.id", "harrowquay.run", "gen_ai.response.model", "harrowquay.ledger.outcome",
                  "harrowquay.task.answer", "harrowquay.intent.outcome"):
            if k in a and not (k == "harrowquay.run" and s["name"].startswith("invoke_agent")):
                bits.append(str(a[k]))
        if "gen_ai.usage.input_tokens" in a:
            bits.append(f"{a['gen_ai.usage.input_tokens']}+{a['gen_ai.usage.output_tokens']} tokens")
        return s["name"] + (f"  [{', '.join(bits)}]" if bits else "")

    def walk(s, depth):
        secs = int((_t(s["end"]) - _t(s["start"])).total_seconds())
        took = f"{secs // 3600}h{secs % 3600 // 60:02d}m" if secs >= 3600 else f"{secs // 60}m" if secs else "0m"
        day = "" if s["start"][:10] == first else s["start"][5:10] + " "
        lines.append(f"{day}{s['start'][11:16]:>5} {took:>6}  {'  ' * depth}{label(s)}")
        for k in sorted(kids.get(s["spanId"], []), key=lambda x: (x["start"], ss.index(x))):
            walk(k, depth + 1)
    for r in kids[None]:
        walk(r, 0)
    return lines


def otlp(directory: Path, case: str) -> dict:
    """The case's spans as an OTLP/JSON export request (what the Collector's otlp receiver accepts over HTTP)."""
    trace_id = _id(case, n=32)

    def attr(k, v):
        if isinstance(v, bool):
            return {"key": k, "value": {"boolValue": v}}
        if isinstance(v, int):
            return {"key": k, "value": {"intValue": str(v)}}
        if isinstance(v, float):
            return {"key": k, "value": {"doubleValue": v}}
        return {"key": k, "value": {"stringValue": str(v)}}

    out = []
    for s in spans(directory, case):
        span = {"traceId": trace_id, "spanId": s["spanId"], "name": s["name"], "kind": 1,
                "startTimeUnixNano": str(_ns(s["start"])), "endTimeUnixNano": str(_ns(s["end"])),
                "attributes": [attr(k, v) for k, v in s["attributes"].items()],
                "events": [{"timeUnixNano": str(_ns(e["at"])), "name": e["name"],
                            "attributes": [attr(k, v) for k, v in e.get("attributes", {}).items()]}
                           for e in s["events"]]}
        if s["parentId"]:
            span["parentSpanId"] = s["parentId"]
        out.append(span)
    return {"resourceSpans": [{"resource": {"attributes": [attr("service.name", "harrowquay"),
                                                         attr("service.namespace", "harrowquay.platform")]},
                               "scopeSpans": [{"scope": {"name": "harrowquay.observe", "version": "21"},
                                               "spans": out}]}]}


# ====================================================================== measurements
def first_proposal(rec: dict) -> str | None:
    runs = [doc["metadata"]["createdAt"] for _, doc in sorted(rec["intents"].items())]
    return runs[0] if runs else None


def cases_in(directory: Path) -> list[str]:
    seen = []
    for h in _jsonl(Path(directory) / "cases.jsonl"):
        if h["kind"] == "opened" and h["case"] not in seen:
            seen.append(h["case"])
    return seen


def case_view(directory: Path, case: str) -> dict:
    """What metrics and SLOs need of one case: its stamps, state and first proposal."""
    from .cases import LIFECYCLE, replay
    rec = assemble(directory, case)
    c = replay(rec["caseHistory"], json.loads(Path(LIFECYCLE).read_text()))[case]
    stamps = dict(c.stamps)
    proposal = first_proposal(rec)
    if proposal:
        stamps["first_proposal"] = proposal
    return {"case": case, "decision": c.decision, "state": c.state, "outcome": c.outcome or "",
            "stamps": stamps, "runs": len(rec["intents"]), "rec": rec}


def requests(calls: list[dict]) -> dict[tuple, list[dict]]:
    """Model usage records grouped into requests: one caller's attempt on the routed deployment and any
    fallbacks tried straight after it failed. A request is served if any of its attempts was."""
    out: dict[tuple, list[dict]] = {}
    open_: dict[tuple, tuple] = {}
    for n, c in enumerate(calls):
        who = (c["case"], c["caller"], c["alias"])
        key = open_.get(who)
        if key and out[key][-1]["outcome"] == "failed" and out[key][-1]["at"] == c["at"]:
            out[key].append(c)
            continue
        key = who + (c["at"], n)
        out[key] = [c]
        open_[who] = key
    return out


def _seconds(stamps, a, b):
    if a in stamps and b in stamps:
        return (_t(stamps[b]) - _t(stamps[a])).total_seconds()
    return None


BUCKETS = [60, 300, 900, 1800, 3600, 14400, 86400]
INTERVALS = [("change_observed", "first_proposal", "proposal"), ("change_observed", "decision_made", "decision"),
             ("decision_made", "actions_committed", "commit"), ("actions_committed", "outcome_verified", "verify")]


def metrics(directory: Path, outcomes: list[dict] | None = None) -> str:
    """Prometheus exposition text. In the cluster the same series come from the components' own meters."""
    d = Path(directory)
    views = [case_view(d, c) for c in cases_in(d)]
    lines: list[str] = []

    def family(name, kind, help_):
        lines.append(f"# HELP {name} {help_}")
        lines.append(f"# TYPE {name} {kind}")

    def lab(**labels):
        return "{" + ",".join(f'{k}="{v}"' for k, v in labels.items()) + "}"

    family("harrowquay_cases", "gauge", "Cases by decision, state and outcome.")
    counts: dict[tuple, int] = {}
    for v in views:
        k = (v["decision"], v["state"], v["outcome"])
        counts[k] = counts.get(k, 0) + 1
    for (dec, st, oc), n in sorted(counts.items()):
        lines.append(f"harrowquay_cases{lab(decision=dec, state=st, outcome=oc)} {n}")
    family("harrowquay_decision_clock_seconds", "histogram", "Time between decision-clock stamps, by interval.")
    for a, b, interval in INTERVALS:
        for dec in sorted({v["decision"] for v in views}):
            vals = [s for v in views if v["decision"] == dec and (s := _seconds(v["stamps"], a, b)) is not None]
            for le in BUCKETS:
                lines.append(f"harrowquay_decision_clock_seconds_bucket"
                             f"{lab(decision=dec, interval=interval, le=le)} {sum(1 for x in vals if x <= le)}")
            lines.append(f"harrowquay_decision_clock_seconds_bucket{lab(decision=dec, interval=interval, le='+Inf')} "
                         f"{len(vals)}")
            lines.append(f"harrowquay_decision_clock_seconds_sum{lab(decision=dec, interval=interval)} {sum(vals):g}")
            lines.append(f"harrowquay_decision_clock_seconds_count{lab(decision=dec, interval=interval)} {len(vals)}")
    family("harrowquay_agent_runs_total", "counter", "Agent runs; more than one run a case means the decision was made again.")
    runs: dict[str, int] = {}
    for v in views:
        runs[v["decision"]] = runs.get(v["decision"], 0) + v["runs"]
    for dec, n in sorted(runs.items()):
        lines.append(f"harrowquay_agent_runs_total{lab(decision=dec)} {n}")
    calls = _jsonl(d / "models/usage.jsonl")
    family("harrowquay_model_calls_total", "counter", "Model calls by deployment and outcome.")
    agg: dict[tuple, int] = {}
    for c in calls:
        agg[(c["deployment"] or "none", c["outcome"])] = agg.get((c["deployment"] or "none", c["outcome"]), 0) + 1
    for (dep, oc), n in sorted(agg.items()):
        lines.append(f"harrowquay_model_calls_total{lab(deployment=dep, outcome=oc)} {n}")
    family("harrowquay_model_requests_total", "counter", "Model requests by alias: served by some deployment, or not.")
    rq: dict[tuple, int] = {}
    for key, attempts in requests(calls).items():
        alias = key[2]
        k = (alias, "served" if any(a["outcome"] == "served" for a in attempts) else "unserved")
        rq[k] = rq.get(k, 0) + 1
    for (alias, oc), n in sorted(rq.items()):
        lines.append(f"harrowquay_model_requests_total{lab(alias=alias, outcome=oc)} {n}")
    family("harrowquay_model_tokens_total", "counter", "Tokens by deployment, caller and direction.")
    tok: dict[tuple, int] = {}
    for c in calls:
        for direction, key in (("input", "inputTokens"), ("output", "outputTokens")):
            k = (c["deployment"] or "none", c["caller"], direction)
            tok[k] = tok.get(k, 0) + (c.get(key) or 0)
    for (dep, caller, direction), n in sorted(tok.items()):
        lines.append(f"harrowquay_model_tokens_total{lab(deployment=dep, caller=caller, direction=direction)} {n}")
    family("harrowquay_approval_wait_seconds", "histogram", "From an approval task's creation to its answer, by role.")
    tasks = _jsonl(d / "tasks.jsonl")
    created = {t["task"]: t for t in tasks if t["kind"] == "created"}
    waits: dict[str, list[float]] = {}
    for t in tasks:
        if t["kind"] == "approved" and t["task"] in created:
            role = created[t["task"]].get("target", "")
            waits.setdefault(role, []).append((_t(t["at"]) - _t(created[t["task"]]["at"])).total_seconds())
    for role, vals in sorted(waits.items()):
        for le in BUCKETS:
            lines.append(f"harrowquay_approval_wait_seconds_bucket{lab(role=role, le=le)} {sum(1 for x in vals if x <= le)}")
        lines.append(f"harrowquay_approval_wait_seconds_bucket{lab(role=role, le='+Inf')} {len(vals)}")
        lines.append(f"harrowquay_approval_wait_seconds_sum{lab(role=role)} {sum(vals):g}")
        lines.append(f"harrowquay_approval_wait_seconds_count{lab(role=role)} {len(vals)}")
    family("harrowquay_guard_events_total", "counter", "Guardrail events by boundary and action.")
    gev: dict[tuple, int] = {}
    for g in _jsonl(d / "guardrails/events.jsonl"):
        gev[(g["where"], g["action"])] = gev.get((g["where"], g["action"]), 0) + 1
    for (w, a), n in sorted(gev.items()):
        lines.append(f"harrowquay_guard_events_total{lab(boundary=w, action=a)} {n}")
    family("harrowquay_ledger_entries_total", "counter", "Ledger entries by capability class and outcome.")
    from .ledger import read_records
    led: dict[tuple, int] = {}
    for r in read_records(d / "ledger.jsonl"):
        e = json.loads(r["body"])
        if "class" in e:
            led[(e["class"], e["outcome"])] = led.get((e["class"], e["outcome"]), 0) + 1
    for (cl, oc), n in sorted(led.items()):
        lines.append(f"harrowquay_ledger_entries_total{lab(**{'class': cl, 'outcome': oc})} {n}")
    if outcomes is not None:
        family("harrowquay_outcomes_total", "counter", "Decision outcomes measured after the fact (Chapter 21), by verdict.")
        oc: dict[tuple, int] = {}
        for o in outcomes:
            oc[(o["decision"], o["verdict"])] = oc.get((o["decision"], o["verdict"]), 0) + 1
        for (dec, verdict), n in sorted(oc.items()):
            lines.append(f"harrowquay_outcomes_total{lab(decision=dec, verdict=verdict)} {n}")
    return "\n".join(lines) + "\n"


# ====================================================================== service levels
def load_slos(path: Path = SLOS) -> dict:
    return yaml.safe_load(path.read_text())


def slo_report(directory: Path, outcomes: list[dict] | None = None, path: Path = SLOS) -> list[dict]:
    """Each SLO over the cases (or calls) in DIR: {name, good, measured, ratio, objective, holds, detail}."""
    d = Path(directory)
    views = [case_view(d, c) for c in cases_in(d)]
    out = []
    for s in load_slos(path)["slos"]:
        sli = s["sli"]
        if "from" in sli:
            vals = [(v["case"], x) for v in views if (x := _seconds(v["stamps"], sli["from"], sli["to"])) is not None]
            limit = duration(s["threshold"])
            bad = [f"{c} took {int(x // 60)}m" for c, x in vals if x > limit]
            good, measured = len(vals) - len(bad), len(vals)
        elif "calls" in sli:
            reqs = requests(_jsonl(d / "models/usage.jsonl"))
            bad = [f"{k[1]} at {k[3][11:16]}: {v[-1]['outcome']}" for k, v in reqs.items()
                   if not any(c["outcome"] == "served" for c in v)]
            good, measured = len(reqs) - len(bad), len(reqs)
        else:
            got = outcomes if outcomes is not None else _jsonl(d / "outcomes.jsonl")
            bad = [f"{o['case']}: {o['detail']}" for o in got if not o["promiseKept"]]
            good, measured = len(got) - len(bad), len(got)
        ratio = good / measured if measured else None
        out.append({"name": s["name"], "good": good, "measured": measured, "ratio": ratio,
                    "objective": s["objective"], "holds": ratio is None or ratio >= s["objective"],
                    "detail": "; ".join(bad[:3])})
    return out


# ====================================================================== render: what the cluster runs
def collector_config() -> dict:
    """OpenTelemetry Collector (contrib) configuration: OTLP in, personal content out, traces to Tempo,
    metrics to Prometheus by remote write."""
    return {
        "receivers": {"otlp": {"protocols": {"grpc": {"endpoint": "0.0.0.0:4317"},
                                             "http": {"endpoint": "0.0.0.0:4318"}}}},
        "processors": {
            "memory_limiter": {"check_interval": "1s", "limit_percentage": 80, "spike_limit_percentage": 20},
            "attributes/no-content": {"actions": [{"key": k, "action": "delete"} for k in FORBIDDEN]},
            "tail_sampling": {"decision_wait": "30s", "policies": [
                {"name": "every-decision", "type": "string_attribute",
                 "string_attribute": {"key": "harrowquay.case.id", "values": [".+"], "enabled_regex_matching": True}},
                {"name": "errors", "type": "status_code", "status_code": {"status_codes": ["ERROR"]}},
                {"name": "a-tenth-of-the-rest", "type": "probabilistic", "probabilistic": {"sampling_percentage": 10}}]},
            "batch": {},
        },
        "exporters": {
            "otlp_grpc/tempo": {"endpoint": "tempo-distributor.hq-trust.svc:4317",
                                "tls": {"ca_file": "/var/run/secrets/spiffe/bundle.pem"}},
            "prometheusremotewrite": {"endpoint": "http://prometheus.hq-trust.svc:9090/api/v1/write"},
        },
        "service": {"pipelines": {
            "traces": {"receivers": ["otlp"], "processors": ["memory_limiter", "attributes/no-content",
                                                            "tail_sampling", "batch"],
                       "exporters": ["otlp_grpc/tempo"]},
            "metrics": {"receivers": ["otlp"], "processors": ["memory_limiter", "batch"],
                        "exporters": ["prometheusremotewrite"]}}},
    }


def prometheus_rule(path: Path = SLOS) -> dict:
    """A PrometheusRule: one recording rule per SLO for its good ratio, and a fast-burn and a slow-burn alert."""
    doc = load_slos(path)
    groups = []
    for s in doc["slos"]:
        sli = s["sli"]
        name = s["name"].replace("-", "_")
        if "from" in sli:
            interval = next(i for a, b, i in INTERVALS if (a, b) == (sli["from"], sli["to"]))
            le = duration(s["threshold"])
            if le not in BUCKETS:
                raise ValueError(f"{s['name']}: threshold {s['threshold']} is not a histogram bucket")
            series = "harrowquay_decision_clock_seconds_bucket"
            good = lambda w, i=interval, le=le: f'sum(rate({series}{{interval="{i}",le="{le}"}}[{w}]))'
            total = lambda w, i=interval: f'sum(rate({series}{{interval="{i}",le="+Inf"}}[{w}]))'
        elif "calls" in sli:
            good = lambda w: f'sum(rate(harrowquay_model_requests_total{{outcome="served"}}[{w}]))'
            total = lambda w: f"sum(rate(harrowquay_model_requests_total[{w}]))"
        else:
            good = lambda w: f'sum(rate(harrowquay_outcomes_total{{verdict="promise-kept"}}[{w}]))'
            total = lambda w: f"sum(rate(harrowquay_outcomes_total[{w}]))"
        budget = round(1 - s["objective"], 6)
        rules = [{"record": f"harrowquay:slo_{name}:good_ratio_{w}", "expr": f"({good(w)}) / ({total(w)})"}
                 for w in ("5m", "1h", "6h", "3d")]
        rules.append({"alert": f"Harrowquay{''.join(p.title() for p in s['name'].split('-'))}FastBurn",
                      "expr": f"(1 - harrowquay:slo_{name}:good_ratio_1h) > {14.4 * budget:.6g} and "
                              f"(1 - harrowquay:slo_{name}:good_ratio_5m) > {14.4 * budget:.6g}",
                      "labels": {"severity": "page", "owner": s["owner"]},
                      "annotations": {"summary": s["description"]}})
        rules.append({"alert": f"Harrowquay{''.join(p.title() for p in s['name'].split('-'))}SlowBurn",
                      "expr": f"(1 - harrowquay:slo_{name}:good_ratio_3d) > {budget:.6g} and "
                              f"(1 - harrowquay:slo_{name}:good_ratio_6h) > {budget:.6g}",
                      "labels": {"severity": "ticket", "owner": s["owner"]},
                      "annotations": {"summary": s["description"]}})
        groups.append({"name": f"harrowquay-slo-{s['name']}", "rules": rules})
    return {"apiVersion": "monitoring.coreos.com/v1", "kind": "PrometheusRule",
            "metadata": {"name": "harrowquay-slos", "namespace": "hq-trust",
                         "labels": {"harrowquay.platform/chapter": "21"}},
            "spec": {"groups": groups}}


def render(root: Path = ROOT) -> dict[str, str]:
    return {"collector.yaml": yaml.safe_dump(collector_config(), sort_keys=False),
            "prometheus-rule.yaml": yaml.safe_dump(prometheus_rule(root / "platform/observability/slos.yaml"),
                                                   sort_keys=False, width=200)}


def check(root: Path = ROOT) -> list[str]:
    errors = []
    doc = load_slos(root / "platform/observability/slos.yaml")
    known = set(STAMPS) | {"first_proposal"}
    pairs = {(a, b) for a, b, _ in INTERVALS}
    names = set()
    for s in doc["slos"]:
        if s["name"] in names:
            errors.append(f"{s['name']}: named twice")
        names.add(s["name"])
        if not 0 < s["objective"] < 1:
            errors.append(f"{s['name']}: an objective of {s['objective']} leaves no error budget, or no service")
        if "owner" not in s:
            errors.append(f"{s['name']}: has no owner")
        sli = s["sli"]
        if "from" in sli:
            for k in ("from", "to"):
                if sli[k] not in known:
                    errors.append(f"{s['name']}: {sli[k]} is not a decision-clock stamp")
            if (sli["from"], sli["to"]) not in pairs:
                errors.append(f"{s['name']}: {sli['from']} to {sli['to']} is not an interval the platform measures")
            elif duration(s["threshold"]) not in BUCKETS:
                errors.append(f"{s['name']}: threshold {s['threshold']} is not one of the histogram's buckets")
    cfg = collector_config()
    dropped = {a["key"] for a in cfg["processors"]["attributes/no-content"]["actions"]}
    if set(FORBIDDEN) - dropped:
        errors.append("the Collector must drop every content attribute before traces leave the cluster")
    if errors:
        return errors
    for name, text in render(root).items():
        built = root / "build/observability" / name
        if built.exists() and built.read_text() != text:
            errors.append(f"build/observability/{name} is out of date: run make observability")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_tools.observe")
    parser.add_argument("command", choices=["trace", "otlp", "metrics", "slo", "render", "check"])
    parser.add_argument("dir", nargs="?", type=Path)
    parser.add_argument("case", nargs="?", default="PROMO-20260601-HOME-114")
    args = parser.parse_args(argv)
    if args.command == "trace":
        print("\n".join(tree(args.dir, args.case)))
    elif args.command == "otlp":
        print(json.dumps(otlp(args.dir, args.case), indent=1))
    elif args.command == "metrics":
        got = _jsonl(args.dir / "outcomes.jsonl") if (args.dir / "outcomes.jsonl").exists() else None
        print(metrics(args.dir, got), end="")
    elif args.command == "slo":
        report = slo_report(args.dir)
        for r in report:
            ratio = "  n/a" if r["ratio"] is None else f"{r['ratio']:6.1%}"
            print(f"{'ok  ' if r['holds'] else 'MISS'}  {r['name']:<19} {r['good']}/{r['measured']} {ratio} "
                  f"(objective {r['objective']:.1%})" + (f"  {r['detail']}" if r["detail"] else ""))
        return 0
    elif args.command == "render":
        OUT.mkdir(parents=True, exist_ok=True)
        for name, text in render().items():
            (OUT / name).write_text(text)
            print(f"wrote build/observability/{name}")
    else:
        errors = check()
        for e in errors:
            print(f"FAIL  {e}")
        if not errors:
            print("ok    every SLO measures a decision-clock interval the platform records; traces carry no content")
        return 1 if errors else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
