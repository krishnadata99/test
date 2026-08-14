# The three scenarios

Each scenario is a graph definition in `src/orchestrator/scenarios/`. They are
not three copies of one pipeline: each exercises a different part of the
orchestrator, and each is asserted end-to-end in
`tests/orchestrator/test_scenarios.py`.

| | Greenfield | Brownfield | Ambiguous |
|---|---|---|---|
| Requirement | Well-specified | Enhancement to existing code | Under-specified |
| Nodes | 9 | 12 | 10 → 12 after re-planning |
| Distinctive mechanism | Parallel fan-out and a 4-way join | Impact analysis gating, regression baseline | Safe-stop, resume, dynamic graft |
| Outcome | `succeeded` | `succeeded` | `safe_stopped` → `succeeded` on resume |

---

## 1. Greenfield — build the service

```bash
python -m orchestrator run greenfield \
  --autonomy supervised --approvals preseeded --approvals-file examples/approvals.json
```

**Requirement.** A complete brief with seven acceptance criteria.

### Decomposition

`req-analyse` normalises the brief into a problem statement, finds **zero**
ambiguities (the criteria are measurable), and writes `requirements.md`.
`req-decompose` produces a work breakdown ordered by *dependency*, not by stage —
which is why testing, security and documentation end up as siblings rather than
a queue.

### Orchestration

```
req-analyse → req-decompose → design-adr ─┬─► impl-schema ─┬─► verify-tests ────┐
                                          │                ├─► verify-security ─┼─► release-readiness
                                          │                └─► docs-api ────────┤
                                          └─► impl-smoke ───────────────────────┘
```

* `impl-schema` and `impl-smoke` are **siblings** — both depend only on design.
* Three nodes **fan out** from `impl-schema` and run concurrently.
* `release-readiness` is a **four-way join**.
* `impl-schema` carries the `public_api` tag → `change_control.public_api`
  forces a human approval even at `autonomous`.
* `release-readiness` is `CRITICAL` impact → a second approval; at `unattended`
  it is denied outright rather than run.

### Validation

Every node is gated on evidence, never on assertion:

| Node | Exit gate | Reads |
|---|---|---|
| `impl-schema` | `schema_is_valid` | Paths in the OpenAPI document generated from the booted app |
| `verify-tests` | `tests_pass` | JUnit XML from a real pytest run — **zero tests executed is a failure, not a pass** |
| `verify-security` | `no_critical_findings` | AST scan finding counts |
| `docs-api` | `docs_cover_public_api` | Documented operations vs. schema operations |
| `release-readiness` | `release_readiness_met` | Seven criteria evaluated against blackboard facts |

Plus `compliance.release_evidence`, which **denies** the release node outright
if the `test_report` and `security_review` artifacts are not present.

**Observed result:** 9/9 nodes succeeded, 9 artifacts, 12 decisions recorded,
2 approvals, ~4s end to end.

---

## 2. Brownfield — change existing code safely

```bash
python -m orchestrator run brownfield \
  --approvals preseeded --approvals-file examples/approvals.json
```

**Requirement.** Add unique-visitor analytics and per-client rate limiting to a
service that already exists, without breaking the published contract.

### Decomposition

Two nodes appear ahead of any implementation work, and the gate structure makes
them unavoidable:

**`bf-impact` — codebase reasoning.** Parses every module in `src/shortener`
with `ast`, builds the real import graph, and computes the blast radius as the
**reverse-reachable set** from the change targets (`analytics`, `ratelimit`,
`storage`).

That produces a genuine finding: changing `storage` reaches `service`, which
reaches `app` and `api` — the public HTTP surface. Judging impact by filename
similarity would have missed it. Because the public surface is touched,
`change_control.public_api` fires and the contract regeneration requires human
approval.

**`bf-baseline` — regression baseline.** Records the green test state *before*
any change. Changing code on top of failing tests destroys attribution: you can
no longer tell which failures you caused. The agent fails the node if the
baseline is already red.

The `has_impact_analysis` entry gate is attached to every implementation node,
so no work can start before the map exists. `is_brownfield` on `bf-impact`
returns *not applicable* rather than *failed* when the run is greenfield —
the same node definition is safe to reuse.

### Orchestration

```
req-analyse → bf-impact ─┬─► bf-baseline ──┐
                         └─► req-decompose → design-adr ─┴─► impl-schema ─┬─► verify-tests ─────┐
                                                                          ├─► verify-security ──┤
                                                                          ├─► docs-api ─────────┼─► release-readiness
                                                                          ├─► impl-smoke ───────┤
                                                                          └─► impl-analytics-control ┘
```

`impl-schema` is a **join on two independent branches**: the design must be
recorded *and* the baseline must be green. Layer 3 runs `bf-baseline` and
`req-decompose` in parallel.

