"""The model gateway: aliases, routes, budgets and fallbacks in front of served models. Chapter 17.

    python -m harrowquay_tools.model_gateway check       # catalog, agents and evaluations agree
    python -m harrowquay_tools.model_gateway render      # LiteLLM config, per-agent keys, KServe manifests
    python -m harrowquay_tools.model_gateway afternoon   # the busy-afternoon replay: budgets, an outage, a canary
    python -m harrowquay_tools.model_gateway usage build/models/usage.jsonl

Agents never name a model. They call an alias (`planner`) as their own identity, and the gateway:

    1. refuses a caller the alias does not list;
    2. holds each caller to its own requests per minute and tokens per day, so one agent running
       away exhausts its own budget, not everyone's;
    3. picks a deployment from the alias's weighted routes, by a hash of the case, so every run of
       a case reaches the same model and a canary takes a stable share of cases;
    4. skips a deployment whose circuit is open, and falls back in order when a call fails;
    5. records every call (caller, case, alias, deployment, revision, tokens, outcome) in a
       usage journal, and returns which deployment answered so the intent can say so.

In the cluster the same catalog is rendered into LiteLLM's configuration and KServe's
LLMInferenceService manifests. The lab serves each deployment with a backend object; LabBackend
answers as the Chapter 16 LabModel does.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from .gateway import ROOT

CATALOG = ROOT / "platform/models/catalog.yaml"
NAMESPACE = "hq-models"


class ModelError(Exception):
    """A refusal or failure the caller should not retry blindly. `code` is stable."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def load_catalog(path: Path = CATALOG) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def tokens(text: str) -> int:
    """The lab's token estimate: four characters a token. The cluster uses the model's tokenizer."""
    return max(1, math.ceil(len(text) / 4))


# ====================================================================== backends (the lab's model servers)
class LabBackend:
    """A served deployment in the lab: answers as Chapter 16's LabModel."""

    def __init__(self):
        from .agent_runtime import LabModel
        self.model = LabModel()

    def serve(self, deployment: str, messages: list[dict]) -> str:
        return self.model.complete(deployment, messages)


class DownBackend:
    """A deployment that fails: an evicted pod, an out-of-memory error, a timeout."""

    def __init__(self, error: str = "upstream timed out after 30s"):
        self.error = error
        self.calls = 0

    def serve(self, deployment, messages):
        self.calls += 1
        raise TimeoutError(self.error)


# ====================================================================== the gateway
@dataclass
class Circuit:
    failures: int = 0
    opened_at: datetime | None = None


@dataclass
class Window:
    minute: str = ""
    requests: int = 0
    day: str = ""
    tokens: int = 0


