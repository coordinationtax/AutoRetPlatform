# Harrowquay reference platform.
PYTHON ?= python3
export PYTHONPATH := tools:estate

.PHONY: check validate blueprint contracts decisions replay docs namespaces network mesh admission catalog new-decision new-agent truths-check truths capture inventory meaning-check meaning lake lineage master context-check context capabilities-check capabilities gateway-check gateway gate ledger-test policy-conformance events-check events events-release cards tools tool-server orchestrate cases-test recover tasks-check tasks humans tasks-test agents-check agents models-check models afternoon a2a a2a-check delegate trust trust-check access leaver guarded record record-check observe observability observability-check evals evals-check journey scorecard product product-check monday-replay generate manifests estate monday clock test lab-up lab-down bootstrap lab-probes lab-verify

check: validate blueprint contracts decisions truths-check meaning-check context-check capabilities-check gateway-check events-check ledger-test cases-test tasks-check tasks-test agents-check models-check a2a-check trust-check record-check observability-check evals-check product-check manifests test   ## everything a pull request must pass

validate:                   ## Chapter 1: architecture requirement records
	$(PYTHON) -m harrowquay_tools.validate decisions/*/requirement.yaml

blueprint:                  ## Chapter 2: platform blueprint fitness checks
	$(PYTHON) -m harrowquay_tools.blueprint check

contracts:                  ## Chapter 2: contract examples against their schemas
	$(PYTHON) -m harrowquay_tools.contracts examples/contracts/*.yaml

decisions:                  ## Chapter 3: check and compile every decision contract
	$(PYTHON) -m harrowquay_tools.contract compile decisions/*/contract.yaml

replay: decisions           ## Chapter 3: replay the patio order against its contract
	$(PYTHON) -m harrowquay_tools.policy replay examples/decisions/patio-sunday.yaml
	$(PYTHON) -m harrowquay_tools.policy replay examples/decisions/patio-split.yaml

namespaces:                 ## Chapter 4: regenerate platform/namespaces.yaml from the blueprint
	$(PYTHON) -m harrowquay_tools.lab namespaces > platform/namespaces.yaml

network:                    ## Chapter 5: regenerate network policies from the blueprint
	$(PYTHON) -m harrowquay_tools.netpol render > platform/network/policies.yaml

mesh:                       ## Chapter 5: regenerate mesh authorization from the blueprint
	$(PYTHON) -m harrowquay_tools.mesh > platform/mesh/policies.yaml

admission:                  ## Chapter 5: regenerate admission policies from the blueprint
	$(PYTHON) -m harrowquay_tools.admission render > platform/admission/policies.yaml

catalog:                    ## Chapter 6: regenerate the developer portal catalog
	$(PYTHON) -m harrowquay_tools.catalog > catalog/platform.yaml

new-decision:               ## Chapter 6: golden path for a decision, e.g. make new-decision ANSWERS=answers.yaml
	$(PYTHON) -m harrowquay_tools.scaffold new-decision --answers $(ANSWERS)

new-agent:                  ## Chapter 6: golden path for an agent, e.g. make new-agent ANSWERS=agent.yaml
	$(PYTHON) -m harrowquay_tools.scaffold new-agent --answers $(ANSWERS)

truths-check:               ## Chapter 7: every estate table has a truth, every event a topic
	$(PYTHON) -m harrowquay_tools.truths check

truths:                     ## Chapter 7: regenerate Kafka topics, the Debezium connector and the Iceberg DDL
	$(PYTHON) -m harrowquay_tools.truths render

capture:                    ## Chapter 7: Monday with change capture: snapshot at 8:00, the scenario, then the stream
	rm -rf build/topics monday.db && $(PYTHON) -m harrowquay_estate seed --db monday.db
	$(PYTHON) -m harrowquay_estate.capture --db monday.db --log build/topics --at 2026-06-01T08:00:00-05:00
	$(PYTHON) -m harrowquay_estate scenario --db monday.db monday-promotion > /dev/null
	$(PYTHON) -m harrowquay_estate.capture --db monday.db --log build/topics

