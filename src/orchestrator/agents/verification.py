"""Verification-stage agents: tests, static security review, regression baseline."""

from __future__ import annotations

import ast
import json
import os
import re
import sys
from xml.etree import ElementTree

from ..types import Artifact, TaskResult
from .base import AgentContext, BaseAgent, register

_PYTEST_SUMMARY = re.compile(
    r"(?:(?P<passed>\d+) passed)|(?:(?P<failed>\d+) failed)|"
    r"(?:(?P<errors>\d+) error)|(?:(?P<skipped>\d+) skipped)"
)


def pytest_command(target: str, report_path: str) -> list[str]:
    """Build the pytest invocation.

    ``-o addopts=`` clears whatever the project's ``pyproject.toml`` sets.
    Without it the project's own ``-q`` combines with a second ``-q`` into
    ``-qq``, which suppresses the summary line entirely -- the run looks like
    it executed zero tests. Results are read from JUnit XML rather than the
    console for exactly this reason: scraping human-facing output is fragile,
    and a parser that silently reports zero is worse than one that errors.
    """
    return [
        sys.executable, "-m", "pytest", target,
        "-o", "addopts=",
        "-p", "no:cacheprovider",
        "--tb=short",
        f"--junitxml={report_path}",
    ]


def parse_junit(path: str) -> dict[str, int] | None:
    """Read pass/fail counts from a JUnit XML report, or None if unreadable."""
    if not os.path.exists(path):
        return None
    try:
        tree = ElementTree.parse(path)
    except ElementTree.ParseError:
        return None
    root = tree.getroot()
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    for suite in suites:
        total = int(suite.get("tests", 0))
        failures = int(suite.get("failures", 0))
        errors = int(suite.get("errors", 0))
        skipped = int(suite.get("skipped", 0))
        counts["failed"] += failures
        counts["errors"] += errors
        counts["skipped"] += skipped
        counts["passed"] += max(0, total - failures - errors - skipped)
    return counts


def _write(context: AgentContext, filename: str, body: str) -> str:
    directory = os.path.join(context.output_dir, "artifacts")
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, filename)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(body)
    return path


def _parse_pytest_output(text: str) -> dict[str, int]:
    counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    # The summary line is the last one containing these tokens; scanning the
    # whole output would also match test names that happen to contain them.
    tail = "\n".join(text.strip().splitlines()[-12:])
    for match in _PYTEST_SUMMARY.finditer(tail):
        for key, value in match.groupdict().items():
            if value:
                counts["errors" if key == "errors" else key] += int(value)
    return counts


@register("test_runner")
class TestRunner(BaseAgent):
    """Execute the real pytest suite and report real counts.

    The ``tests_pass`` exit gate reads these metrics, so a regression here
    genuinely stops the release node from becoming ready.
    """

    def execute(self, context: AgentContext) -> TaskResult:
        target = context.param("test_path", "tests")
        directory = os.path.join(context.output_dir, "artifacts")
        os.makedirs(directory, exist_ok=True)
        report_path = os.path.join(directory, f"junit-{context.spec.id}.xml")
        command = pytest_command(target, report_path)
        try:
            completed = context.run_command(command, timeout=300)
        except Exception as exc:  # subprocess.TimeoutExpired and friends
            return TaskResult.failure(
                "pytest did not complete", f"{type(exc).__name__}: {exc}"
            )

        output = (completed.stdout or "") + (completed.stderr or "")
        counts = parse_junit(report_path) or _parse_pytest_output(output)
        total = counts["passed"] + counts["failed"] + counts["errors"]
        ok = completed.returncode == 0 and counts["failed"] == 0 and counts["errors"] == 0

        body = (
            f"# Test report\n\n"
            f"- command: `{' '.join(command)}`\n"
            f"- exit code: {completed.returncode}\n"
            f"- passed: {counts['passed']}\n"
            f"- failed: {counts['failed']}\n"
            f"- errors: {counts['errors']}\n"
            f"- skipped: {counts['skipped']}\n\n"
            "## Output (tail)\n\n```\n"
            + "\n".join(output.strip().splitlines()[-40:])
            + "\n```\n"
        )
        path = _write(context, "test-report.md", body)

        return TaskResult(
            ok=ok,
            summary=(
                f"{counts['passed']} passed, {counts['failed']} failed, "
                f"{counts['errors']} error(s)"
            ),
            error=None if ok else f"pytest exited {completed.returncode}",
            artifacts=[
                Artifact(name="test_report", kind="report", path=path, content=body,
                         metadata=counts)
            ],
            decisions=[
                context.decision(
                    summary="Gate the pipeline on a real test run, not a claimed one",
                    rationale=(
                        "The exit gate reads the parsed pass/fail counts. An agent that "
                        "merely asserted success would not be able to move this number, "
                        "which is the point of separating gate evaluation from the agent."
                    ),
                    derived_from=["openapi_schema"],
                )
            ],
            facts={"test_counts": counts, "tests_total": total},
            metrics={
                "tests_passed": float(counts["passed"]),
                "tests_failed": float(counts["failed"] + counts["errors"]),
                "tests_skipped": float(counts["skipped"]),
            },
        )