class ModelGateway:
    def __init__(self, clock, journal: str | Path | None = None, root: Path = ROOT, backends: dict | None = None,
                 guard=None):
        self.clock = clock
        self.guard = guard                                    # model input and output guardrails (Chapter 20)
        self.root = root
        self.catalog = load_catalog(root / "platform/models/catalog.yaml")
        self.backends = backends or {name: LabBackend() for name in self.catalog["deployments"]}
        self.circuits: dict[str, Circuit] = {name: Circuit() for name in self.catalog["deployments"]}
        self.windows: dict[tuple[str, str], Window] = {}
        self.journal = Path(journal) if journal else None
        if self.journal:
            self.journal.parent.mkdir(parents=True, exist_ok=True)
            self.journal.touch(exist_ok=True)
        self.calls: list[dict] = []

    # ------------------------------------------------------------------ the call
    def complete_as(self, caller: str, alias: str, messages: list[dict], meta: dict | None = None) -> dict:
        """Complete `messages` on `alias` as `caller` (a SPIFFE id or agent name).
        Returns {"text", "alias", "deployment", "revision", "inputTokens", "outputTokens"}; raises ModelError."""
        name = caller.rsplit("/", 1)[-1]
        case = (meta or {}).get("harrowquay.platform/caseId", "")
        spec = self.catalog["aliases"].get(alias)
        if spec is None:
            raise self._refuse(name, alias, case, "unknown-alias", f"there is no model alias {alias}")
        limits = spec["callers"].get(name)
        if limits is None:
            raise self._refuse(name, alias, case, "not-allowed", f"{name} may not call {alias}")
        prompt = sum(tokens(m["content"]) for m in messages)
        window = self._window(name, alias)
        if window.requests + 1 > limits["requestsPerMinute"]:
            raise self._refuse(name, alias, case, "rate-limited",
                               f"{name} has used its {limits['requestsPerMinute']} requests a minute on {alias}")
        if window.tokens + prompt + spec["maxOutputTokens"] > limits["tokensPerDay"]:
            raise self._refuse(name, alias, case, "budget-exhausted",
                               f"{name} has {limits['tokensPerDay'] - window.tokens:,} of its {limits['tokensPerDay']:,} "
                               f"tokens left today on {alias}, less than this request may use")
        window.requests += 1
        if self.guard:
            messages = [dict(m, content=self.guard.screen(m["content"], case, "modelInput", f"message:{m['role']}"))
                        for m in messages]
        tried = []
        for deployment in self.order(alias, case):
            if not self._available(deployment):
                tried.append(f"{deployment} (out of rotation)")
                continue
            d = self.catalog["deployments"][deployment]
            try:
                text = self.backends[deployment].serve(deployment, messages)
            except Exception as e:                                   # noqa: BLE001 - any upstream failure
                self._failed(deployment)
                tried.append(f"{deployment} ({e})")
                self._record(name, alias, case, deployment, d["revision"], prompt, 0, "failed", str(e))
                continue
            self.circuits[deployment] = Circuit()
            if self.guard:
                from .guardrails import Blocked
                try:
                    text = self.guard.screen(text, case, "modelOutput", f"model:{deployment}")
                except Blocked as e:
                    self._record(name, alias, case, deployment, d["revision"], prompt, 0, "blocked", str(e))
                    raise ModelError("guardrail", str(e))
            out = tokens(text)
            window.tokens += prompt + out
            self._record(name, alias, case, deployment, d["revision"], prompt, out, "served", "")
            return {"text": text, "alias": alias, "deployment": deployment, "revision": d["revision"],
                    "inputTokens": prompt, "outputTokens": out}
        raise self._refuse(name, alias, case, "unavailable", f"no deployment of {alias} answered: {'; '.join(tried)}")

    def order(self, alias: str, case: str) -> list[str]:
        """The deployments to try for this case: one weighted route chosen by the case's hash, then the fallbacks."""
        spec = self.catalog["aliases"][alias]
        routes = [r for r in spec["routes"] if r["weight"] > 0]
        total = sum(r["weight"] for r in routes)
        point = int(hashlib.sha256(f"{alias}/{case}".encode()).hexdigest()[:8], 16) % total
        chosen = routes[-1]["deployment"]
        for r in routes:
            if point < r["weight"]:
                chosen = r["deployment"]
                break
            point -= r["weight"]
        others = [r["deployment"] for r in routes if r["deployment"] != chosen]
        return [chosen] + others + [f for f in spec["fallbacks"] if f != chosen and f not in others]

    # ------------------------------------------------------------------ bookkeeping
    def _window(self, name: str, alias: str) -> Window:
        now = self.clock.now()
        w = self.windows.setdefault((name, alias), Window())
        minute, day = now.strftime("%Y-%m-%dT%H:%M"), now.strftime("%Y-%m-%d")
        if w.minute != minute:
            w.minute, w.requests = minute, 0
        if w.day != day:
            w.day, w.tokens = day, 0
        return w

    def _available(self, deployment: str) -> bool:
        c = self.circuits[deployment]
        if c.opened_at is None:
            return True
        if self.clock.now() - c.opened_at >= timedelta(seconds=self.catalog["gateway"]["openSeconds"]):
            c.opened_at = None                       # half-open: one trial; a failure opens it again
            c.failures = self.catalog["gateway"]["failuresToOpen"] - 1
            return True
        return False

    def _failed(self, deployment: str) -> None:
        c = self.circuits[deployment]
        c.failures += 1
        if c.failures >= self.catalog["gateway"]["failuresToOpen"] and c.opened_at is None:
            c.opened_at = self.clock.now()

    def _refuse(self, caller, alias, case, code, message) -> ModelError:
        self._record(caller, alias, case, "", "", 0, 0, code, message)
        return ModelError(code, message)

    def _record(self, caller, alias, case, deployment, revision, tin, tout, outcome, detail):
        record = {"at": self.clock.now().isoformat(), "caller": caller, "case": case, "alias": alias,
                  "deployment": deployment, "revision": revision, "inputTokens": tin, "outputTokens": tout,
                  "outcome": outcome, "detail": detail}
        self.calls.append(record)
        if self.journal:
            with self.journal.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, sort_keys=True) + "\n")


