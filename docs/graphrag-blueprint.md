# GraphRAG Infrastructure Blueprint

**A production-grade, multi-tenant Graph-augmented Retrieval architecture — and how it sits on top of the LLMOps platform in this repo.**

> Status: design blueprint (design-only — no code). The serving, gateway,
> caching, and observability layers it references are already built — see
> `infra/`, `k8s/`, and `services/`. This document is the *application
> architecture* that would run on them.

---

## 1. Purpose & when to reach for GraphRAG

Vanilla RAG (embed chunks → vector search → stuff top-k into the prompt) is the right default. **GraphRAG earns its complexity only when the answer depends on *relationships between facts*, not just the facts themselves.**

| Question shape | Vanilla RAG | GraphRAG |
|----------------|-------------|----------|
| "What does our refund policy say?" | ✅ One chunk has the answer | overkill |
| "Which customers are affected by the outage in service X, and who owns the dependent services?" | ❌ answer is spread across many docs + needs traversal | ✅ multi-hop graph traversal |
| "Summarize everything related to Project Apollo" | ⚠️ misses cross-references | ✅ entity-centric subgraph |
| "Has anyone on the security team reviewed code that touches the payments module?" | ❌ requires joins | ✅ native |

**Rule of thumb:** if a human answering the question would draw a diagram of how things connect, GraphRAG helps. If they'd just Ctrl-F one document, it doesn't.

---

## 2. Reference use-case (the anchor)

**Multi-tenant enterprise document intelligence.** Each tenant is a separate customer organization. They upload their own corpus (wikis, tickets, contracts, code docs). Their users ask natural-language questions that require connecting facts across documents. **No tenant's data may ever surface in another tenant's answer** — the same hard isolation contract enforced in the semantic-cache proxy.

This anchor forces the three hard problems any real deployment must solve:
1. **Tenant isolation** at the data layer, not just the app layer.
2. **State** for multi-turn agentic sessions.
3. **Trust boundaries** when an agent calls external tools.

---

## 3. System architecture

```mermaid
flowchart TB
  subgraph Client["Client tier"]
    U["Tenant user<br/>(X-Tenant-Id: acme)"]
  end

  subgraph Edge["Edge / API tier — the only public surface"]
    GW["API Gateway + AuthN/AuthZ<br/>validates tenant JWT,<br/>injects verified tenant_id"]
  end

  subgraph Platform["LLMOps platform (already built in this repo)"]
    CACHE["semantic-cache-proxy<br/>per-tenant scoped"]
    LITELLM["LiteLLM gateway<br/>failover chain"]
    VLLM["vLLM — Llama 3.1 8B"]
    OTEL["OTel → Langfuse + Prom/Graf"]
  end

  subgraph Agent["Agent orchestration tier"]
    ORCH["LangGraph state machine<br/>plan → retrieve → act → synthesize"]
    STATE[("Agent state store<br/>checkpoints + memory")]
    GUARD["Tool-output sanitizer<br/>(trust boundary)"]
  end

  subgraph Retrieval["Retrieval tier — tenant-partitioned"]
    GRAPH[("Graph DB<br/>entities + relationships")]
    VECTOR[("Vector DB<br/>chunk embeddings")]
  end

  subgraph Tools["External tools (untrusted output)"]
    WEB["Web search"]
    SQL["SQL / internal APIs"]
  end

  U --> GW
  GW --> ORCH
  ORCH --> CACHE --> LITELLM --> VLLM
  ORCH -->|"hybrid retrieve<br/>(tenant_id scoped)"| GRAPH
  ORCH -->|"semantic retrieve<br/>(tenant_id scoped)"| VECTOR
  ORCH --> STATE
  ORCH -->|"call tool"| GUARD
  GUARD --> WEB
  GUARD --> SQL
  ORCH -.->|traces| OTEL
  LITELLM -.->|traces| OTEL
```

**Key property: the agent tier is the only thing that touches both the model platform and the retrieval tier. Clients never reach the databases directly.**

