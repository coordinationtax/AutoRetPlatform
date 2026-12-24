# Harrowquay components

Generated from platform/blueprint.yaml. Do not edit by hand.

## Foundation

| Component | Guarantees | Default (license) | Depends on |
| --- | --- | --- | --- |
| container-platform | Declarative, portable runtime for every component | Kubernetes (Apache-2.0) | - |
| infrastructure-as-code | Clusters and networks reproducible from code | OpenTofu (MPL-2.0) | - |
| gitops | Cluster state equals the repository; Drift is detected and corrected | Argo CD (Apache-2.0) | container-platform |
| service-mesh | Mutual TLS between all workloads; Traffic policy by workload identity | Istio (Apache-2.0) | container-platform, workload-identity |
| cluster-policy | No workload deploys outside platform rules; Admission rules generated from the blueprint | Kubernetes ValidatingAdmissionPolicy (Apache-2.0) | container-platform |
| developer-portal | Golden paths for new agents and capabilities; An ownership catalog for every component; A journey every decision team can check its place on; A scorecard for every decision; Ninety days' notice before anything a decision uses is removed | Backstage (Apache-2.0) | human-identity |

## Enterprise (Enterprise)

| Component | Guarantees | Default (license) | Depends on |
| --- | --- | --- | --- |
| systems-of-record | Authoritative business state; Domain rules on every transaction | Harrowquay simulated retail estate (Apache-2.0) | - |
| change-capture | Every committed change in a system of record becomes an event; Read-only access to change logs | Debezium (Apache-2.0) | systems-of-record, event-backbone |
| streaming | Live aggregates and joins over events | Apache Flink (Apache-2.0) | event-backbone, lakehouse |
| lakehouse | History and features in an open table format; SQL over all history | Apache Iceberg (Apache-2.0), Trino (Apache-2.0) | event-backbone |
| semantic-layer | One definition per business measure; The same answer for every consumer | Cube Core (Apache-2.0), dbt Core (Apache-2.0) | lakehouse |
| metadata | Every dataset has an owner; Every fact traceable to its source | OpenMetadata (Apache-2.0) | lakehouse |
| data-quality | Data contracts tested on every load | Great Expectations (Apache-2.0) | lakehouse |

## Capability (Deliver)

| Component | Guarantees | Default (license) | Depends on |
| --- | --- | --- | --- |
| capability-gateway | The only path to systems of record; Policy decision on every prepare and commit call; A ledger entry for every commit | Envoy Gateway (Apache-2.0), Harrowquay capability gate (Python) (Apache-2.0) | systems-of-record, policy-engine, decision-ledger, workload-identity |
| tool-server | Agents discover capabilities as tools; Every tool call goes through the gateway | MCP Python SDK (MIT), Harrowquay tool server (Python) (Apache-2.0) | capability-gateway |
| event-backbone | Durable, ordered, replayable events | Apache Kafka (Apache-2.0) | schema-registry |
| schema-registry | Every schema versioned; Compatibility checked before publish | Apicurio Registry (Apache-2.0) | - |
| agent-protocol | Agents delegate to agents through a standard, inspectable protocol; A delegation carries a question, never a permission; Every question is journaled with its case | Agent2Agent (A2A) protocol (Apache-2.0) | workload-identity |

## Execution (Initiate)

| Component | Guarantees | Default (license) | Depends on |
| --- | --- | --- | --- |
| durable-workflows | Workflow state survives process and network failure; Timers, retries and compensation | Temporal (MIT) | case-service, human-tasks, agent-runtime, capability-gateway, workload-identity |
| case-service | One case per business event; The six decision-clock timestamps on every case | Harrowquay case service (Go) (Apache-2.0), PostgreSQL (PostgreSQL) | decision-ledger, event-backbone |
| human-tasks | Approvals with evidence attached; A named fallback queue for every decision; An approval given faster than its evidence can be read is refused | Harrowquay task service (Go) (Apache-2.0) | case-service, human-identity |

## Intelligence (Think)

| Component | Guarantees | Default (license) | Depends on |
| --- | --- | --- | --- |
| agent-runtime | Agents emit structured intent and never write business state; The platform quotes the evidence an intent cites; An agent run resumes from its last checkpoint | LangGraph (MIT) | model-gateway, context-service, tool-server, agent-memory, guardrails, agent-protocol |
| model-gateway | One interface to every model; Routing, quotas and metering per decision; Each agent held to its own budget; A case keeps its model across runs | LiteLLM (MIT) | model-serving |
| model-serving | Self-hosted open-weight models at production throughput | vLLM (Apache-2.0), KServe (Apache-2.0) | - |
| context-service | Every fact carries source, as-of time and confidence; Stale facts revalidated before use | Harrowquay context service (Python) (Apache-2.0), pgvector (PostgreSQL), OpenSearch (Apache-2.0) | semantic-layer, lakehouse, metadata, capability-gateway |
| agent-memory | Memory scoped to a case or decision; Expiry on every entry | PostgreSQL (PostgreSQL), Valkey (BSD-3-Clause) | - |
| registry | Every agent and capability has an owner and a version | Backstage software catalog (Apache-2.0) | developer-portal |

## Trust (Governance)

| Component | Guarantees | Default (license) | Depends on |
| --- | --- | --- | --- |
| workload-identity | Short-lived, verifiable identity for every workload; A pod not registered gets no identity | SPIRE (Apache-2.0) | - |
| human-identity | Every person signs in with their own identity and roles; Roles are checked when an action happens; not when it was approved | Keycloak (Apache-2.0) | - |
| policy-engine | Authorization decided outside the model; Autonomy levels enforced as policy | Open Policy Agent (Apache-2.0), OpenFGA (Apache-2.0) | - |
| secrets | No long-lived credentials in any workload; Every secret has an owner; its readers and a lifetime | OpenBao (MPL-2.0) | workload-identity |
| guardrails | Input and output checks on every model call; Personal data detected and masked; Instructions from outside withheld before a model sees them | NeMo Guardrails (Apache-2.0), Presidio (MIT) | - |
| decision-ledger | An append-only record of every decision and its evidence; One verifiable record per case; assembled from every journal; The ledger head anchored where the platform cannot rewrite it | Harrowquay decision ledger (Go) (Apache-2.0), PostgreSQL (PostgreSQL) | - |
| evaluation | Evaluation gates before any promotion of autonomy; No model deployment takes decision traffic without passing the decision's suite; Golden cases come only from decisions whose outcome held | promptfoo (MIT), Ragas (Apache-2.0) | decision-ledger |
| observability | One trace from signal to outcome; Metrics and logs for every component; Service levels measured on the decision clock; Outcomes measured after every closed case; No prompt or completion in any trace | OpenTelemetry (Apache-2.0), Prometheus (Apache-2.0), Grafana (AGPL-3.0-only), Grafana Tempo (AGPL-3.0-only), Langfuse (MIT) | - |

