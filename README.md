# Harrowquay

The reference platform for *The Autonomous Retail Platform: An Architect's Guide to Building Agentic Retail*.

The book builds the shared platform that lets software agents make retail decisions quickly and within limits.
This repository is the finished platform, with the work of every chapter in it. It uses open-source tools and
runs on a laptop.

## Quick start

You need Python 3.11 or later, make and git.

```shell
git clone https://github.com/coordinationtax/AutoRetPlatform.git
cd AutoRetPlatform
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -e ".[dev]"
make check            # ends with 537 passed, 3 skipped
make monday-replay    # the book's story: Monday as it was, and on the platform
```

**New here? Follow [RUNNING.md](RUNNING.md).** It has every step, for Mac, Linux and Windows, with what you should see.

This is a teaching platform. The retailer and its people are invented, the lab's systems and AI model are
stand-ins, and the prices are illustrative. Review the code before you use any of it with real systems.

## Find your way around

| Folder | What is in it |
| --- | --- |
| `decisions/` | One folder per decision: its requirement and its contract |
| `capabilities/` | What agents and workflows can ask the business systems to do |
| `platform/` | The platform's configuration, and the files generated from it |
| `tools/` | The platform's code, in Python |
| `services/` | The ledger, case and task services, in Go |
| `estate/` | The simulated retailer's order, warehouse, purchasing and transport systems |
| `tests/` | The test suite |

The rest of this page lists the files each chapter explains. Commands from early chapters can print more than
the book shows there; Appendix B lists the differences.

## Chapter 1: requirements before components

Chapter 1 builds no infrastructure. It adds the first artifacts every later chapter depends on:

| Path | What it is |
| --- | --- |
| `schemas/architecture-requirement.schema.json` | The schema every requirement record must satisfy |
| `decisions/promo-rebalance/requirement.yaml` | The requirement record for the Monday promotion decision |
| `data/cases/*.jsonl` | The Monday case as it happened, and an illustrative replay on the platform |
| `tools/harrowquay_tools/` | The validator and the decision-clock tool |
| `tests/` | Tests that keep speed and authority together from the first commit |

## Chapter 2: the blueprint as code

| Path | What it is |
| --- | --- |
| `platform/blueprint.yaml` | All 35 components: plane, role, guarantees, open-source default and license, dependencies |
| `schemas/platform-blueprint.schema.json` | The schema the blueprint must satisfy |
| `tools/harrowquay_tools/blueprint.py` | Eight fitness checks (F1 to F8) and the component-table renderer |
| `schemas/structured-intent.schema.json` | What an agent may propose |
| `schemas/action-request.schema.json` | What a workflow may ask the capability gateway to do |
| `examples/contracts/` | The Monday replay's intent and commit request |
| `docs/components.md` | Generated from the blueprint by `make docs`; a test keeps it current |

## Chapter 3: decisions as specifications

| Path | What it is |
| --- | --- |
| `schemas/decision-contract.schema.json` | The eleven parts of a decision contract |
| `decisions/*/contract.yaml` | Contracts for promotional rebalancing (Level 3) and replenishment release (Level 4) |
| `decisions/replenishment-release/requirement.yaml` | The requirement record for the patio decision |
| `tools/harrowquay_tools/contract.py` | Checks, compiles and version-checks contracts; writes `build/decisions/<id>/` |
| `tools/harrowquay_tools/policy.py` | The reference policy evaluator and the replay tool |
| `examples/decisions/` | The patio order and the split order, replayable with `make replay` |
| `examples/promotions/` | A promotion disguised as a minor version, which the bump check refuses |

## Chapter 4: the lab

| Path | What it is |
| --- | --- |
| `estate/harrowquay_estate/` | The simulated estate: order, warehouse, procurement and transportation systems with their rules, an outbox and an HTTP API (standard library only) |
| `estate/Dockerfile`, `estate/deploy/` | The estate image and its Deployment and Service in `hq-estate` |
| `lab/kind-config.yaml` | A three-node kind cluster |
| `platform/namespaces.yaml` | The seven namespaces, generated from the blueprint by `make namespaces` |
| `tools/harrowquay_tools/lab.py` | The namespace generator |