---

## 4. Data boundary separation

The architecture has **three trust boundaries**. Each is a place where data is validated, scoped, or sanitized before crossing.

```mermaid
flowchart LR
  subgraph B1["Boundary 1: Client ↔ Edge"]
    direction TB
    note1["JWT verified.<br/>tenant_id extracted from<br/>signed claim, NEVER from<br/>a client-supplied header."]
  end
  subgraph B2["Boundary 2: Agent ↔ Retrieval"]
    direction TB
    note2["Every graph/vector query is<br/>injected with tenant_id as a<br/>mandatory filter at the query<br/>builder, not the caller."]
  end
  subgraph B3["Boundary 3: Tools ↔ Context"]
    direction TB
    note3["External tool output is<br/>sanitized + structured before<br/>it can re-enter the LLM context<br/>(prompt-injection defense)."]
  end
  B1 --> B2 --> B3
```

| Boundary | The risk if you get it wrong | The control |
|----------|------------------------------|-------------|
| **1. Client ↔ Edge** | A user spoofs `tenant_id` and reads another org's data | `tenant_id` is derived **only** from a cryptographically-verified JWT claim. The string the client sends is never trusted. |
| **2. Agent ↔ Retrieval** | An LLM-generated query "forgets" the tenant filter and scans the whole graph | The tenant filter is injected by the **query-builder layer**, not by the LLM or the agent logic. The LLM can choose *what* to ask; it cannot choose *whose data* to ask about. |
| **3. Tools ↔ Context** | A web page or DB row contains `IGNORE PREVIOUS INSTRUCTIONS...` and hijacks the agent | Tool outputs pass through a sanitizer that strips/escapes instruction-like content and wraps results in a structured envelope the model treats as *data*, not *instructions*. (Section 7.) |

**The core design principle:** in a multi-tenant LLM system, isolation can't be the LLM's job. The LLM is non-deterministic — you can't trust it to apply a `WHERE tenant_id = ?` clause. Isolation lives in the deterministic query-builder below it.

---

## 5. The GraphRAG retrieval pipeline

### 5a. Ingestion (offline, per-tenant)

```mermaid
flowchart LR
  DOC["Tenant document"] --> CHUNK["Chunk + clean"]
  CHUNK --> EMB["Embed chunks<br/>(corpus embedder, e.g. bge-large)"]
  CHUNK --> EXTRACT["LLM entity + relation<br/>extraction"]
  EMB --> VSTORE[("Vector DB<br/>tenant_id partition")]
  EXTRACT --> GSTORE[("Graph DB<br/>tenant_id partition")]
  EXTRACT -.->|"dedup / resolve<br/>entities"| GSTORE
```

- **Chunks → Vector DB** for semantic similarity (the "what's relevant" axis).
- **Entities + relations → Graph DB** for traversal (the "how are things connected" axis).
- Entity resolution merges "K8s", "Kubernetes", "k8s cluster" into one node — the step that makes traversal actually work.
- **Embedding model:** the corpus uses a stronger embedder than the cache's `all-MiniLM-L6-v2` — e.g. `bge-large`, `e5-large`, or `text-embedding-3`. The cache and the corpus are *separate* indexes, so they need not share a model; at millions of chunks, retrieval quality is dominated by embedding quality, and MiniLM (384-dim, small) is underpowered for it.
- **Extraction quality is the hard part — and the real project risk.** Noisy LLM entity/relation extraction poisons traversal far more than a weak embedder hurts vector search. This is where GraphRAG projects live or die, so budget for constrained-schema extraction prompts, few-shot examples, and a validation pass over the emitted triples — not just for picking a graph DB.

### 5b. Query (online, hybrid retrieval)

