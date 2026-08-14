# Testing approach, risks, trade-offs and limitations

## 1. Testing approach

**202 tests, all passing, ~40 seconds.**

```bash
python -m pytest                        # everything
python -m pytest -m "not slow"          # unit + integration only (~4s)
python -m pytest tests/shortener        # the product
python -m pytest tests/orchestrator     # the orchestration layer
```

### Layers

| Layer | Files | What it covers | Why at this layer |
|---|---|---|---|
| **Unit — product** | `test_validation.py`, `test_storage_and_analytics.py` | URL guardrails, base62 codec, repositories, aggregation, privacy hashing, token bucket | Fast, exhaustive on the parts where correctness is security-relevant |
| **Unit — service** | `test_service.py` | Lifecycle, aliases, idempotency, expiry, code-allocation exhaustion | Business rules without HTTP noise |
| **Integration** | `test_api.py` | Real ASGI app: status codes, headers, error envelopes, rate limiting, route ordering | Middleware and route ordering are only real over HTTP |
| **Unit — orchestrator** | `test_graph_and_policy.py` | Graph structure, cycle rejection, policy matrix, re-planner, state | Pure logic, no I/O |
| **Behavioural — engine** | `test_engine.py` | Retry, fallback, rollback, gating, approvals, parallelism, safe-stop, failure propagation | Uses purpose-built fake agents so each test isolates one engine behaviour |
| **End-to-end** | `test_scenarios.py` | All three scenarios over the real repo | The only layer that proves the whole thing works |

### Testing decisions worth defending

**Fake agents for engine tests.** `test_engine.py` registers `t_flaky`,
`t_fail`, `t_slow` and friends. Testing retry behaviour through the real
`test_runner` agent would couple an engine test to pytest's output format.

**Parallelism is proven, not assumed.** `test_siblings_execute_concurrently`
uses a `threading.Barrier(2)` that only clears if both sibling nodes are in
flight simultaneously. A sequential engine deadlocks the barrier and fails the
test. This found a real bug — see §2.

**The recursion guard.** The `test_runner` agent shells out to pytest, and the
scenario tests run the orchestrator. Without a guard that recurses. Every
subprocess gets `ORCHESTRATOR_CHILD_RUN=1`; `test_scenarios.py` skips when it
sees it. Bounded, explicit, and visible in the skip reason rather than as a
mysterious timeout.

**Behavioural security verification.** The control verifier tries nine hostile
URLs *and* one benign one. Only checking rejections would let a validator that
rejects everything pass.

**Negative tests for the safety machinery.** The rollback agent is tested
against a file *outside* the run directory and must refuse. A compensation with
wider reach than the failure it cleans up after is the worse hazard.

### What is not covered

* No load or soak testing — no throughput or latency claim is made.
* No multi-process / multi-replica testing; the rate limiter and metrics are
  per-process by construction.
* No fuzzing of the URL parser. `urlsplit` edge cases across encodings are a
  plausible source of bypasses and would be the first thing to fuzz.
* No chaos testing of the engine (killing a worker mid-node). Checkpoints exist;
  crash-resume is not exercised.
* No coverage measurement — `pytest-cov` is not installed in the target
  environment, so the test gate keys on pass/fail counts rather than a coverage
  threshold. Adding a coverage gate is a two-line change to `gates.py`.

---

## 2. Bugs this process actually caught

Recorded because "the tests pass" is more credible with evidence that they can
fail.

**Checkpoint write race.** `RunState.checkpoint` used a shared
`state.json.tmp`. Under the parallel scheduler two nodes committing at once
could have one thread `os.replace` the file the other was still writing; the
loser raised `FileNotFoundError`, which the engine reported as a spurious node
failure. Found by the barrier-based parallelism test. Fixed with a per-writer
temp filename and a lock-held write; regression test in
`test_concurrent_checkpoints_do_not_race`.

**Silent zero-test pass.** The test agent invoked `pytest -q`, and the project's
own `addopts` already contained `-q`. The resulting `-qq` suppresses the summary
line, so the regex scraper reported *zero tests* with exit code 0. Fixed by
reading JUnit XML instead of console output and clearing inherited `addopts`
with `-o addopts=`. The `tests_pass` gate already treated zero-executed as a
failure, which is why this surfaced as a red gate rather than a green release.

