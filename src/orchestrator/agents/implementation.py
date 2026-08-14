"""Implementation-stage agents.

These agents generate real files and verify real behaviour. Nothing here
returns a canned success:

* the schema agent boots the FastAPI app and serialises its live OpenAPI
  document, so a broken route surfaces as a failed node;
* the smoke agent drives the actual service through an in-process HTTP client
  and asserts end-to-end behaviour;
* the control verifier proves a named security control is *enforced* by
  exercising it, not by grepping for its presence.
"""

from __future__ import annotations

import json
import os
import sys

from ..types import Artifact, TaskResult
from .base import AgentContext, BaseAgent, register


def _ensure_src_on_path(context: AgentContext) -> None:
    src = os.path.join(context.workspace, "src")
    if src not in sys.path:
        sys.path.insert(0, src)


def _write(context: AgentContext, filename: str, body: str) -> str:
    directory = os.path.join(context.output_dir, "artifacts")
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, filename)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(body)
    return path


@register("api_schema_generator")
class ApiSchemaGenerator(BaseAgent):
    """Derive the OpenAPI contract from the running application.

    Generated from the app rather than hand-written, because a hand-written
    contract drifts the moment someone edits a route. If the app cannot boot,
    this node fails -- which is the correct signal.
    """

    def execute(self, context: AgentContext) -> TaskResult:
        _ensure_src_on_path(context)
        from shortener.app import create_app
        from shortener.config import Settings

        settings = Settings(database_url="memory://", rate_limit_enabled=False)
        app = create_app(settings)
        schema = app.openapi()

        paths = sorted(schema.get("paths", {}))
        operations = sum(
            1
            for path in schema.get("paths", {}).values()
            for method in path
            if method in {"get", "post", "put", "patch", "delete"}
        )
        body = json.dumps(schema, indent=2, sort_keys=True)
        path = _write(context, "openapi.json", body)

        return TaskResult(
            ok=True,
            summary=f"generated OpenAPI 3.1 schema: {len(paths)} paths, {operations} operations",
            artifacts=[
                Artifact(
                    name="openapi_schema",
                    kind="schema",
                    path=path,
                    content=body,
                    metadata={"paths": paths, "operations": operations},
                )
            ],
            decisions=[
                context.decision(
                    summary="Generate the API contract from code, not by hand",
                    rationale=(
                        "A generated contract cannot drift from the implementation. The "
                        "trade-off is that the code is now the source of truth, so a "
                        "breaking change is only caught by the schema-diff check in the "
                        "release stage rather than at design review."
                    ),
                    derived_from=["architecture_decision_records"],
                    alternatives=[
                        "Hand-written OpenAPI reviewed at design time "
                        "(rejected: drifts silently)"
                    ],
                )
            ],
            facts={"openapi_paths": paths, "openapi_operations": operations},
            metrics={"openapi_paths": float(len(paths)), "operations": float(operations)},
        )


