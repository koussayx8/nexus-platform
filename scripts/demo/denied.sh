#!/usr/bin/env bash
# Demo: the "denied" moment alone (scale sample-api to 40 is refused, layer named).
#
# What:      Sources lib.sh and, after a typed "yes", runs kubectl scale
#            --replicas=40 --dry-run=server as the operator's ServiceAccount, then
#            shows which layer refused it.
# Called by: a human during the demo: bash scripts/demo/denied.sh.
# Calls:     scripts/demo/lib.sh (helpers, kubectl).
# Flow:      presenter → denied.sh → lib.sh → kubectl dry-run → refused, layer shown
#
# denied.sh — the "denied" moment on its own: scale sample-api to 40, refused, with the layer named.
# One typed "yes" for the server-side dry-run. See docs/demo/README.md.
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
need_tools
denied_moment