**Re-plan skipped on resume.** The clarification broker returned early when the
analyst had already filtered out answered questions, so a resumed run never
grafted the discovered nodes. Fixed; asserted by
`test_ambiguous_resumes_and_replans_once_answered`.

---

## 3. Risks and trade-offs

### Orchestration layer

| Decision | Trade-off | Why |
|---|---|---|
| **Deterministic agents, not LLM calls** | No genuine code *generation* | The orchestration layer is what is being evaluated; model variance would make gate behaviour irreproducible. `llm.py` is the seam. Honest framing: this is a governance engine with real tool-using workers, not an autonomous coder. |
| **Threads, not processes or async** | No CPU parallelism; a wedged agent occupies a worker | Agents are I/O-bound (subprocess, file, HTTP). Threads keep state sharing simple and the failure modes obvious. |
| **In-process state, JSON checkpoints** | No distributed execution; no resume-from-checkpoint yet | Correct scope for a prototype. State is *already* fully serialisable, so a durable queue is an additive change. |
| **Failed node blocks dependents, run continues** | A doomed run keeps burning time on independent branches | One pass gives a complete picture instead of the first error. Wrong default for expensive nodes; right for a review pipeline. |
| **Gates are named registry entries** | Indirection; a typo is a runtime `KeyError` | Graphs stay declarative and serialisable. Mitigated: a test asserts every referenced gate and agent exists in every scenario. |
| **Node timeout checked after return** | An agent that ignores its own timeout can overrun | A hard kill needs process isolation. Every subprocess has its own timeout, which is where hangs actually occur. Documented gap. |

### Product

| Decision | Trade-off | Why |
|---|---|---|
| **SQLite, connection per operation** | No pooling; single-writer | Below the volume where pooling matters, and it sidesteps cross-thread connection sharing. `LinkRepository` is a protocol — Postgres is a new class. |
| **302 not 301** | No browser-cache offload; every click hits the service | Complete analytics, and deletion actually takes effect (ADR-002). |
| **Soft delete, no code reuse** | Storage grows monotonically | Reusing a code silently redirects in-the-wild links to a new destination — a hijacking primitive (ADR-003). |
| **No DNS resolution in validation** | DNS-rebinding SSRF unmitigated in-process | Resolving is TOCTOU: the name can re-resolve to loopback after the check. Egress filtering is the correct layer. A check that only *looks* like protection is worse than a documented gap (ADR-005). |
| **In-process rate limiter** | Does not hold across replicas | Correct interface, wrong scope for production; a Redis-backed implementation is a drop-in. |
| **Salted-hash visitor IDs** | Uniques approximate under NAT; not reversible for support | Analytics do not require a personal identifier. Enforced by `compliance.pii_minimisation`, not convention (ADR-004). |
| **`X-Forwarded-For` trusted for identity** | Spoofable if not behind a trusted proxy | Standard deployment assumption, called out because it is a real footgun. |

---

## 4. Known limitations

**Orchestrator**

1. Agents do not generate application source; they generate schemas, docs and
   reports, and verify real behaviour.
2. Checkpoints are written but there is no `--resume <run-id>` yet. Resume today
   means re-running with `--clarifications` / `--approvals-file`.
3. Single-process only.
4. Ambiguity detection is a keyword-marker table — good recall on common vague
   language, no semantic understanding. This is exactly the component an LLM
   should replace, via `llm.py`.
5. The `auto` approval broker exists for demos. It labels every approval
   `AUTO-APPROVED (non-production broker)` in the audit trail, and the CLI never
   selects it implicitly for interactive use.
6. Node timeouts are advisory (see above).

**Product**

7. DNS-rebinding SSRF requires egress filtering.
8. Rate limiting and metrics are per-process.
9. No authentication or authorisation — every link is anonymous and world-
   readable. A production deployment needs an identity model before anything
   else here matters.
10. No pagination on analytics; a link with millions of clicks aggregates the
    full history per request. Needs pre-aggregated rollups.
11. Expired links are never reaped; a background job is missing.
12. `/metrics` is a hand-rolled exposition, not `prometheus_client`.

---

## 5. Assumptions

* Single-node deployment behind a trusted reverse proxy.
* Python 3.10+; the target environment has FastAPI, uvicorn, pydantic v2, httpx
  and pytest available.
* Links are public by nature — unguessable codes are the only confidentiality
  control claimed.
* The `examples/*.json` files stand in for a human operator's answers and
  approvals; in production those come from a review UI or a ticketing system.