@register("integration_smoke_agent")
class IntegrationSmokeAgent(BaseAgent):
    """Drive the real service end-to-end in-process.

    This is the node that proves the prototype is genuinely runnable: create a
    link, follow it, read its stats, delete it, and confirm the lifecycle
    status codes.
    """

    def execute(self, context: AgentContext) -> TaskResult:
        _ensure_src_on_path(context)
        from fastapi.testclient import TestClient

        from shortener.app import create_app
        from shortener.config import Settings

        settings = Settings(
            database_url="memory://",
            rate_limit_enabled=False,
            base_url="http://smoke.local",
        )
        client = TestClient(create_app(settings), follow_redirects=False)

        checks: list[dict] = []

        def check(name: str, condition: bool, detail: str = "") -> None:
            checks.append({"check": name, "passed": bool(condition), "detail": detail})

        created = client.post("/api/v1/links", json={"target_url": "https://example.com/docs"})
        check("create_returns_201", created.status_code == 201, created.text[:200])
        if created.status_code != 201:
            return _smoke_failure(context, checks)

        code = created.json()["code"]
        check("short_url_uses_base_url",
              created.json()["short_url"].startswith("http://smoke.local/"))

        followed = client.get(f"/{code}")
        check("redirect_is_302", followed.status_code == 302, str(followed.status_code))
        check("redirect_target_normalised",
              followed.headers.get("location") == "https://example.com/docs")

        unknown = client.get("/definitelyNotARealCode")
        check("unknown_code_is_404", unknown.status_code == 404, str(unknown.status_code))

        stats = client.get(f"/api/v1/links/{code}/stats")
        check("stats_available", stats.status_code == 200)
        check("click_recorded", stats.json().get("total_clicks") == 1,
              json.dumps(stats.json())[:200] if stats.status_code == 200 else "")

        alias = client.post(
            "/api/v1/links", json={"target_url": "https://example.org", "alias": "my-alias"}
        )
        check("custom_alias_accepted", alias.status_code == 201, alias.text[:200])
        duplicate = client.post(
            "/api/v1/links", json={"target_url": "https://example.net", "alias": "my-alias"}
        )
        check("duplicate_alias_conflicts", duplicate.status_code == 409,
              str(duplicate.status_code))

        idem_headers = {"Idempotency-Key": "smoke-key-1"}
        first = client.post("/api/v1/links", json={"target_url": "https://idem.example"},
                            headers=idem_headers)
        second = client.post("/api/v1/links", json={"target_url": "https://idem.example"},
                             headers=idem_headers)
        check("idempotent_replay_returns_same_code",
              first.status_code == 201 and first.json()["code"] == second.json()["code"])

        deleted = client.delete(f"/api/v1/links/{code}")
        check("delete_returns_204", deleted.status_code == 204, str(deleted.status_code))
        gone = client.get(f"/{code}")
        check("deleted_link_is_410", gone.status_code == 410, str(gone.status_code))

        health = client.get("/healthz")
        check("healthz_ok", health.status_code == 200)
        ready = client.get("/readyz")
        check("readyz_ok", ready.status_code == 200)

        passed = sum(1 for item in checks if item["passed"])
        failed = len(checks) - passed
        body = _render_checks(checks)
        path = _write(context, "smoke-report.md", body)

        return TaskResult(
            ok=failed == 0,
            summary=f"end-to-end smoke: {passed}/{len(checks)} checks passed",
            error=None if failed == 0 else f"{failed} smoke check(s) failed",
            artifacts=[
                Artifact(name="smoke_report", kind="report", path=path, content=body,
                         metadata={"passed": passed, "failed": failed})
            ],
            facts={"smoke_checks": checks, "service_runnable": failed == 0},
            metrics={"smoke_passed": float(passed), "smoke_failed": float(failed)},
        )


def _smoke_failure(context: AgentContext, checks: list[dict]) -> TaskResult:
    body = _render_checks(checks)
    path = _write(context, "smoke-report.md", body)
    return TaskResult(
        ok=False,
        summary="smoke aborted: the service could not create a link",
        error="smoke_precondition_failed",
        artifacts=[Artifact(name="smoke_report", kind="report", path=path, content=body)],
        metrics={"smoke_passed": 0.0, "smoke_failed": float(len(checks))},
    )