inventory: capture          ## Chapter 7: the inventory-state model, reconciled and compared
	$(PYTHON) -m harrowquay_tools.inventory reconcile build/topics --db monday.db
	$(PYTHON) -m harrowquay_tools.inventory compare build/topics --db monday.db --sku HOME-114

meaning-check:              ## Chapter 8: models, contracts and measures are consistent
	$(PYTHON) -m harrowquay_tools.semantic check

meaning:                    ## Chapter 8: regenerate the dbt project and the Cube model
	$(PYTHON) -m harrowquay_tools.semantic render

lake: capture               ## Chapter 8: build the lab lakehouse, test the contract, query Monday's measures
	$(PYTHON) -m harrowquay_tools.lake build build/topics --db monday.db --lake build/lake.db
	$(PYTHON) -m harrowquay_tools.lake measure units_demanded units_sold units_backordered fill_rate gross_margin_usd --by sku --where sku=HOME-114

lineage:                    ## Chapter 8: trace a measure back to its systems of record
	$(PYTHON) -m harrowquay_tools.lineage fill_rate

master: capture             ## Chapter 8: match a supplier's catalog feed against the product master
	$(PYTHON) -m harrowquay_tools.master match examples/master/harbor-ceramics-2026-06.csv --db monday.db

context-check:              ## Chapter 9: the fact catalog agrees with truths, contracts and requirements
	$(PYTHON) -m harrowquay_tools.context check

context: lake               ## Chapter 9: assemble context at 8:25 Monday, revalidate at 9:05 and at 9:45
	$(PYTHON) -m harrowquay_tools.context replay --assemble-at 08:25 --revalidate-at 09:05
	$(PYTHON) -m harrowquay_tools.context replay --assemble-at 08:25 --revalidate-at 09:45

capabilities-check:         ## Chapter 10: capabilities are well designed and contracts use them correctly
	$(PYTHON) -m harrowquay_tools.capabilities check

capabilities:               ## Chapter 10: the capability map for the five decisions
	$(PYTHON) -m harrowquay_tools.capabilities map

gateway-check:              ## Chapter 11: callers, people and contracts agree; generated gateway files are current
	$(PYTHON) -m harrowquay_tools.gateway check
	$(PYTHON) -m harrowquay_tools.gateway render --check

gateway:                    ## Chapter 11: regenerate the Envoy Gateway manifests and the OPA bundle data
	$(PYTHON) -m harrowquay_tools.gateway render

gate:                       ## Chapter 11: run Monday's rebalance and Wednesday's replenishment through the gateway
	$(PYTHON) -m harrowquay_tools.gateway demo --ledger build/ledger.jsonl
	$(PYTHON) -m harrowquay_tools.ledger show build/ledger.jsonl
	$(PYTHON) -m harrowquay_tools.ledger verify build/ledger.jsonl
	cd services/ledger && go run ./cmd/ledger verify ../../build/ledger.jsonl

ledger-test:                ## Chapter 11: the Go ledger service's tests (skipped without Go)
	@if command -v go >/dev/null; then cd services/ledger && go vet ./... && go test ./...; \
	else echo "skip  Go is not installed; the ledger service was not tested"; fi

policy-conformance:         ## Chapter 11: OPA gives the reference evaluator's answer on every conformance case
	$(PYTHON) -m pytest -q tests/test_gateway.py -k "conformance_case or opa_gives" -rs

events-check:               ## Chapter 12: event schemas, topics, released versions and generated files agree
	$(PYTHON) -m harrowquay_tools.events check
	$(PYTHON) -m harrowquay_tools.events render --check
	$(PYTHON) -m harrowquay_tools.agentcards check

events:                     ## Chapter 12: regenerate event schemas, the AsyncAPI description and the agent cards
	$(PYTHON) -m harrowquay_tools.events render
	$(PYTHON) -m harrowquay_tools.agentcards render

events-release:             ## Chapter 12: record the current event schema versions as released
	$(PYTHON) -m harrowquay_tools.events release