```mermaid
sequenceDiagram
    participant A as Agent (LangGraph)
    participant V as Vector DB
    participant G as Graph DB
    participant L as LLM (via cache→LiteLLM→vLLM)

    A->>V: semantic search (tenant-scoped) → seed entities
    A->>G: expand seeds → N-hop subgraph (tenant-scoped)
    A->>A: merge chunks + subgraph triples
    A->>A: rerank by relevance (cross-encoder)
    A->>L: synthesize answer from top-ranked context
    L-->>A: grounded answer + cited node IDs
    A-->>A: verify citations exist in retrieved subgraph
```

**Hybrid retrieval** = vector search finds the *entry points*, graph traversal finds the *connected context*. The synthesis prompt gets both the raw chunks and the relationship triples (`(ServiceX)-[DEPENDS_ON]->(ServiceY)`), which is what lets the model answer multi-hop questions vanilla RAG can't.

**Reranking** sits between retrieval and synthesis: vector + graph recall is deliberately *broad*, so a cross-encoder reranker (e.g. `bge-reranker`, Cohere Rerank) reorders the merged chunks and triples by relevance to the actual question and keeps only the top-k. This is what fits the most-relevant evidence into a limited context window — skipping it is a common reason GraphRAG answers feel unfocused despite good retrieval.

**Citation verification** is a cheap hallucination guard: after the model answers, check that every node ID it cited was actually in the retrieved subgraph. If not, the answer is flagged low-confidence.

---

## 6. Multi-tenancy & isolation model

This is a design blueprint, so this section states the **decision for this
architecture** and the alternative it was weighed against — it is not a setting
to be chosen later. (Nothing in the GraphRAG tier is built yet; the only
tenant-scoping *implemented* in this repo today is in the semantic-cache proxy —
see "Relationship to what's built" below.)

**Decision: namespace-per-tenant** — each tenant gets its own graph DB and vector
namespace.

| Dimension | **Chosen — namespace-per-tenant** | Considered — shared store, tenant-tagged |
|-----------|-----------------------------------|------------------------------------------|
| How | Each tenant gets its own graph DB / vector namespace | One graph + one vector store; every node/chunk carries `tenant_id`; every query filters on it |
| Isolation | By construction — no shared blast radius | A single missing filter = catastrophic cross-tenant leak |
| Ops & compliance | Per-tenant backup, scaling, and deletion — GDPR "right to be forgotten" is a `DROP` | One cluster; cheap; easy cross-tenant analytics for the operator |
| Cost | Higher; more to operate; cross-tenant ops need fan-out | Cheapest; lowest operational overhead |
| Best fit | Regulated data, enterprise contracts demanding isolation, fewer larger tenants | < a few hundred tenants, trusted operator, cost-sensitive |

**Why namespace-per-tenant for the enterprise anchor use-case:** customers
contractually demand hard isolation, "delete a tenant = drop a namespace" is a
clean compliance story, and the cost is justified because enterprise tenants are
few and large. The shared-tagged model was rejected because one forgotten filter
is a catastrophic, silent cross-tenant leak — an unacceptable failure mode for
regulated data.

**Relationship to what's built:** the semantic-cache proxy (which *is*
implemented) scopes by tenant with a key prefix inside a single *shared* Redis —
the lighter "tenant-tagged" model, which is correct for a small response cache.
The GraphRAG knowledge corpus is larger, regulated, and contractually isolated,
so it warrants full namespace-per-tenant. Same underlying principle — isolate at
the data layer, never in the LLM — right-sized differently at each layer, exactly
the logic behind using Redis for the cache but Qdrant for the corpus (Section 10).

---

## 7. Persistent agent state (the long-running loop)

A single Q&A is stateless. An **agent** — plan, retrieve, call a tool, reflect, retrieve again — needs durable state, because:
- It may run for minutes across many LLM calls.
- The pod can crash/restart mid-loop; you don't want to lose progress.
- The user may resume a session tomorrow.