# ====================================================================== check and render
def check(root: Path = ROOT) -> list[str]:
    errors = []
    catalog = load_catalog(root / "platform/models/catalog.yaml")
    deployments, aliases = catalog["deployments"], catalog["aliases"]
    agents = yaml.safe_load((root / "platform/agents/agents.yaml").read_text())["agents"]
    for name, a in agents.items():
        if a["model"] not in aliases:
            errors.append(f"{name}: model alias {a['model']} is not in the model catalog")
        elif name not in aliases[a["model"]]["callers"]:
            errors.append(f"{name}: alias {a['model']} does not list it as a caller, so it has no budget")
    for alias, spec in aliases.items():
        live = [r for r in spec["routes"] if r["weight"] > 0]
        if not live:
            errors.append(f"{alias}: no route has a weight above 0")
        for r in spec["routes"] + [{"deployment": f} for f in spec["fallbacks"]]:
            d = deployments.get(r["deployment"])
            if d is None:
                errors.append(f"{alias}: routes to {r['deployment']}, which is not a deployment")
            elif r.get("weight", 1) > 0 and not d.get("evaluation", {}).get("passed"):
                errors.append(f"{alias}: routes traffic to {r['deployment']}, which has not passed an evaluation")
        if not spec["fallbacks"]:
            errors.append(f"{alias}: needs at least one fallback deployment")
        elif set(spec["fallbacks"]) & {r["deployment"] for r in live}:
            errors.append(f"{alias}: a fallback must not also be a live route")
        for caller in spec["callers"]:
            if caller not in agents:
                errors.append(f"{alias}: caller {caller} is not an agent")
        for d in {r["deployment"] for r in spec["routes"]} | set(spec["fallbacks"]):
            if d in deployments and spec["maxOutputTokens"] >= deployments[d]["maxContextTokens"]:
                errors.append(f"{alias}: maxOutputTokens does not fit in {d}'s context")
    return errors


