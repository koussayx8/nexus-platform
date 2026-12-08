#!/usr/bin/env bash
# Demo: S1 gray failure at level 3 (hang every pod; detect, propose, act, verify).
#
# What:      Sources lib.sh, injects S1 through the harness runner after a typed
#            "yes", and shows the Incident moving to Resolved.
# Called by: a human during the demo: bash scripts/demo/s1.sh.
# Calls:     scripts/demo/lib.sh (demo_run, runner, kubectl).
# Flow:      presenter → s1.sh → runner inject → alert → Incident → restart → Resolved
#
# s1.sh — S1 gray failure at L3: hang every sample-api pod, watch detect -> propose -> act -> verify.
# Every cluster or Git change asks for a typed "yes". See docs/demo/README.md.
# shellcheck disable=SC2034  # the D_* variables are read by demo_run in lib.sh
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
need_tools
D_ID=S1 D_LEVEL=3
D_TITLE="gray failure (hung handlers, liveness green)"
D_EXPECT="Resolved / remediation_verified in about 4-7 min (Detected +1m50, restart_workload, 2 evictions, restart_v1)"
D_INJECT_WHAT="POST /fault/hang on every sample-api pod in nexus-dev (one kubectl exec per pod)"
D_INJECT_ARGS=() D_RESET_ARGS=()
D_EXPECT_ALERTS=(NexusLatencyAnomaly)
D_EXPECT_WHY="It fires after its for: 1m, about 1m50 after the inject."
demo_run