@register("security_control_verifier")
class SecurityControlVerifier(BaseAgent):
    """Prove a named control is enforced by trying to violate it.

    Grafted into the graph at runtime by the clarification broker. A control
    that exists in the code but is not wired into the request path fails here.
    """

    CONTROLS = {
        "malicious_url_screening": "_verify_url_screening",
        "rate_limiting": "_verify_rate_limiting",
    }

    def execute(self, context: AgentContext) -> TaskResult:
        control = context.param("control")
        handler = self.CONTROLS.get(control)
        if handler is None:
            return TaskResult.failure(
                f"no verifier for control {control!r}",
                f"unsupported control: {control}",
            )
        _ensure_src_on_path(context)
        return getattr(self, handler)(context)

    def _verify_url_screening(self, context: AgentContext) -> TaskResult:
        from fastapi.testclient import TestClient

        from shortener.app import create_app
        from shortener.config import Settings

        settings = Settings(
            database_url="memory://",
            rate_limit_enabled=False,
            blocked_hosts=("known-phishing.example",),
        )
        client = TestClient(create_app(settings), follow_redirects=False)

        hostile = [
            ("javascript scheme", "javascript:alert(1)"),
            ("data scheme", "data:text/html,<script>alert(1)</script>"),
            ("file scheme", "file:///etc/passwd"),
            ("loopback ipv4", "http://127.0.0.1:8000/admin"),
            ("loopback name", "http://localhost/admin"),
            ("link-local metadata", "http://169.254.169.254/latest/meta-data/"),
            ("rfc1918", "http://10.0.0.5/internal"),
            ("embedded credentials", "https://user:pass@evil.example/"),
            ("operator blocklist", "https://known-phishing.example/login"),
        ]
        results = []
        for label, url in hostile:
            response = client.post("/api/v1/links", json={"target_url": url})
            blocked = response.status_code == 422
            results.append({"check": f"rejects {label}", "passed": blocked,
                            "detail": f"status={response.status_code}"})

        benign = client.post("/api/v1/links", json={"target_url": "https://example.com/ok"})
        results.append({"check": "allows a benign https target",
                        "passed": benign.status_code == 201,
                        "detail": f"status={benign.status_code}"})

        return _control_result(context, "malicious_url_screening", results,
                               gap="DNS-rebinding SSRF is not covered; egress filtering required.")

    def _verify_rate_limiting(self, context: AgentContext) -> TaskResult:
        from fastapi.testclient import TestClient

        from shortener.app import create_app
        from shortener.config import Settings

        settings = Settings(
            database_url="memory://",
            rate_limit_enabled=True,
            rate_limit_capacity=3,
            rate_limit_refill_per_second=0.01,
        )
        client = TestClient(create_app(settings), follow_redirects=False)

        statuses = [
            client.post("/api/v1/links", json={"target_url": f"https://example.com/{index}"}).status_code
            for index in range(6)
        ]
        throttled = statuses.count(429)
        limited = client.post("/api/v1/links", json={"target_url": "https://example.com/x"})

        results = [
            {"check": "excess requests are throttled", "passed": throttled >= 1,
             "detail": f"statuses={statuses}"},
            {"check": "429 carries Retry-After",
             "passed": "retry-after" in {key.lower() for key in limited.headers},
             "detail": str(dict(limited.headers))[:160]},
            {"check": "ops endpoints stay reachable while throttled",
             "passed": client.get("/healthz").status_code == 200},
        ]
        return _control_result(context, "rate_limiting", results,
                               gap="Limiter is per-process; multi-replica needs a shared store.")


def _control_result(
    context: AgentContext, control: str, results: list[dict], *, gap: str
) -> TaskResult:
    passed = sum(1 for item in results if item["passed"])
    failed = len(results) - passed
    body = (
        f"# Control verification: `{control}`\n\n"
        f"{passed}/{len(results)} checks passed.\n\n"
        + _render_checks(results)
        + f"\n**Known gap.** {gap}\n"
    )
    path = _write(context, f"control-{control}.md", body)
    return TaskResult(
        ok=failed == 0,
        summary=f"{control}: {passed}/{len(results)} checks passed",
        error=None if failed == 0 else f"{failed} control check(s) failed",
        artifacts=[
            Artifact(name=f"control_{control}", kind="report", path=path, content=body,
                     metadata={"passed": passed, "failed": failed, "known_gap": gap})
        ],
        decisions=[
            context.decision(
                summary=f"Verified {control} by attempting to violate it",
                rationale=(
                    "Presence checks (does the code mention a blocklist?) pass even when a "
                    "control is not wired into the request path. Behavioural verification "
                    "is the only kind that catches that."
                ),
                derived_from=["clarifications"],
            )
        ],
        facts={f"control_{control}_verified": failed == 0},
        metrics={"control_checks_passed": float(passed), "control_checks_failed": float(failed)},
    )


def _render_checks(checks: list[dict]) -> str:
    lines = ["| Check | Result | Detail |", "|-------|--------|--------|"]
    for item in checks:
        icon = "PASS" if item["passed"] else "FAIL"
        detail = str(item.get("detail", "")).replace("|", "\\|")[:120]
        lines.append(f"| {item['check']} | {icon} | {detail} |")
    return "\n".join(lines) + "\n"