### Validation

`impl-analytics-control` verifies rate limiting **behaviourally** — it stands up
the service with a 3-token bucket, fires six requests, and asserts that excess
requests are throttled, that `Retry-After` is present, and that `/healthz`
stays reachable while a client is throttled. A grep for "rate limit" in the
source would pass even if the limiter were never wired into the request path.

**Observed result:** 12/12 nodes succeeded, impact map covering
`{storage, service, app, api, ...}`, baseline captured before implementation
(asserted by timestamp ordering in the tests), ~6s end to end.

---

## 3. Ambiguous — refuse to guess

```bash
# First pass: halts
python -m orchestrator run ambiguous
echo $?     # 2 — halted, distinct from 1 (failed)

# Second pass: resumes with answers, and re-plans
python -m orchestrator run ambiguous --clarifications examples/clarifications.json \
  --approvals preseeded --approvals-file examples/approvals.json
```

**Requirement.** *"Make our links safer and handle abuse better. It should be
fast and scalable, and we need it soon."* — six undefined terms, no acceptance
criteria.

### Pass 1 — decomposition stops at the ambiguity

`req-analyse` matches each vague term against a marker table and emits the
question a reviewer would actually ask, not a generic "this is vague":

| Term | Question raised |
|---|---|
| safer | What does 'safe' cover — malicious targets, abuse, or content policy? |
| handle abuse | What abuse classes, and what is the enforcement action? |
| fast | What is the latency target (p50/p95) and at what request rate? |
| scalable | What throughput and data volume, over what horizon? |
| better | Better than what baseline, measured how? |
| soon | What is the hard deadline? |
| *(no criteria)* | No measurable acceptance criteria were provided. What defines done? |

Seven questions land on the blackboard. The
`requirements_are_unambiguous` entry gate then **blocks every downstream node**.
`req-clarify` returns a `safe_stop_reason` rather than inventing answers — a
stop no retry policy can override, because re-asking an unanswered question
cannot change the answer.

State is checkpointed atomically to `state.json`; the process exits `2`.

**Observed result:** `safe_stopped`, 1 node succeeded, everything downstream
untouched — the test asserts `design-adr` did *not* succeed, so no work was
built on a guess.

### Pass 2 — resume and re-plan

With `--clarifications`, the broker resolves the questions, records them as a
dated artifact, and then does the interesting part: it reads the *content* of
the answers and **grafts new nodes into the live graph**.

The answer to "what does safe cover" mentions blocklists and malicious targets →
`impl-url-screening`. The answer to "what abuse classes" mentions rate limiting →
`impl-abuse-controls`. Neither could have been in the original plan.

The re-planner:

1. adds the requesting node as an implicit dependency (discovered work cannot
   precede its discoverer);
2. validates against the live graph, rejecting anything cyclic;
3. **rewires** `req-decompose` — which previously depended only on
   `req-clarify` — to also wait for the grafted work, so the new nodes are real
   dependencies rather than dangling extras.

Both grafted nodes are `security_control_verifier` instances that prove their
control by **attempting to violate it**: nine hostile URLs (`javascript:`,
`data:`, `file:`, `127.0.0.1`, `169.254.169.254`, RFC1918, embedded credentials,
operator blocklist) must all be rejected, and one benign HTTPS target must be
accepted — so a validator that simply rejected everything would fail too.

**Observed result:** `succeeded`, 12/12 nodes (up from 10), `replans: 1`, both
grafted nodes green, 3 approvals.

```
Re-planning
  req-clarify requested 2 additional node(s)
    + added   impl-url-screening
    + added   impl-abuse-controls
```

---

## What each scenario proves

| Requirement from the brief | Where to look |
|---|---|
| Non-linear, stateful execution | Greenfield fan-out and 4-way join |
| Sequential + parallel with synchronisation | Brownfield layer 3; `impl-schema` joining two branches |
| Entry/exit gates | `has_impact_analysis`, `tests_pass`, `no_critical_findings` |
| Cross-stage context and decision lineage | 12+ `Decision` records with `derived_from` links |
| Human approval for high-impact actions | `public_api` tag, CRITICAL release node |
| Bounded retries, fallback, rollback, safe-stop | Ambiguous pass 1; `tests/orchestrator/test_engine.py` |
| Policy guardrails | 6 rules across security, compliance, change control |
| Audit-grade observability | `audit.jsonl` per run |
| Reliability metrics | Success rate, retry/rollback frequency, MTTR, E2E latency |
| Dynamic re-planning | Ambiguous pass 2 graft; upstream-drift invalidation |
| Controlled autonomy | Four autonomy levels; `unattended` denies CRITICAL |