def render(root: Path = ROOT) -> dict[str, str]:
    """LiteLLM's proxy config, the per-agent key settings, and one LLMInferenceService per deployment."""
    catalog = load_catalog(root / "platform/models/catalog.yaml")
    # One LiteLLM model per deployment. The agents' client chooses the deployment for a case (order()),
    # so every run of a case reaches the same model; LiteLLM enforces keys, limits, fallbacks and cooldowns.
    model_list, fallbacks = [], []
    for alias, spec in catalog["aliases"].items():
        for name in [r["deployment"] for r in spec["routes"]] + spec["fallbacks"]:
            if any(m["model_name"] == name for m in model_list):
                continue
            d = catalog["deployments"][name]
            model_list.append({
                "model_name": name,
                "litellm_params": {"model": f"hosted_vllm/{d['model']}",
                                   "api_base": f"http://{name}.{NAMESPACE}.svc.cluster.local/v1",
                                   "timeout": spec["timeoutSeconds"], "max_tokens": spec["maxOutputTokens"]},
                "model_info": {"id": name, "alias": alias, "revision": d["revision"]}})
        for r in spec["routes"]:
            fallbacks.append({r["deployment"]: list(spec["fallbacks"])})
    config = {"model_list": model_list,
              "router_settings": {"routing_strategy": "simple-shuffle", "fallbacks": fallbacks, "num_retries": 0,
                                  "allowed_fails": catalog["gateway"]["failuresToOpen"],
                                  "cooldown_time": catalog["gateway"]["openSeconds"]},
              "litellm_settings": {"drop_params": False, "request_timeout": 60},
              "general_settings": {"master_key": "os.environ/LITELLM_MASTER_KEY",
                                   "database_url": "os.environ/LITELLM_DATABASE_URL"}}
    keys = [{"key_alias": caller,
             "models": [r["deployment"] for r in spec["routes"]] + spec["fallbacks"],
             "rpm_limit": lim["requestsPerMinute"],
             "tpm_limit": None, "max_budget": None, "budget_duration": "1d",
             "metadata": {"tokensPerDay": lim["tokensPerDay"], "spiffe":
                          f"spiffe://harrowquay.platform/ns/hq-intelligence/sa/{caller}"}}
            for alias, spec in catalog["aliases"].items() for caller, lim in spec["callers"].items()]
    manifests = []
    for name, d in catalog["deployments"].items():
        manifests.append({
            "apiVersion": "serving.kserve.io/v1alpha2", "kind": "LLMInferenceService",
            "metadata": {"name": name, "namespace": NAMESPACE,
                         "labels": {"harrowquay.platform/revision": d["revision"]}},
            "spec": {"model": {"uri": f"pvc://model-store/{d['model']}/{d['revision']}", "name": d["model"]},
                     "replicas": 1,
                     "template": {"spec": {"containers": [{
                         "name": "vllm",
                         "args": [f"--max-model-len={d['maxContextTokens']}"],
                         "resources": {"limits": {"nvidia.com/gpu": str(d["gpus"])},
                                       "requests": {"nvidia.com/gpu": str(d["gpus"])}}}]}},
                     "router": {"gateway": {"managed": {}}, "route": {"httpRoute": {}}, "scheduler": {"pool": {}}}}})
    header = "# Generated by `make models` from platform/models/catalog.yaml. Do not edit. Chapter 17.\n"
    return {
        "platform/models/litellm-config.yaml": header + yaml.safe_dump(config, sort_keys=False),
        "platform/models/litellm-keys.json": json.dumps(keys, indent=2) + "\n",
        "platform/models/kserve.yaml": header + yaml.safe_dump_all(manifests, sort_keys=False),
    }


