# Security review

Static AST review of 14 source file(s).

| Severity | File | Line | Rule | Finding |
|----------|------|------|------|---------|
| info | `src/shortener/validation.py` | 0 | accepted-risk | hostnames are not DNS-resolved at validation time (TOCTOU); DNS-rebinding SSRF must be handled by egress filtering -- see ADR-005 |