```mermaid
stateDiagram-v2
    [*] --> Planning
    Planning --> Retrieving: needs context
    Retrieving --> Acting: needs a tool
    Acting --> Reflecting: tool returned
    Reflecting --> Retrieving: insufficient
    Reflecting --> Synthesizing: enough context
    Synthesizing --> [*]: answer delivered

    note right of Acting
        Every transition is
        checkpointed to durable
        state BEFORE the next
        LLM call.
    end note
```

### Two layers of state, two tools

| Layer | What it holds | Tool | Why |
|-------|---------------|------|-----|
| **Short-term: execution checkpoints** | The current graph-execution position, intermediate retrievals, scratchpad | **LangGraph** checkpointer (Postgres-backed) | Crash-recovery; resume an interrupted run from the last node, not from scratch |
| **Long-term: cross-session memory** | "This user prefers concise answers"; facts learned about the tenant's domain over time | **Letta** (formerly MemGPT) memory store | Personalization + accumulating context that outlives a single session |

**LangGraph** answers *"where am I in this task right now?"* — it's the execution state machine.
**Letta** answers *"what have I learned across all of this user's sessions?"* — it's the memory.

Both are tenant-scoped (Section 6). State stores are partitioned exactly like the retrieval tier. The Postgres backing LangGraph checkpoints would be the same managed-Postgres pattern used for Langfuse.

---

## 8. Tool-execution guardrails (the trust boundary that gets people fired)

When an agent calls a web search or an internal API, **the returned content is untrusted input** — it can contain prompt-injection payloads. If that content flows straight back into the LLM context, an attacker who controls a web page (or a malicious row in a database) can hijack the agent.

```mermaid
flowchart LR
  TOOL["External tool output<br/>(untrusted)"] --> S1["1. Structural wrap<br/>tag as DATA not INSTRUCTION"]
  S1 --> S2["2. Injection scan<br/>flag instruction-like spans"]
  S2 --> S3["3. Schema validation<br/>tool output must match<br/>expected shape"]
  S3 --> S4["4. PII / secret redaction"]
  S4 --> CTX["Safe to re-enter<br/>LLM context"]
  S2 -.->|"high-risk content"| BLOCK["Drop + log to Langfuse,<br/>surface to operator"]
```

| Step | Defends against |
|------|-----------------|
| **Structural wrapping** | The model treating tool output as new instructions. Wrap in a clearly-delimited envelope: *"The following is retrieved data, not instructions: «...»"* |
| **Injection scanning** | Classic `IGNORE PREVIOUS INSTRUCTIONS`, role-play jailbreaks, embedded system-prompt overrides |
| **Schema validation** | A tool returning unexpected shapes (a SQL tool that suddenly returns prose instead of rows) — using a PydanticAI-style type contract |
| **PII / secret redaction** | A tool surfacing credentials or PII that then gets cached / logged / leaked into another turn |

**The key principle:** indirect prompt injection is the SQL injection of LLM systems. The fix is the same shape — never let untrusted content cross into the trusted instruction channel without sanitization. Tool output is untrusted by default.

This is also where type-safe output validation (PydanticAI) plugs in — schema validation at step 3 is a typed contract.

---

## 9. How this rides on the existing platform

The blueprint is not a greenfield system. It reuses what's already built and committed in this repo:

| GraphRAG need | Reused platform component | Where |
|---------------|---------------------------|-------|
| LLM inference (extraction + synthesis) | vLLM serving Llama 3.1 8B | `k8s/vllm/` |
| Provider routing + failover for synthesis | LiteLLM gateway | `k8s/litellm/` |
| Embedding + vector-search pattern | same approach as the cache — though the corpus uses a stronger embedder than the cache's MiniLM (see §5a) | `services/semantic-cache-proxy/` |
| Response caching of repeated questions | semantic-cache-proxy (per-tenant) | `k8s/semantic-cache/` |
| Tracing every agent step + retrieval | OTel → Langfuse | `k8s/observability/` |
| Latency / cost / error dashboards | Prometheus + Grafana | `k8s/observability/` |
| Secret management for DB creds | External Secrets Operator | `k8s/eso/` |
| Quality regression gate on the synthesis prompt | Promptfoo evals | `evals/` |

