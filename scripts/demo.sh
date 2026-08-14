#!/usr/bin/env bash
# End-to-end demonstration of all three scenarios.
#
#   ./scripts/demo.sh
#
# Exit codes from the orchestrator are meaningful and are checked below:
#   0 = succeeded   1 = failed   2 = halted for a human
set -uo pipefail

cd "$(dirname "$0")/.."
export PYTHONPATH=src

banner() { printf '\n\033[1m%s\033[0m\n%s\n' "$1" "$(printf '=%.0s' {1..78})"; }

banner "0. Test suite"
python -m pytest -q || { echo "tests failed; aborting demo"; exit 1; }

banner "1. Greenfield — build the service from a clear requirement"
python -m orchestrator run greenfield \
  --autonomy supervised --approvals preseeded --approvals-file examples/approvals.json --quiet
[ $? -eq 0 ] || echo "!! expected greenfield to succeed"

banner "2. Brownfield — change existing code, gated on real impact analysis"
python -m orchestrator run brownfield \
  --approvals preseeded --approvals-file examples/approvals.json --quiet
[ $? -eq 0 ] || echo "!! expected brownfield to succeed"

banner "3a. Ambiguous — must HALT rather than guess"
python -m orchestrator run ambiguous --quiet
status=$?
[ $status -eq 2 ] && echo ">> halted for a human, as intended (exit 2)" \
                  || echo "!! expected exit 2, got $status"

banner "3b. Ambiguous — resume with answers; the run re-plans and grafts new nodes"
python -m orchestrator run ambiguous \
  --clarifications examples/clarifications.json \
  --approvals preseeded --approvals-file examples/approvals.json --quiet
[ $? -eq 0 ] || echo "!! expected the resumed run to succeed"

banner "Evidence"
ls -1d runs/*/ | tail -4
