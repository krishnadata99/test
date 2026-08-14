# Agentic SDLC Orchestrator — URL Shortener

Interview assignment: *Build an Agentic Software Engineering System — URL Shortener.*

Two systems, deliberately separated:

* **`src/shortener`** — a production-shaped URL shortener: custom aliases, TTLs,
  idempotent creation, privacy-preserving click analytics, rate limiting,
  SSRF/open-redirect guardrails, and an ops surface.
* **`src/orchestrator`** — an **agentic SDLC orchestration layer** that plans,
  executes, gates, governs and audits the work of building and changing that
  service. Non-linear graph execution, entry/exit gates, policy guardrails,
  human approval checkpoints, bounded retries with rollback, safe-stop,
  audit-grade observability, reliability metrics, and dynamic re-planning.

The orchestrator imports the product. The product never imports the
orchestrator.

**202 tests, all passing.**

---

## Quick start

```bash
cd agentic-url-shortener
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt          # fastapi, uvicorn, pydantic, httpx, pytest

python -m pytest                         # 202 tests, ~40s
```

No API key, network access, or external service is required.

### Run the orchestrator

```bash
export PYTHONPATH=src

# 1. Greenfield — build the service from a clear requirement
python -m orchestrator run greenfield \
  --autonomy supervised --approvals preseeded --approvals-file examples/approvals.json

# 2. Brownfield — change existing code, gated on real impact analysis
python -m orchestrator run brownfield \
  --approvals preseeded --approvals-file examples/approvals.json

# 3. Ambiguous — halts rather than guessing (exit code 2)
python -m orchestrator run ambiguous
echo $?          # 2 = halted for a human, distinct from 1 = failed

#    ...then resume with answers; the run re-plans and grafts new nodes
python -m orchestrator run ambiguous \
  --clarifications examples/clarifications.json \
  --approvals preseeded --approvals-file examples/approvals.json
```

Other commands:

```bash
python -m orchestrator plan greenfield             # graph, layers, gates, retry policy
python -m orchestrator plan greenfield --mermaid   # Mermaid diagram
python -m orchestrator inspect                     # agents, gates, policy rules, autonomy levels
python -m orchestrator run greenfield --approvals interactive   # approve at the console
```

Every run writes to `runs/<scenario>-<timestamp>/`:

| File | Contents |
|---|---|
| `audit.jsonl` | Append-only event stream — every gate, policy decision, approval, retry, rollback |
| `state.json` | Atomic checkpoint: blackboard with provenance, node records, artifacts, lineage |
| `report.json` | Full report including reliability metrics |
| `artifacts/` | Generated documents, OpenAPI schema, test/security/release reports |

### Run the service

```bash
export PYTHONPATH=src
python -m shortener                      # http://127.0.0.1:8000  (docs at /docs)
```

```bash
# Create
curl -sS -X POST http://localhost:8000/api/v1/links \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: demo-1' \
  -d '{"target_url": "https://example.com/a/very/long/path", "ttl_seconds": 3600}'

# Follow (302), inspect, delete (subsequent follows return 410)
curl -sS -i http://localhost:8000/<code>
curl -sS http://localhost:8000/api/v1/links/<code>/stats
curl -sS -X DELETE -i http://localhost:8000/api/v1/links/<code>
```

Configuration is environment-driven — see `src/shortener/config.py`
(`SHORTENER_BASE_URL`, `SHORTENER_DATABASE_URL`, `SHORTENER_RATE_LIMIT_*`,
`SHORTENER_IP_HASH_SALT`, …). Defaults work with no setup; SQLite is created on
first use.

---

## What makes the orchestration non-trivial