@register("regression_baseline")
class RegressionBaseline(BaseAgent):
    """Brownfield only: capture the pre-change behaviour to compare against.

    Without a baseline, "the tests pass" says nothing about whether a change
    altered behaviour that was previously correct.
    """

    def execute(self, context: AgentContext) -> TaskResult:
        target = context.param("test_path", "tests")
        directory = os.path.join(context.output_dir, "artifacts")
        os.makedirs(directory, exist_ok=True)
        report_path = os.path.join(directory, "junit-baseline.xml")
        completed = context.run_command(pytest_command(target, report_path), timeout=300)
        counts = parse_junit(report_path) or _parse_pytest_output(
            (completed.stdout or "") + (completed.stderr or "")
        )
        baseline = {
            "test_counts": counts,
            "exit_code": completed.returncode,
            "impacted_modules": context.fact("impacted_modules", []),
        }
        body = "# Regression baseline\n\n```json\n" + json.dumps(baseline, indent=2) + "\n```\n"
        path = _write(context, "regression-baseline.md", body)

        return TaskResult(
            ok=completed.returncode == 0,
            summary=f"baseline captured: {counts['passed']} passing before any change",
            error=None if completed.returncode == 0 else "baseline suite is already red",
            artifacts=[
                Artifact(name="regression_baseline", kind="report", path=path,
                         content=body, metadata=counts)
            ],
            decisions=[
                context.decision(
                    summary="Refuse to modify a codebase whose baseline is red",
                    rationale=(
                        "Changing code on top of failing tests makes attribution "
                        "impossible: you can no longer tell which failures you caused."
                    ),
                    derived_from=["impact_map"],
                )
            ],
            facts={"regression_baseline": baseline},
            metrics={"baseline_passed": float(counts["passed"])},
        )


# --------------------------------------------------------------------------
# Static security review
# --------------------------------------------------------------------------

_DANGEROUS_CALLS = {
    "eval": ("critical", "arbitrary code execution"),
    "exec": ("critical", "arbitrary code execution"),
    "pickle.loads": ("high", "deserialisation of untrusted data"),
    "os.system": ("high", "shell injection"),
    "yaml.load": ("high", "unsafe YAML deserialisation"),
}

_SECRET_PATTERNS = (
    (re.compile(r"ghp_[A-Za-z0-9]{20,}"), "critical", "GitHub personal access token"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "critical", "AWS access key id"),
    (re.compile(r"sk-ant-[A-Za-z0-9\-_]{20,}"), "critical", "Anthropic API key"),
    (re.compile(r"-----BEGIN (?:RSA |EC )?PRIVATE KEY-----"), "critical", "private key"),
)


@register("security_reviewer")
class SecurityReviewer(BaseAgent):
    """AST-based static review of the product source.

    AST rather than grep: a regex for ``eval(`` matches a comment and misses
    ``builtins.eval``. Findings are severity-ranked and the
    ``no_critical_findings`` exit gate blocks the run on high or critical.
    """

    def execute(self, context: AgentContext) -> TaskResult:
        root = os.path.join(context.workspace, context.param("source_root", "src/shortener"))
        findings: list[dict] = []
        scanned = 0

        for directory, _, filenames in os.walk(root):
            for filename in sorted(filenames):
                if not filename.endswith(".py"):
                    continue
                path = os.path.join(directory, filename)
                relative = os.path.relpath(path, context.workspace)
                scanned += 1
                with open(path, encoding="utf-8") as handle:
                    source = handle.read()
                findings.extend(_scan_secrets(source, relative))
                findings.extend(_scan_ast(source, relative))

        findings.extend(_scan_posture(context, root))

        severities = {level: 0 for level in ("critical", "high", "medium", "low", "info")}
        for finding in findings:
            severities[finding["severity"]] += 1

        body = _render_findings(findings, scanned)
        path = _write(context, "security-review.md", body)

        blocking = severities["critical"] + severities["high"]
        return TaskResult(
            ok=True,  # The agent's job is to report; the gate decides pass/fail.
            summary=(
                f"scanned {scanned} file(s): {severities['critical']} critical, "
                f"{severities['high']} high, {severities['medium']} medium"
            ),
            artifacts=[
                Artifact(name="security_review", kind="report", path=path, content=body,
                         metadata=severities)
            ],
            decisions=[
                context.decision(
                    summary="Report findings; let the gate decide whether they block",
                    rationale=(
                        "If the reviewing agent also decided pass/fail, a bug in its "
                        "severity logic would silently unblock a release. The gate reads "
                        "the counts independently."
                    ),
                    derived_from=["openapi_schema"],
                )
            ],
            facts={"security_findings": findings, "security_blocking": blocking},
            metrics={
                "critical_findings": float(severities["critical"]),
                "high_findings": float(severities["high"]),
                "medium_findings": float(severities["medium"]),
                "files_scanned": float(scanned),
            },
        )


