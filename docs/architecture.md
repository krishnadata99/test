# Architecture overview

Two systems live in this repository, and keeping them separate is the central
design decision.

| | Package | Role |
|---|---|---|
| **The product** | `src/shortener` | A URL shortener service. Knows nothing about agents. |
| **The orchestrator** | `src/orchestrator` | An agentic SDLC layer that plans, executes, gates and audits the work of building and changing that product. |

The orchestrator imports the product (to boot it, generate its schema, exercise
it). The product never imports the orchestrator. That direction is enforceable
by inspection and means the service ships without any of this machinery.

---

## 1. The orchestration layer

### 1.1 Execution model — a graph, not a chain

The engine does not walk a list of tasks. Each tick it computes the **live
ready-set** — nodes whose dependencies have all reached a terminal status — and
dispatches every ready node concurrently onto a bounded thread pool. Completing
any node re-derives the ready-set.

Three properties fall out of that single rule:

* **Sequential paths** — a node with one dependency.
* **Parallel paths** — several nodes sharing a dependency fan out and run at once.
* **Synchronisation barriers** — a node with several dependencies is a join; it
  becomes ready only when *all* of them have settled.

Scheduling from the live ready-set rather than from precomputed layers matters:
a node whose own dependencies finished early starts immediately instead of
waiting for an artificial layer boundary to clear.

```mermaid
flowchart TD
  subgraph requirements
    req_analyse["req-analyse"]
    req_decompose["req-decompose"]
  end
  subgraph design
    design_adr["design-adr"]
  end
  subgraph implementation
    impl_schema["impl-schema"]
    impl_smoke["impl-smoke"]
  end
  subgraph testing
    verify_tests["verify-tests"]
    verify_security["verify-security"]
  end
  subgraph documentation
    docs_api["docs-api"]
  end
  subgraph release
    release_readiness["release-readiness"]
  end
  req_analyse --> req_decompose --> design_adr
  design_adr --> impl_schema
  design_adr --> impl_smoke
  impl_schema --> verify_tests
  impl_schema --> verify_security
  impl_schema --> docs_api
  verify_tests --> release_readiness
  verify_security --> release_readiness
  docs_api --> release_readiness
  impl_smoke --> release_readiness
```

`impl-smoke` is a sibling of `impl-schema`, not downstream of it — both depend
only on the design stage. `release-readiness` is a four-way join.

Regenerate any scenario's graph with `python -m orchestrator plan <scenario> --mermaid`.

### 1.2 Per-node lifecycle

```
  entry gates ──► pre-policy ──► approval ──► attempt loop ──► fallback
                       │            │                              │
                     DENY        DEFER                             ▼
                       │            │                        post-policy
                       ▼            ▼                              │
                    blocked    safe stop                           ▼
                                                              exit gates
                                                                   │
                                                                   ▼
                                                     commit ──► re-plan check
```

1. **Entry gates** — pass, block, or declare the node *not applicable*. That
   third outcome (`skip`) is the difference between "this branch doesn't apply
   to a greenfield run" and "this branch is broken".
2. **Pre-execution policy** — `ALLOW` / `REQUIRE_APPROVAL` / `DENY`.
3. **Approval** — if required, ask the broker. A *deferred* answer halts the run
   with a checkpoint rather than guessing. Silence is not consent.
4. **Attempt loop** — bounded retries with exponential backoff. Errors the retry
   policy classifies as non-retryable (validation failures, policy denials) skip
   the loop entirely rather than burning attempts on a deterministic failure.
5. **Fallback** — a declared fallback agent runs once if attempts are exhausted.
6. **Post-execution policy** — can still `DENY` on what was produced, which
   triggers rollback.
7. **Exit gates** — output quality. Failing one fails the node.
8. **Commit** — artifacts, decisions and facts merge into shared state; the
   re-planner then checks whether any downstream result has gone stale.

**Failure propagation.** A failed node blocks its transitive dependents but does
*not* kill the run. Independent branches finish, so one pass yields a complete
picture instead of the first error.

### 1.3 Separation of powers

The design principle behind every component boundary: **an agent cannot mark its
own homework.**