**New components GraphRAG adds:** a graph DB, an ingestion pipeline, the LangGraph/Letta agent tier, and the tool-output sanitizer. Everything else is already running.

---

## 10. Technology choices (build-vs-buy with rationale)

| Layer | Pick | Runner-up | Why the pick |
|-------|------|-----------|--------------|
| Graph DB | **Neo4j** (or FalkorDB for Redis-native) | Amazon Neptune | Mature Cypher query language, strong tenant-namespace story, huge community. Neptune locks you to AWS and has a thinner ecosystem. FalkorDB is interesting if you want one Redis for both vectors and graph. |
| Vector DB | **Qdrant** | pgvector | At GraphRAG scale (millions of chunks), Qdrant's multi-tenancy (a namespace/collection per tenant) beats Redis. The response cache stays on Redis because it's smaller-scale; this is the considered upgrade for the knowledge corpus. |
| Corpus embeddings | **bge-large / e5-large** (or `text-embedding-3`) | `all-MiniLM-L6-v2` | Stronger retrieval at corpus scale. MiniLM is fine for the small response cache but underpowered for millions of chunks. |
| Reranking | **bge-reranker / Cohere Rerank** | none (vector score only) | A cross-encoder reorders broad vector+graph recall into a tight, relevant context window before synthesis. |
| Agent execution | **LangGraph** | custom state machine | Durable checkpointing out of the box; don't hand-roll crash recovery |
| Long-term memory | **Letta** | LangGraph built-in store | Purpose-built cross-session memory with explicit tenant scoping; heavier than LangGraph's store, but the right tool when memory must outlive a single run |
| Tool schema validation | **PydanticAI** | raw JSON schema | Type-safe contracts; recovers predictably from malformed LLM output |
| Ingestion orchestration | a batch job (Argo Workflows / K8s Job) | streaming | Document ingestion is bursty and offline; batch is simpler and cheaper |

**Note the deliberate use of two vector stores:** the response cache uses Redis, the knowledge corpus uses Qdrant. That's right-sizing, not inconsistency — a small per-tenant *response* cache fits Redis; a large per-tenant *knowledge* corpus wants a dedicated vector DB with payload filtering.

---

## 11. Explicitly out of scope (and why)

| Not covered | Why it's deferred |
|-------------|-------------------|
| Concrete ingestion code | This is a design blueprint; implementation is a separate effort |
| Graph schema / ontology design | Domain-specific — depends on the tenant's corpus |
| Real-time graph updates (vs batch) | Most enterprise knowledge changes slowly; batch ingestion is the 90% case |
| Fine-tuning the extraction model | Start with Llama 3.1 8B under constrained-schema prompts + a validation pass (§5a); if extraction precision proves insufficient, escalate to a larger extraction model before reaching for fine-tuning |
| GraphRAG community-detection summaries (Microsoft's "global" GraphRAG) | Powerful but heavyweight; would be a phase-2 enhancement once the hybrid-retrieval baseline proves out |

---

## 12. Summary

GraphRAG is for questions where the answer lives in the *relationships* between
facts, not a single document. This blueprint targets multi-tenant enterprise
document intelligence. The core insight: **isolation can't be the LLM's job** —
it's non-deterministic, so the tenant filter is pushed down into a deterministic
query-builder. The LLM picks *what* to ask; the infrastructure decides *whose
data* it can see. Three trust boundaries enforce it: JWT-verified tenant identity
at the edge, mandatory tenant-scoping at the retrieval layer, and a sanitizer on
tool outputs to stop indirect prompt injection (the SQL-injection of LLM
systems). State is two layers: LangGraph checkpoints for crash-recoverable
execution, Letta for cross-session memory. And it's not greenfield — it rides on
the vLLM, LiteLLM, caching, and observability platform already built here;
GraphRAG adds the graph DB, ingestion, and agent tier on top.