cards: events               ## Chapter 12: the A2A agent cards (written by make events)

tools:                      ## Chapter 12: list the tools the replenishment agent sees, and replay Wednesday through them
	$(PYTHON) -m harrowquay_tools.toolserver tools --agent replenishment-agent
	$(PYTHON) -m harrowquay_tools.toolserver demo

tool-server:                ## Chapter 12: serve the lab's tools over MCP (streamable HTTP) on :8080 (needs pip install .[mcp])
	$(PYTHON) -m harrowquay_tools.toolserver_mcp --port 8080 --public-url http://127.0.0.1:8080/mcp

orchestrate:                ## Chapter 13: Monday on the platform: events open a case, the workflow runs it to verified
	rm -rf build/orchestration
	$(PYTHON) -m harrowquay_tools.workflows monday --dir build/orchestration
	$(PYTHON) -m harrowquay_tools.cases clock build/orchestration/cases.jsonl
	cd services/cases && go run ./cmd/cases replay -lifecycle ../../platform/cases/lifecycle.json ../../build/orchestration/cases.jsonl > /dev/null && echo "ok    the Go case service replays the journal"

recover:                    ## Chapter 14: Monday with a later threshold: the PO changes mid-approval, the workflow decides again
	rm -rf build/recovery
	$(PYTHON) -m harrowquay_tools.workflows recovery --dir build/recovery
	$(PYTHON) -m harrowquay_tools.ledger show build/recovery/ledger.jsonl
	$(PYTHON) -m harrowquay_tools.cases clock build/recovery/cases.jsonl

tasks-check:                ## Chapter 15: every contract's escalation queue is staffed; the Go roster is current
	$(PYTHON) -m harrowquay_tools.tasks check

tasks:                      ## Chapter 15: regenerate platform/tasks/roster.json for the Go task service
	$(PYTHON) -m harrowquay_tools.tasks roster

humans:                     ## Chapter 15: the recovery morning through the task service, with a hurried approver
	rm -rf build/humans
	$(PYTHON) -m harrowquay_tools.workflows humans --dir build/humans
	$(PYTHON) -m harrowquay_tools.tasks show build/humans/tasks.jsonl
	$(PYTHON) -m harrowquay_tools.tasks report build/humans/tasks.jsonl

tasks-test:                 ## Chapter 15: the Go task service's tests (skipped without Go)
	@if command -v go >/dev/null; then cd services/tasks && go vet ./... && go test ./...; \
	else echo "skip  Go is not installed; the task service was not tested"; fi

agents-check:               ## Chapter 16: every decision has an agent with instructions, a card and a budget
	$(PYTHON) -m harrowquay_tools.agent_runtime check

agents:                     ## Chapter 16: Monday through the agent graph; the first run's trace and its intent
	rm -rf build/agents
	$(PYTHON) -m harrowquay_tools.workflows monday --dir build/agents > /dev/null
	$(PYTHON) -m harrowquay_tools.agent_runtime graph
	$(PYTHON) -m harrowquay_tools.agent_runtime trace build/agents/agents/checkpoints.jsonl PROMO-20260601-HOME-114/run-1
	$(PYTHON) -m harrowquay_tools.contracts build/agents/agents/intents/PROMO-20260601-HOME-114-run-1.json

models-check:               ## Chapter 17: catalog, agents and evaluations agree; rendered configs are current
	$(PYTHON) -m harrowquay_tools.model_gateway check
	$(PYTHON) -m harrowquay_tools.model_gateway render --check

models:                     ## Chapter 17: render LiteLLM's config and keys, and KServe's manifests, from the catalog
	$(PYTHON) -m harrowquay_tools.model_gateway render

afternoon:                  ## Chapter 17: the busy afternoon on the gateway: a runaway, an outage, a canary
	$(PYTHON) -m harrowquay_tools.model_gateway afternoon build/models

a2a-check:                  ## Chapter 18: delegation limits in bounds; helpers' mesh rules current
	$(PYTHON) -m harrowquay_tools.a2a check