```shell
make monday     # seed a fresh estate and replay the Monday promotion
make estate     # seed and serve the estate on :8080
make lab-up     # create the kind cluster and deploy the namespaces and the estate
make lab-down   # delete the cluster
```

## Chapter 5: cluster, GitOps and generated policy

| Path | What it is |
| --- | --- |
| `platform/network/policies.yaml` | 50 network policies generated from the blueprint (`make network`) |
| `platform/mesh/policies.yaml` | Strict mutual TLS and 29 authorization policies (`make mesh`) |
| `platform/admission/policies.yaml` | Four ValidatingAdmissionPolicies with bindings (`make admission`) |
| `platform/gitops/` | The Argo CD root application, five child applications, the agents ApplicationSet (Chapter 6) and the health-check patch |
| `platform/versions.yaml` | Pinned versions of Argo CD and Istio |
| `lab/probes/` | Jobs that prove on a running cluster that agents cannot reach the estate |
| `tools/harrowquay_tools/netpol.py` | The network policy generator and reachability checker |
| `tools/harrowquay_tools/verify.py` | Compares a running cluster with the repository |

```shell
make generate     # regenerate everything derived from the blueprint
make bootstrap    # install Istio (ambient) and Argo CD, then apply the root application
make lab-probes   # the agent probe must fail to connect; the gateway probe must succeed
make lab-verify   # report drift between the cluster and the repository
```

## Chapter 6: golden paths

| Path | What it is |
| --- | --- |
| `templates/new-decision/` | Backstage software template: requirement record, Level 1 contract and catalog entry |
| `templates/new-agent/` | Backstage software template: an admitted, isolated agent deployment in `hq-intelligence` |
| `catalog/platform.yaml` | The software catalog generated from the blueprint and `decisions/` (`make catalog`) |
| `catalog/locations.yaml` | Register this once in your Backstage app |
| `agents/` | One folder per agent; the `harrowquay-agents` ApplicationSet deploys each |
| `examples/golden-paths/` | Example answers for both paths |
| `tools/harrowquay_tools/scaffold.py` | Runs either template from the command line, with the same schema and skeleton |
| `tools/harrowquay_tools/catalog.py` | The catalog generator |

```shell
make new-decision ANSWERS=examples/golden-paths/markdown-release.yaml
make new-agent ANSWERS=examples/golden-paths/markdown-agent.yaml
make catalog
```

A generated contract fails `make decisions` until its reviewers fill in the `to-be-agreed`
fields and add their approvals. That is intended: a golden path never grants authority.

## Chapter 7: systems of record and the three truths

| Path | What it is |
| --- | --- |
| `platform/data/truths.yaml` | The truth catalog: every estate table's truth and owner, every event's topic |
| `platform/data/kafka-topics.yaml` | Generated Strimzi `KafkaTopic` resources (`make truths`) |
| `platform/data/debezium-outbox.yaml` | Generated Debezium outbox connector for a PostgreSQL estate |
| `platform/data/iceberg-tables.sql` | Generated Trino DDL for the raw event history |
| `platform/data/queries/reserved-as-of.sql` | A point-in-time question for the history |
| `estate/harrowquay_estate/capture.py` | The lab's change capture: snapshot, then the outbox, at least once |
| `tools/harrowquay_tools/inventory.py` | The inventory-state model, reconciliation and the three-answer comparison |

```shell
make truths-check   # every table has a truth, every event a topic
make inventory      # Monday with change capture, reconciled with the warehouse
python -m harrowquay_tools.inventory project build/topics --sku HOME-114 --as-of 2026-06-01T09:00:00-05:00
```

The outbox gained a `domain` column in this chapter; delete databases created by earlier chapters.

## Chapter 8: shared meaning

