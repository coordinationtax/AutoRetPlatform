"""The decision workflow: the deterministic shell around agent reasoning. Chapters 13 and 14.

One workflow serves every decision contract. It decides only what happens next, from its input
and the results of its activities. It reads no clock but ctx.now(), touches no network, and
imports nothing but duration parsing, so the same code runs on the lab's engine
(harrowquay_tools.durable) and inside Temporal's workflow sandbox (harrowquay_tools.temporal_adapter).

    opened -> gathering-context -> deciding -> [awaiting-approval] -> committing -> verifying -> closed
                     every state before closed can go to escalated instead

Chapter 15 routes approvals through the task service: the workflow hands it the whole intent and
the reasons it is deciding again, and a rejection ends the decision. Chapter 14 adds recovery. Before committing, the workflow rechecks the premises the agent's intent
rests on; if one changed, it abandons the preparations and decides again, at most MAX_RUNS times.
Commits run as a saga, compensable first and irreversible last; if one fails, the commits already
made are compensated in reverse order, and a compensation that fails is handed to people by name.
"""

from __future__ import annotations

from .durations import parse_duration


MAX_RUNS = 3


def decision_workflow(ctx, inp: dict):
    """The deterministic shell. Everything it knows arrives as input or as an activity's result."""
    case, decision = inp["case"], inp["decision"]
    A = ctx.activity

    def escalate(reason):
        yield A("tasks.escalate", case, inp["queue"], reason)
        yield A("case.transition", case, "escalated", None, reason)
        return {"outcome": "escalated", "reason": reason}

    yield A("case.transition", case, "gathering-context")
    changed: list[str] = []
    for run in range(1, MAX_RUNS + 1):
        if run > 1:
            yield A("case.transition", case, "deciding", None, "decide again: " + "; ".join(changed))
        context = yield A("context.assemble", case, decision, inp["subject"])
        if not context["complete"]:
            return (yield from escalate("context below the contract's minimums: " + "; ".join(context["problems"])))
        if run == 1:
            yield A("case.transition", case, "deciding")
        intent = yield A("agent.run", case, decision, inp["subject"], run)
        if intent["action"] == "no-action":
            yield A("case.transition", case, "closed", "no-action", intent["rationale"])
            return {"outcome": "no-action", "intent": intent["id"]}
        if intent["action"] == "escalate":
            return (yield from escalate(intent["rationale"]))

        # Approvals are collected per preparation: each signed approval names the one it approves.
        approvals: dict[str, list[str]] = {p["preparation"]: [] for p in intent["preparations"]}
        if inp["autonomyLevel"] <= 3 and inp["approvers"]:
            yield A("case.transition", case, "awaiting-approval")
            deadline = ctx.now() + parse_duration(inp["approvalWithin"])
            # The task service builds an evidence pack per role; `changed` tells approvers why they are asked again.
            yield A("tasks.request_approval", case, decision, inp["approvers"], intent, deadline.isoformat(), changed)
            given: set[str] = set()
            while given != set(inp["approvers"]):
                approval = yield ctx.signal("approval", until=deadline)
                if approval is None:
                    yield A("gateway.abandon", case, decision, intent["preparations"], "approval not given")
                    missing = ", ".join(sorted(set(inp["approvers"]) - given))
                    return (yield from escalate(f"approval not given within {inp['approvalWithin']}: {missing}"))
                if approval.get("rejected"):
                    yield A("gateway.abandon", case, decision, intent["preparations"], "rejected by an approver")
                    return (yield from escalate(f"rejected by {approval['by']} ({approval['role']}): "
                                                f"{approval['rejected']}"))
                if approval["role"] in inp["approvers"] and approval["role"] not in given \
                        and set(approval["tokens"]) == set(approvals):
                    given.add(approval["role"])
                    for prep, token in approval["tokens"].items():
                        approvals[prep].append(token)

        # Did anything the decision rests on change while it waited?
        check = yield A("decision.recheck", case, intent)
        if check["ok"]:
            break
        changed = check["reasons"]
        yield A("gateway.abandon", case, decision, intent["preparations"], "premises changed: " + "; ".join(changed))
    else:
        return (yield from escalate(f"premises changed on each of {MAX_RUNS} decisions: " + "; ".join(changed)))

    # The saga: compensable commits first, the irreversible one last.
    yield A("case.transition", case, "committing")
    order = sorted(intent["preparations"], key=lambda p: p["capability"] in inp["irreversible"])
    done: list[dict] = []
    for n, prep in enumerate(order, 1):
        result = yield A("gateway.commit", case, decision, prep, approvals[prep["preparation"]], intent["id"],
                         f"{case}/commit/{run}/{n}")
        if result["outcome"] in ("committed", "replayed"):
            done.append(dict(prep, result=result["result"], ledger=result["ledger"]))
            continue
        why = f"{prep['capability']} {result['outcome']}: " + "; ".join(result["reasons"])
        yield A("gateway.abandon", case, decision, order[n:], "an earlier commit in the saga failed")
        undone, stuck = [], []
        for earlier in reversed(done):
            outcome = yield A("gateway.compensate", case, decision, earlier, f"{case}/compensate/{earlier['ledger']}")
            (undone if outcome["outcome"] in ("committed", "replayed") else stuck).append(
                f"{earlier['capability']} (ledger {earlier['ledger']})")
        if stuck:
            return (yield from escalate(f"{why}. Compensation failed for {', '.join(stuck)}: restore by hand"
                                        + (f"; compensated {', '.join(undone)}" if undone else "")))
        return (yield from escalate(why + (f"; compensated {', '.join(undone)}" if undone else "")))

    yield A("case.transition", case, "verifying")
    correlate = inp["verification"]["correlate"]
    keys = [d["result"][correlate] for d in done if correlate in d["result"]]
    deadline = ctx.now() + parse_duration(inp["verification"]["within"])
    waiting = set(keys)
    while waiting:
        seen = yield ctx.signal("verification", until=deadline)
        if seen is None:
            return (yield from escalate(f"outcome not verified within {inp['verification']['within']}: "
                                        + ", ".join(sorted(waiting))))
        waiting.discard(seen["key"])
    yield A("case.transition", case, "closed", "verified")
    return {"outcome": "verified", "keys": keys, "decisions": run}