# ====================================================================== the busy afternoon
def afternoon(directory: Path) -> ModelGateway:
    """Tuesday 2 June, 14:00 to 14:08, on the lab gateway alone.

    14:00  a replenishment backfill sends 120 requests in a minute; the promotion agent sends 2
    14:02  planner-a starts timing out; three failures take it out of rotation; planner-b answers
    14:05  planner-a is back; after its 120 seconds out, one trial request finds it healthy
    14:07  planner-c gets 10% of cases: the same cases reach it every time
    """
    from harrowquay_estate.domain import Clock
    clock = Clock()
    clock.set(datetime.fromisoformat("2026-06-02T14:00:00-05:00"))
    gw = ModelGateway(clock, directory / "usage.jsonl")
    msg = [{"role": "system", "content": "x" * 400}, {"role": "user", "content": json.dumps({
        "decision": "DC-PROMO-REBAL", "subject": {"sku": "HOME-114", "location": "DC-CENTRAL"}, "facts": {}})}]
    rmsg = [{"role": "system", "content": "x" * 400}, {"role": "user", "content": json.dumps({
        "decision": "DC-REPLEN-RELEASE", "subject": {"sku": "OUT-220", "supplier": "SUP-OUT-01", "quantity": 120,
                                                     "destination": "DC-WEST"}, "facts": {}})}]
    for i in range(120):
        try:
            gw.complete_as("replenishment-agent", "planner", rmsg, {"harrowquay.platform/caseId": f"REPLEN-BACKFILL-{i:03d}"})
        except ModelError:
            pass
        if i in (40, 80):
            gw.complete_as("promo-rebalance-agent", "planner", msg, {"harrowquay.platform/caseId": f"PROMO-AFTERNOON-{i}"})
    clock.set(datetime.fromisoformat("2026-06-02T14:02:00-05:00"))
    healthy = gw.backends["planner-a"]
    gw.backends["planner-a"] = DownBackend()
    for i in range(5):
        clock.set(datetime.fromisoformat(f"2026-06-02T14:02:{i * 10:02d}-05:00"))
        gw.complete_as("promo-rebalance-agent", "planner", msg, {"harrowquay.platform/caseId": f"PROMO-OUTAGE-{i}"})
    gw.backends["planner-a"] = healthy
    clock.set(datetime.fromisoformat("2026-06-02T14:05:00-05:00"))
    gw.complete_as("promo-rebalance-agent", "planner", msg, {"harrowquay.platform/caseId": "PROMO-RECOVERED"})
    clock.set(datetime.fromisoformat("2026-06-02T14:07:00-05:00"))
    gw.catalog["aliases"]["planner"]["routes"] = [{"deployment": "planner-a", "weight": 90},
                                                  {"deployment": "planner-c", "weight": 10}]
    for i in range(20):
        clock.set(datetime.fromisoformat(f"2026-06-02T14:07:{i * 2:02d}-05:00"))
        gw.complete_as("promo-rebalance-agent", "planner", msg, {"harrowquay.platform/caseId": f"PROMO-CANARY-{i:02d}"})
    return gw


def summarize(calls: list[dict]) -> list[str]:
    lines = []
    by = {}
    for c in calls:
        key = (c["at"][11:16], c["caller"], c["outcome"], c["deployment"] or "-")
        by[key] = by.get(key, 0) + 1
    for (at, caller, outcome, deployment), n in by.items():
        lines.append(f"{at}  {caller:<22} {outcome:<17} {deployment:<10} x{n}")
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_tools.model_gateway")
    parser.add_argument("command", choices=["check", "render", "afternoon", "usage"])
    parser.add_argument("path", nargs="?", type=Path)
    parser.add_argument("--check", action="store_true", help="with render: fail if the files are stale")
    args = parser.parse_args(argv)
    if args.command == "check":
        errors = check()
        for e in errors:
            print(f"FAIL  {e}")
        if not errors:
            c = load_catalog()
            print(f"ok    {len(c['aliases'])} alias(es), {len(c['deployments'])} deployments; "
                  "every agent has an alias and a budget; every routed deployment passed its evaluation")
        return 1 if errors else 0
    if args.command == "render":
        stale = []
        for rel, text in render().items():
            path = ROOT / rel
            if args.check:
                if not path.exists() or path.read_text() != text:
                    stale.append(rel)
            else:
                path.write_text(text)
                print(f"wrote {rel}")
        for rel in stale:
            print(f"FAIL  {rel} is out of date: run `make models`")
        return 1 if stale else 0
    if args.command == "afternoon":
        directory = args.path or ROOT / "build/models"
        if (directory / "usage.jsonl").exists():
            (directory / "usage.jsonl").unlink()
        gw = afternoon(directory)
        print("\n".join(summarize(gw.calls)))
        return 0
    calls = [json.loads(l) for l in args.path.read_text().splitlines() if l.strip()]
    print("\n".join(summarize(calls)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