| Concern | Owner | Why not the agent |
|---|---|---|
| May this node run? | Policy engine | An agent that could self-authorise has no autonomy boundary. |
| Is the output acceptable? | Exit gates | A buggy severity calculation inside a reviewer would silently unblock a release. |
| What runs next? | Engine + re-planner | Control flow stays deterministic and reproducible. |
| Who approves? | Approval broker | Approval must be attributable to a person. |
| What actually happened? | Audit log | Derived from recorded events, not from agent self-report. |

Concretely: `security_reviewer` always returns `ok=True` — reporting succeeded.
The `no_critical_findings` gate reads the finding counts *independently* and
decides whether the run may proceed.

### 1.4 Cross-stage context and decision lineage

Context lives on a **blackboard** rather than being threaded through return
values, because the SDLC graph is not a chain: the release node needs facts
written by requirements, testing and security, none of which are its direct
predecessors.

Every write is attributed (`state.provenance()` answers "which node wrote this
fact, and when"). Separately, each agent emits `Decision` records carrying a
rationale, the alternatives rejected, and `derived_from` links to the artifacts
and decisions that justified them — so lineage is a graph you can walk backwards
from an output to the reasoning behind it, not a flat log.

### 1.5 Governance

**Policy engine** (`policy.py`) — data-driven rules across four domains.
A single `DENY` beats any number of `ALLOW`s; every rule that fired is recorded,
not just the winner, because "approved even though rule X also matched" is a
question auditors ask.

| Domain | Rule | Effect |
|---|---|---|
| autonomy | `autonomy.impact_threshold` | Escalates by node impact vs. the run's autonomy ceiling. |
| security | `security.no_secrets_in_artifacts` | DENY — credential-shaped strings in output. |
| compliance | `compliance.pii_minimisation` | DENY — a design that persists raw personal data. |
| compliance | `compliance.release_evidence` | DENY — release without test and security artifacts. |
| change control | `change_control.public_api` | APPROVAL — anything touching the published contract. |
| change control | `change_control.irreversible` | DENY without a compensation path; APPROVAL with one. |

**Autonomy ceiling** — set by a human at launch; the orchestrator can never
widen it.

| Level | Approval required for |
|---|---|
| `manual` | every node |
| `supervised` | HIGH and CRITICAL impact (default) |
| `autonomous` | CRITICAL only |
| `unattended` | nothing — CRITICAL nodes are *denied* rather than run |

**Approval brokers** — `interactive` (stdin), `preseeded` (JSON file, which is
how a human's answers survive a safe-stop and resume), `halt` (defers
everything — the correct unattended default), and `auto` (test/demo only, and
labelled as such in the audit trail).

### 1.6 Reliability, rollback and safe-stop

* **Bounded retries** with exponential backoff and error classification.
* **Fallback agents** — degrade rather than fail, when the graph says so.
* **Rollback** — compensations run in *reverse topological order*, so a
  compensation never runs against state a later node still depends on. The
  built-in `artifact_compensator` refuses any path outside the run's own output
  directory; a rollback with wider reach than the failure would be the worse
  hazard.
* **Safe-stop** — an agent can request a hard stop that no retry policy
  overrides. State is checkpointed atomically and the process exits with code
  `2`, distinct from a failure (`1`).

### 1.7 Dynamic re-planning

Two triggers, neither expressible as a linear chain:

**Upstream drift.** Each node records the fingerprints (content hashes) of the
artifacts it consumed. If an upstream node re-runs and produces different
content, downstream nodes whose recorded inputs no longer match are invalidated
and re-queued. Nodes whose inputs are unchanged keep their results — only what
actually went stale is redone.

**Grafting.** An agent can return `requested_nodes`: work it discovered was
necessary but that nobody could have planned. The planner validates each
addition against the live graph (rejecting anything that would create a cycle)
and **rewires downstream nodes** so the new work is a real dependency rather
than a dangling extra. This is what the ambiguous scenario exercises: nobody
could plan a malicious-URL screening node before a human said that is what
"safer" meant.

### 1.8 Observability

`audit.jsonl` — append-only, one JSON object per line, each with `run_id`, a
monotonic `seq`, and a timestamp. An audit trail you can rewrite is not
evidence.

`ReliabilityMetrics` derives numbers from recorded events rather than
incrementing counters ad hoc, so they cannot drift from what happened: success
rate, retry count and frequency, rollback count and frequency, fallback count,
**MTTR** (time between a node's first failed attempt and its eventual success),
end-to-end latency, approvals requested/granted, policy denials, and re-plans.

### 1.9 The model seam

Agents are **deterministic tool-users**, not model calls. This is deliberate:
the orchestration layer is the thing under evaluation, and model variance would
make gate behaviour irreproducible. `llm.py` defines the seam —
`DeterministicProvider` (default, no credentials) and `AnthropicProvider`
(constructed lazily only when `ANTHROPIC_API_KEY` is set). Swap the provider and
every gate behaves identically, because the engine never depends on model output
for control flow.

What the agents do instead is **real**: boot the FastAPI app and serialise its
live OpenAPI document, run pytest and parse JUnit XML, walk the AST for
dangerous calls, build the import graph, and drive the service end-to-end
through an in-process HTTP client.

---

## 2. The product

Layered so that policy sits in exactly one place per concern:

```
api.py      HTTP translation only — no business rules
   │
service.py  all business rules
   │
   ├── validation.py   the single security choke point for target URLs
   ├── analytics.py    privacy-preserving click capture and aggregation
   ├── codec.py        short-code generation
   └── storage.py      LinkRepository protocol + SQLite / in-memory
```

`app.py` is a factory: everything is constructed there and hung off
`app.state`, so a test builds an app with an in-memory repository and custom
settings without touching the environment.

### Key decisions

The full set with rationale and rejected alternatives is in
[`adr/architecture-decisions.md`](adr/architecture-decisions.md), generated by
the `solution_architect` agent. In brief:

| # | Decision | Cost accepted |
|---|---|---|
| 001 | Random `secrets` codes, not sequential base62 | Collision retry; keyspace density |
| 002 | 302 redirects, never 301 | No browser-cache offload |
| 003 | Soft delete, codes never reused | Monotonic storage growth |
| 004 | Salted visitor hashes, never raw IPs | Approximate uniques under NAT |
| 005 | Validation does not resolve DNS | DNS-rebinding SSRF needs egress filtering |

### Endpoints

| Method | Path | Notes |
|---|---|---|
| `POST` | `/api/v1/links` | Custom alias, TTL, `Idempotency-Key` |
| `GET` | `/api/v1/links/{code}` | Metadata |
| `DELETE` | `/api/v1/links/{code}` | Soft delete → 204 |
| `GET` | `/api/v1/links/{code}/stats` | Clicks, uniques, dense daily series, top referrers/UAs |
| `GET` | `/{code}` | 302 · 404 unknown · 410 expired-or-deleted |
| `GET` | `/healthz` `/readyz` `/metrics` | Ops surface, exempt from rate limiting |

**404 vs 410** is a real distinction: crawlers de-index on 410 but keep
retrying a 404.

### Reliability and security controls

* Bounded code-allocation retry — a saturated keyspace surfaces as `503`, never
  as a hang.
* Idempotent creation, with a `409` when a key is replayed with a *different*
  body rather than silently returning the old link.
* Token-bucket rate limiting with a bounded identity map (an unbounded one is
  itself a memory-exhaustion vector); ops endpoints exempt so throttling never
  blinds monitoring.
* Target-URL guardrails: scheme allowlist, credential rejection, private /
  loopback / link-local / reserved IP blocking, IDNA normalisation, operator
  blocklist.
* Unified error envelope with stable machine-readable codes.

---

## 3. Control flow at a glance

```
operator ──sets autonomy──► Orchestrator
                                │
                  ┌─────────────┴──────────────┐
                  ▼                            ▼
             TaskGraph                    PolicyEngine ──► ApprovalBroker ──► human
                  │                            │
                  ▼                            ▼
             ready-set ──► ThreadPool ──► Agent ──► TaskResult
                  ▲                            │
                  │                            ▼
             Replanner ◄──── RunState (blackboard, artifacts, lineage)
                                               │
                                               ▼
                              AuditLog (JSONL) + ReliabilityMetrics
```