a2a:                        ## Chapter 18: render the mesh rules that let only askers reach each helper
	$(PYTHON) -m harrowquay_tools.a2a render

delegate:                   ## Chapter 18: the recovery morning, with the freight agent asked in each run
	rm -rf build/a2a
	$(PYTHON) -m harrowquay_tools.workflows recovery --dir build/a2a > /dev/null
	$(PYTHON) -m harrowquay_tools.a2a show build/a2a/a2a/delegations.jsonl
	$(PYTHON) -m harrowquay_tools.agent_runtime trace build/a2a/agents/checkpoints.jsonl PROMO-20260601-HOME-114/run-1
	$(PYTHON) -m harrowquay_tools.agent_runtime trace build/a2a/agents/checkpoints.jsonl PROMO-20260601-HOME-114/run-1/ask-1

trust-check:                ## Chapter 19: identities, secrets, duties and rendered trust files agree
	$(PYTHON) -m harrowquay_tools.trust check

trust:                      ## Chapter 19: render SPIRE registrations, OpenBao policies and roles, Keycloak realm, docs/access.md
	$(PYTHON) -m harrowquay_tools.trust render

access:                     ## Chapter 19: who can do what, from the repository
	$(PYTHON) -m harrowquay_tools.trust access

leaver:                     ## Chapter 19: the recovery morning, with Tom leaving between his approval and the commit
	$(PYTHON) -m harrowquay_tools.trust leaver --dir build/trust

record-check:               ## Chapter 20: every journal has a retention rule; personal data only in the PII vault
	$(PYTHON) -m harrowquay_tools.record check

guarded:                    ## Chapter 20: the recovery morning with a carrier remark carrying personal data and an injection
	$(PYTHON) -m harrowquay_tools.guardrails guarded build/guarded

record: guarded             ## Chapter 20: the case's decision record, minute by minute, then its checks
	$(PYTHON) -m harrowquay_tools.record show build/guarded PROMO-20260601-HOME-114
	$(PYTHON) -m harrowquay_tools.record verify build/guarded PROMO-20260601-HOME-114

: the Go case service's tests (skipped without Go)
	@if command -v go >/dev/null; then cd services/cases && go vet ./... && go test ./...; \
	else echo "skip  Go is not installed; the case service was not tested"; fi

generate: docs namespaces network mesh admission catalog truths meaning gateway events   ## regenerate everything derived from the blueprint