def _scan_secrets(source: str, relative: str) -> list[dict]:
    findings = []
    for pattern, severity, label in _SECRET_PATTERNS:
        for match in pattern.finditer(source):
            line = source[: match.start()].count("\n") + 1
            findings.append({
                "severity": severity,
                "file": relative,
                "line": line,
                "rule": "hardcoded-secret",
                "message": f"possible {label} committed to source",
            })
    return findings


def _scan_ast(source: str, relative: str) -> list[dict]:
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [{
            "severity": "high", "file": relative, "line": exc.lineno or 0,
            "rule": "syntax-error", "message": f"file does not parse: {exc.msg}",
        }]

    findings = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = _call_name(node.func)
            if name in _DANGEROUS_CALLS:
                severity, why = _DANGEROUS_CALLS[name]
                findings.append({
                    "severity": severity, "file": relative, "line": node.lineno,
                    "rule": "dangerous-call", "message": f"{name}() -- {why}",
                })
            # subprocess with shell=True is a shell-injection vector.
            if name.startswith("subprocess."):
                for keyword in node.keywords:
                    if (keyword.arg == "shell"
                            and isinstance(keyword.value, ast.Constant)
                            and keyword.value.value is True):
                        findings.append({
                            "severity": "high", "file": relative, "line": node.lineno,
                            "rule": "shell-true",
                            "message": f"{name}(shell=True) -- shell injection risk",
                        })
        if isinstance(node, ast.ExceptHandler) and node.type is None:
            findings.append({
                "severity": "low", "file": relative, "line": node.lineno,
                "rule": "bare-except",
                "message": "bare `except:` swallows KeyboardInterrupt and SystemExit",
            })
    return findings


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_call_name(node.value)}.{node.attr}"
    return ""


def _scan_posture(context: AgentContext, root: str) -> list[dict]:
    """Positive-control checks: assert the security design is actually present."""
    findings: list[dict] = []
    validation = os.path.join(root, "validation.py")
    if not os.path.exists(validation):
        findings.append({
            "severity": "critical", "file": "src/shortener/validation.py", "line": 0,
            "rule": "missing-control",
            "message": "no central URL validation module -- open-redirect and SSRF unmitigated",
        })
        return findings

    with open(validation, encoding="utf-8") as handle:
        source = handle.read()
    required = {
        "allowed_schemes": "scheme allowlist",
        "is_private": "private-network blocking",
        "username": "embedded-credential rejection",
    }
    for token, label in required.items():
        if token not in source:
            findings.append({
                "severity": "high", "file": "src/shortener/validation.py", "line": 0,
                "rule": "missing-control", "message": f"{label} not implemented",
            })

    findings.append({
        "severity": "info", "file": "src/shortener/validation.py", "line": 0,
        "rule": "accepted-risk",
        "message": (
            "hostnames are not DNS-resolved at validation time (TOCTOU); "
            "DNS-rebinding SSRF must be handled by egress filtering -- see ADR-005"
        ),
    })
    return findings


def _render_findings(findings: list[dict], scanned: int) -> str:
    order = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
    ordered = sorted(findings, key=lambda item: (order[item["severity"]], item["file"], item["line"]))
    lines = [
        "# Security review",
        "",
        f"Static AST review of {scanned} source file(s).",
        "",
        "| Severity | File | Line | Rule | Finding |",
        "|----------|------|------|------|---------|",
    ]
    for finding in ordered:
        lines.append(
            f"| {finding['severity']} | `{finding['file']}` | {finding['line']} | "
            f"{finding['rule']} | {finding['message']} |"
        )
    if not ordered:
        lines.append("| - | - | - | - | no findings |")
    return "\n".join(lines) + "\n"