| Path | What it is |
| --- | --- |
| `platform/data/models.yaml` | Staging and mart models, and the data contract (column tests) each keeps |
| `platform/data/measures.yaml` | Every business measure, defined once, with an owner; refused names |
| `platform/data/dbt/` | Generated dbt project for Trino on Iceberg (`make meaning`) |
| `platform/data/cube/model/` | Generated Cube data model |
| `data/master/product-identifiers.csv` | The GTIN crosswalk: master truth |
| `examples/master/harbor-ceramics-2026-06.csv` | A supplier catalog feed to match |
| `tools/harrowquay_tools/semantic.py` | Catalog checks, generators and the reference evaluator |
| `tools/harrowquay_tools/lake.py` | The lab lakehouse on SQLite, contract tests, measures, OpenLineage events |
| `tools/harrowquay_tools/lineage.py` | Design-time lineage from measure to system of record |
| `tools/harrowquay_tools/master.py` | Identity matching with a steward queue |

```shell
make lake       # Monday's measures from one definition each
make lineage    # where fill_rate comes from
make master     # match a supplier catalog
```

## Chapter 9: the context service

| Path | What it is |
| --- | --- |
| `platform/data/facts.yaml` | The fact catalog: every fact agents may receive, its truth, age, confidence and invalidating events |
| `data/reference/` | Reference documents with owner, status and effective date; only approved ones are served |
| `tools/harrowquay_tools/context.py` | The context service: assembly, revalidation, catalog check, Monday replay |
| `tools/harrowquay_tools/memory.py` | Agent memory: scoped, expiring, never a source of facts |

```shell
make context-check   # coverage of each decision's facts
make context         # assemble at 8:25 Monday, revalidate at 9:05 and 9:45
```

## Chapter 10: business capabilities

| Path | What it is |
| --- | --- |
| `capabilities/map.yaml` | Approved verbs and nouns, and the capabilities each decision needs |
| `capabilities/*.yaml` | One contract per capability: parameters, limitable quantities, classes, events, steps and compensations |
| `schemas/capability.schema.json` | Schema for capability contracts |
| `tools/harrowquay_tools/capabilities.py` | Catalog check, capability map, and the capability layer (prepare, commit, idempotency, sweep) |

```shell
make capabilities-check   # naming, classes, events, step order, contract limits
make capabilities         # the capability map for the five decisions
```

## Chapter 11: the capability gateway

| Path | What it is |
| --- | --- |
| `tools/harrowquay_tools/gateway.py` | The capability gate: seven checks in order, the switch, generated files, the demo |
| `tools/harrowquay_tools/ledger.py` | The hash-chained decision ledger as the lab writes it; `verify` and `show` |
| `tools/harrowquay_tools/tokens.py` | Signed caller and approval tokens (the lab's stand-in for JWT-SVIDs and the task service's signatures) |
| `platform/gateway/callers.yaml`, `people.yaml` | Who may call, for which decisions and classes; who holds approver and switch roles |
| `platform/gateway/envoy-gateway.yaml` | Generated Envoy Gateway manifests: routes for active capabilities, JWT-SVID verification |
| `platform/policy/harrowquay/capability.rego` | The gateway's policy for Open Policy Agent |
| `platform/policy/data.json`, `conformance.json` | Generated OPA bundle data and the cases both policy implementations must pass |
| `services/ledger/` | The decision ledger service, in Go (standard library only) |

```shell
make gateway-check        # callers, people and contracts agree; generated files are current
make gate                 # Monday and Wednesday through the gate; print and verify the ledger
make ledger-test          # the Go ledger service's tests
make policy-conformance   # OPA against the reference evaluator (needs the opa binary)
```

## Chapter 12: events, tools and agent protocols

| Path | What it is |
| --- | --- |
| `platform/events/catalog.yaml` | Every business event type: owner, subject, data schema, version |
| `platform/events/registry.lock.json` | The event schema versions last released |
| `platform/events/schemas/`, `asyncapi.yaml` | Generated: one JSON Schema per event type; the topics in AsyncAPI 3.0 |
| `tools/harrowquay_tools/events.py` | Catalog check, compatibility rules, schema and AsyncAPI generation, event validation |
| `platform/tools/tool-server.yaml` | The tool server's identity, audience and per-run limits |
| `tools/harrowquay_tools/toolserver.py` | The tool server: tools from capabilities, calls through the gateway as a delegate |
| `tools/harrowquay_tools/toolserver_mcp.py` | The tool server on the Model Context Protocol, over streamable HTTP (`pip install '.[mcp]'`) |
| `platform/gateway/mesh-callers.yaml` | Generated: per-caller mesh policies (agents reach the tool server, not the gateway) |
| `platform/agents/cards/` | Generated: an A2A agent card for every registered agent |