manifests:                  ## Chapter 5: check workload manifests against the admission rules
	$(PYTHON) -m harrowquay_tools.admission check estate/deploy/deployment.yaml lab/probes/*.yaml

estate:                     ## Chapter 4: seed a local estate database and serve it on :8080
	rm -f estate.db && $(PYTHON) -m harrowquay_estate seed --db estate.db
	$(PYTHON) -m harrowquay_estate serve --db estate.db

monday:                     ## Chapter 4: replay the Monday promotion into a fresh database
	rm -f monday.db && $(PYTHON) -m harrowquay_estate seed --db monday.db
	$(PYTHON) -m harrowquay_estate scenario --db monday.db monday-promotion --events monday-events.jsonl

lab-up:                     ## Chapter 4: create the kind cluster and deploy namespaces and the estate
	kind create cluster --config lab/kind-config.yaml
	docker build -t harrowquay/retail-estate:0.4.0 estate/
	kind load docker-image harrowquay/retail-estate:0.4.0 --name harrowquay-lab
	kubectl apply -f platform/namespaces.yaml
	kubectl apply -k estate/deploy
	kubectl -n hq-estate rollout status deployment/retail-estate --timeout=120s

bootstrap:                  ## Chapter 5: install Istio and Argo CD, then hand the cluster to GitOps
	istioctl install --set profile=ambient --set meshConfig.trustDomain=harrowquay.platform --skip-confirmation
	kubectl create namespace argocd --dry-run=client -o yaml | kubectl apply -f -
	kubectl apply -n argocd --server-side --force-conflicts \
	  -f https://raw.githubusercontent.com/argoproj/argo-cd/$$(awk '/^argocd:/{print $$2}' platform/versions.yaml)/manifests/install.yaml
	kubectl -n argocd patch configmap argocd-cm --type merge --patch-file platform/gitops/argocd-cm-patch.yaml
	kubectl -n argocd rollout status deployment/argocd-repo-server --timeout=300s
	kubectl apply -f platform/gitops/root.yaml

lab-probes:                 ## Chapter 5: prove on the running cluster that agents cannot reach the estate
	kubectl apply -f lab/probes/
	kubectl -n hq-intelligence wait --for=condition=complete job/probe-agent-to-estate --timeout=120s
	kubectl -n hq-capability wait --for=condition=complete job/probe-gateway-to-estate --timeout=120s

lab-verify:                 ## Chapter 5: compare the running cluster with the repository
	kubectl get namespaces,networkpolicies -A -o json | $(PYTHON) -m harrowquay_tools.verify

lab-down:                   ## Chapter 4: delete the kind cluster
	kind delete cluster --name harrowquay-lab

docs:                       ## regenerate docs/components.md from the blueprint
	$(PYTHON) -m harrowquay_tools.blueprint render > docs/components.md

clock:                      ## Chapter 1: decision clock for the sample cases
	$(PYTHON) -m harrowquay_tools.clock \
	  --requirement decisions/promo-rebalance/requirement.yaml \
	  data/cases/promo-rebalance.jsonl data/cases/promo-rebalance-coordinated.jsonl

test:                       ## run the test suite
	$(PYTHON) -m pytest -q

observe:                    ## Chapter 21: Monday (as Chapter 21 left the platform) and the recovery morning, measured
	@rm -rf build/observe
	@$(PYTHON) -m harrowquay_tools.workflows monday --dir build/observe/monday --decisions DC-PROMO-REBAL,DC-REPLEN-RELEASE > /dev/null
	@$(PYTHON) -m harrowquay_tools.workflows recovery --dir build/observe/recovery > /dev/null
	@for m in monday recovery; do echo "== $$m"; $(PYTHON) -m harrowquay_tools.outcomes build/observe/$$m; \
	  $(PYTHON) -m harrowquay_tools.observe slo build/observe/$$m; done
	@echo "== the recovery morning's trace"
	@$(PYTHON) -m harrowquay_tools.observe trace build/observe/recovery

observability:              ## Chapter 21: render the Collector configuration and the SLO PrometheusRule
	$(PYTHON) -m harrowquay_tools.observe render

observability-check:        ## Chapter 21: SLOs measure recorded intervals; traces carry no content
	$(PYTHON) -m harrowquay_tools.observe check

evals:                      ## Chapters 21 and 23: every decision suite, planner-c against planner-a
	$(PYTHON) -m harrowquay_tools.evaluate gate --candidate planner-c --baseline planner-a --write --suite dc-promise-truth
	$(PYTHON) -m harrowquay_tools.evaluate gate --candidate planner-c --baseline planner-a --write --suite dc-promo-rebal

evals-check:                ## Chapter 21: suites are well formed; the model catalog matches the results
	$(PYTHON) -m harrowquay_tools.evaluate check

journey:                    ## Chapter 22: every decision against the onboarding journey
	$(PYTHON) -m harrowquay_tools.product journey

scorecard: observe          ## Chapter 22: cost, speed, outcomes and readiness per decision, for both mornings
	@for m in monday recovery; do echo "== $$m"; $(PYTHON) -m harrowquay_tools.product scorecard build/observe/$$m; done

product:                    ## Chapter 22: render docs/product.md, the page decision teams read
	$(PYTHON) -m harrowquay_tools.product render

product-check:              ## Chapter 22: journey gaps are waived; deprecations give notice; every deployment is priced
	$(PYTHON) -m harrowquay_tools.product check

monday-replay:              ## Chapter 23: Monday as it was, as Chapter 22 left the platform, and today
	$(PYTHON) -m harrowquay_tools.replay build/replay