| Capability | Implementation |
|---|---|
| **Explicit dependency graph** | `graph.py` — cycle detection, runtime mutation, topological layers |
| **Non-linear scheduling** | Live ready-set recomputed each tick; sequential, parallel and join paths fall out of one rule |
| **Entry / exit gates** | `gates.py` — named registry; entry gates can *skip* (not applicable) or *block* (broken) |
| **Cross-stage context** | Attributed blackboard — `provenance()` answers "which node wrote this fact" |
| **Decision lineage** | `Decision` records with rationale, rejected alternatives, and `derived_from` links |
| **Human approval checkpoints** | Four brokers; deferral halts the run rather than guessing |
| **Policy guardrails** | 6 rules across security, compliance and change control; DENY beats APPROVAL; every rule that fired is logged |
| **Controlled autonomy** | 4 levels; `unattended` *denies* CRITICAL nodes rather than running them |
| **Bounded retries + backoff** | Per-node policy with non-retryable error classification |
| **Fallback + rollback** | Declared fallback agents; compensations in reverse topological order, sandboxed to the run directory |
| **Safe-stop** | Agent-requested hard stop, atomic checkpoint, exit code 2 |
| **Dynamic re-planning** | Fingerprint-based upstream-drift invalidation, plus runtime node grafting with rewiring |
| **Audit-grade observability** | Append-only JSONL with `run_id` and monotonic sequence |
| **Reliability metrics** | Success rate, retry/rollback frequency, fallback count, **MTTR**, end-to-end latency |

### The agents do real work

| Agent | What it actually does |
|---|---|
| `requirements_analyst` | Normalises the brief; detects ambiguity and raises the question a reviewer would ask |
| `clarification_broker` | Safe-stops for a human; on resume, grafts new nodes derived from the answers |
| `task_decomposer` | Dependency-ordered work breakdown |
| `solution_architect` | 5 ADRs with rationale and rejected alternatives |
| `codebase_analyst` | Parses every module with `ast`, builds the import graph, computes the reverse-reachable blast radius |
| `api_schema_generator` | Boots the FastAPI app and serialises its **live** OpenAPI document |
| `integration_smoke_agent` | Drives the real service through 14 end-to-end lifecycle checks |
| `security_control_verifier` | Proves a control by **attempting to violate it** — 9 hostile URLs, 1 benign |
| `test_runner` | Runs pytest, parses JUnit XML |
| `regression_baseline` | Captures the green baseline before any brownfield change |
| `security_reviewer` | AST scan: dangerous calls, `shell=True`, secrets, missing controls |
| `documentation_writer` | Generates the API reference from the schema; coverage is measured, not asserted |
| `release_manager` | Assembles the evidence package — and has no authority to release |

Agents are deterministic tool-users so that gate behaviour is reproducible;
`llm.py` is the seam where a model plugs in without touching the engine.

---

## Documentation

| Document | Contents |
|---|---|
| [`docs/architecture.md`](docs/architecture.md) | Components, execution model, control flow, separation of powers, key decisions |
| [`docs/scenarios.md`](docs/scenarios.md) | The three scenarios — decomposition, orchestration, validation, observed results |
| [`docs/testing-and-tradeoffs.md`](docs/testing-and-tradeoffs.md) | Testing approach, **bugs this process caught**, risks, trade-offs, 12 limitations |
| [`docs/engineering-summary.md`](docs/engineering-summary.md) | Plan, rationale, artifacts, validation, assumptions, what I would do next |
| [`docs/adr/`](docs/adr/) | Agent-generated ADRs, API reference and security review |

---

## Layout

```
src/shortener/          config errors codec validation models storage
                        ratelimit analytics service metrics api app
src/orchestrator/       types graph state gates policy approvals
                        observability replan engine llm cli
  agents/               base requirements design implementation
                        verification codebase delivery
  scenarios/            greenfield brownfield ambiguous
tests/shortener/        121 tests
tests/orchestrator/     81 tests
docs/                   architecture, scenarios, testing/trade-offs, summary, adr/
examples/               clarifications.json, approvals.json
```

## Known limitations at a glance

Full list in [`docs/testing-and-tradeoffs.md §4`](docs/testing-and-tradeoffs.md).

* Agents generate schemas, docs and reports and verify behaviour — they do not
  write application source.
* Checkpoints are written; `--resume <run-id>` is not implemented yet.
* Single-process: the rate limiter, metrics and orchestrator state do not span
  replicas.
* No authentication on the product.
* DNS-rebinding SSRF requires egress filtering (ADR-005, an accepted and
  documented gap rather than a check that only looks like protection).