```shell
make events-check         # event catalog, compatibility, generated files and agent cards
make events               # regenerate event schemas, AsyncAPI and agent cards
make events-release       # record current event schema versions as released
make tools                # what the replenishment agent sees, and Friday's run through the tool server
make tool-server          # serve the lab's tools over MCP on :8080
```

## Chapter 13: durable orchestration

| Path | What it is |
| --- | --- |
| `platform/cases/lifecycle.json` | The case lifecycle and its decision-clock stamps, read by Python and Go |
| `platform/cases/triggers.yaml` | Which events open which cases, and which events verify them |
| `tools/harrowquay_tools/cases.py` | The case service as the lab runs it; `show` and `clock` for a journal |
| `tools/harrowquay_tools/durable.py` | The lab's durable workflow engine: history, replay, signals, deadlines |
| `tools/harrowquay_tools/decision_workflow.py` | The one decision workflow, deterministic and import-free |
| `tools/harrowquay_tools/workflows.py` | Its activities, the case starter, and Monday on the platform |
| `tools/harrowquay_tools/temporal_adapter.py` | The same workflow on Temporal (`pip install '.[temporal]'`) |
| `services/cases/` | The case service, in Go (standard library only) |

```shell
make orchestrate          # Monday on the platform: event to case to workflow to verified, with its clock
make cases-test           # the Go case service's tests
```

## Chapter 14: failure, recovery and compensation

Chapter 14 changes the files above rather than adding new ones: the decision workflow rechecks the
premises an intent names before committing and decides again if they changed; commits run as a saga,
reversible first and irreversible last, with compensation in reverse through the gateway
(`compensates`, citing the ledger record it undoes); workflows may `abandon` preparations; activities
can fail as `NonRetryable`. Tests are in `tests/test_recovery.py`.

```shell
make recover              # Monday with a later threshold: PO-07781 changes mid-approval and the case is decided again
```

## Chapter 15: humans in the loop

| Path | What it is |
|---|---|
| `tools/harrowquay_tools/tasks.py` | The task service (lab): evidence packs, dwell and attestation checks, reminders, delegation, escalation queues, the rubber-stamp report |
| `services/tasks/` | The task service in Go: same journal, rules and signed approvals, over HTTP |
| `platform/tasks/rules.json` | Minimum dwell, reminder points, paging delay and the report's flag thresholds |
| `platform/tasks/queues.yaml` | Escalation queues, who works them and who is paged; `roster.json` is generated from it for the Go service |
| `capabilities/*.yaml` (`spec.summary`) | How a person reads one call, used in evidence packs and their questions |

Approvals now name the hash of the evidence pack the approver saw, and the ledger keeps it. The lab's
durable engine accepts a signal sent from inside a running activity. Tests are in `tests/test_tasks.py`.

```shell
make humans               # the recovery morning through the task service, with a hurried approver
make tasks-check          # every contract's queue is staffed; the Go roster is current
make tasks-test           # the Go task service's tests
```

## Chapter 16: the agent runtime

| Path | What it is |
|---|---|
| `tools/harrowquay_tools/agent_runtime.py` | The agent graph (observe, think, read, check, prepare, emit), the platform's checks on a proposal, the lab model |
| `tools/harrowquay_tools/graph.py` | A small state-graph engine with checkpoints, shaped like LangGraph's API |
| `tools/harrowquay_tools/langgraph_adapter.py` | The same graph on LangGraph with PostgreSQL checkpoints (untested in the lab) |
| `platform/agents/agents.yaml` | One agent per decision: model alias, instructions, budget |
| `platform/agents/prompts/` | The agents' instructions |
| `schemas/structured-intent.schema.json` | Now with `outcome`, each action's `preparation`, and `premises` |

The decision workflow's `agent.run` activity now runs the graph; intents are written to
`<dir>/agents/intents/` and checkpoints to `<dir>/agents/checkpoints.jsonl`. Evidence packs show the
agent's alternatives, assumptions and confidence. Tests are in `tests/test_agent_runtime.py`.

```shell
make agents               # Monday through the agent graph: the graph, the first run's trace, its intent validated
make agents-check         # every decision has an agent with instructions, a card and a budget
pip install -e ".[agents]"  # LangGraph, to run the graph on it
```

## Chapter 17: the model gateway

| Path | What it is |
|---|---|
| `platform/models/catalog.yaml` | Deployments (one model at one revision, with its evaluation) and aliases (routes, fallbacks, per-agent budgets) |
| `tools/harrowquay_tools/model_gateway.py` | The lab gateway: caller checks, per-agent rate and token budgets, case-sticky weighted routes, circuit breaking, fallbacks, a usage journal; check and render |
| `platform/models/litellm-config.yaml`, `litellm-keys.json` | LiteLLM's proxy config and one key per agent, rendered from the catalog |
| `platform/models/kserve.yaml` | One KServe LLMInferenceService per deployment, rendered from the catalog |

Agents now call `planner` through the gateway; each intent records the deployment and revision that
answered in `metadata.models`, and usage is journaled to `<dir>/models/usage.jsonl`. Tests are in
`tests/test_model_gateway.py`.

```shell
make models               # render LiteLLM and KServe configuration from the catalog
make models-check         # catalog, agents and evaluations agree; rendered files are current
make afternoon            # the busy-afternoon replay: a runaway agent, an outage, a canary
```

## Chapter 18: agents working together

| Path | What it is |
|---|---|
| `tools/harrowquay_tools/a2a.py` | The A2A hub: who may ask whom, depth and cycle limits, questions per run, one-question delegation tokens, the delegation journal; mesh rules |
| `platform/agents/agents.yaml` | Now with the freight agent (a helper with one skill), the rebalancing agent's `delegates`, and platform `delegation` limits |
| `platform/agents/prompts/freight.md` | The freight agent's instructions |
| `capabilities/get-freight-options.yaml` | A new read: every freight service on a lane, with cost and arrival |
| `decisions/promo-rebalance/contract.yaml` | 2.0.0, re-approved: freight options may be read in its cases, `via: freight-agent` only |
| `platform/agents/mesh-delegations.yaml` | Generated: only a helper's askers may reach its A2A endpoint |

Helpers are registered at the gateway as kind `helper` (read only, listed capabilities only). The
agent runtime answers delegated questions with the same graph and checks; answers are evidence the
asking agent can cite. Tests are in `tests/test_a2a.py`.

```shell
make delegate             # the recovery morning; the freight agent asked once per run; both traces
make a2a-check            # delegation limits within bounds; mesh rules current
```

## Chapter 19: identity, authorization and secrets

| Path | What it is |
|---|---|
| `platform/trust/workloads.yaml` | Platform workloads that are not gateway callers; with `callers.yaml`, every workload identity |
| `platform/trust/secrets.yaml` | Every secret and key: OpenBao path, kind, owner, readers, lifetime |
| `platform/trust/duties.yaml` | Roles one person may not hold together |
| `tools/harrowquay_tools/trust.py` | The checks, the renderers, the access report and the leaver replay |
| `platform/trust/spire/`, `openbao/`, `keycloak-realm.json` | Generated: one SPIRE registration per workload, one OpenBao policy and JWT role per reader, the Keycloak realm's roles and clients |
| `docs/access.md` | Generated: who can do what, every workload and every person |

Tokens now name their key (`kid`) and verifiers accept keyrings, so keys rotate without downtime;
the Go task service signs the same way. Tests are in `tests/test_trust.py`.

```shell
make trust-check          # identities, secrets, duties and generated files agree
make access               # who can do what
make leaver               # Tom leaves at 9:53; his 9:52 approval does not survive to the 9:55 commit
```

## Chapter 20: guardrails and the decision ledger

| Path | What it is |
|---|---|
| `platform/guardrails/rules.yaml` | Personal-data recognizers, secret patterns and instruction phrases, and where each applies |
| `platform/guardrails/retention.yaml` | How long every journal is kept; personal data only in the PII vault |
| `tools/harrowquay_tools/guardrails.py` | The guard: masks into the PII vault, withholds instruction-like sentences, blocks secrets; erasure |
| `tools/harrowquay_tools/record.py` | The decision record: one case from every journal, its story, eight verification checks, anchoring |

The guard runs on tool results and helper answers (context), on every model call (input and
output), on the intent's words, and on what the gateway writes to the ledger. Carrier remarks now
pass through freight quotes, which is how personal data and an injection reach the lab. Tests are
in `tests/test_record.py`.

```shell
make guarded              # the recovery morning with a carrier remark carrying a phone, an email and an instruction
make record               # that case's decision record, minute by minute, then its eight checks
make record-check         # every journal has a retention rule
```

## Chapter 21: observability and evaluation

| Path | What it is |
|---|---|
| `platform/observability/slos.yaml` | Service levels on the decision clock, model availability and kept promises, each with an owner |
| `tools/harrowquay_tools/observe.py` | One trace per case (OpenTelemetry GenAI span names), Prometheus metrics, SLO reports, rendered Collector config and PrometheusRule |
| `tools/harrowquay_tools/outcomes.py` | Was the decision right: arrival, backorders and broken promises, read from the systems' event streams |
| `platform/evals/dc-promo-rebal.yaml` | Five golden cases for the rebalancing decision |
| `tools/harrowquay_tools/evaluate.py` | Runs the real agent graph at each case's moment, pinned to one deployment; grades; gates; harvests |
| `platform/evals/results/` | The latest result for each deployment; the model catalog must agree with it |

The lab's planner-c is the same model with newer weights: cheaper, and it no longer extends the
delivery promise when a supplier short-confirms. The suite blocks it. Tests are in `tests/test_observe.py`.

```shell
make observe              # Monday and the recovery morning: outcomes, service levels, the trace
make evals                # planner-c against planner-a on the decision suite
make observability        # render build/observability/collector.yaml and prometheus-rule.yaml
```

## Chapter 22: platform as a product

| Path | What it is |
|---|---|
| `platform/product/journey.yaml` | The onboarding journey as eight checkable steps, waivers with owners and dates, what the next autonomy level needs |
| `platform/product/rates.yaml` | Illustrative internal rates for models and approvers' attention; replace with your finance team's |
| `platform/product/support.yaml` | Support tiers by autonomy level, and the platform's promises |
| `platform/product/deprecations.yaml` | What is being retired, what replaces it, when; ninety days' notice |
| `tools/harrowquay_tools/product.py` | Journey, scorecard, consumers, deprecation checks, the product page |
| `docs/product.md` | The page decision teams read, generated |

Tests are in `tests/test_product.py`.

```shell
make journey              # where every decision stands
make scorecard            # what each decision costs and whether it worked, for both mornings
make product              # regenerate docs/product.md
```

## Chapter 23: replaying Monday

| Path | What it is |
|---|---|
| `decisions/promise-truth/` | A new decision, started from the golden path: extend web delivery promises when a supplier short-confirms, at level 4 |
| `platform/agents/prompts/promise-truth.md` | Its agent's instructions |
| `platform/cases/triggers.yaml` | Its trigger, which stands aside while a rebalancing case for the same SKU is still deciding |
| `platform/evals/dc-promise-truth.yaml` | Its five golden cases; results now live in `platform/evals/results/<suite>/` |
| `tools/harrowquay_tools/replay.py` | Monday three ways, on one clock |

`workflows.monday(..., decisions=workflows.BEFORE_CHAPTER_23)` replays the platform as Chapter 22
left it; earlier chapters' tests use it. Tests for this chapter are in `tests/test_replay.py`.

```shell
make monday-replay        # Monday as it was, on the platform as Chapter 22 left it, and today
make journey              # three decisions, two complete
```

## License

Apache License 2.0. See `LICENSE`.
