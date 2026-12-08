#!/usr/bin/env bash
# Asserts the target platform state by milestone and writes docs/CURRENT_STATE.md.
#
# What:      Read-only checks (Applications, digests, namespaces and levels, pods,
#            CRD, operator, Flight Recorder, RBAC, and with --milestone m3 the
#            Kyverno policies, NetworkPolicies and Reasoner). Any failed check makes
#            the exit code non-zero.
# Called by: scripts/bootstrap.sh (step i), or a human by hand; tested offline by
#            scripts/tests/verify-*.sh (repo-checks.sh).
# Calls:     kubectl (read), helm list, git, curl, scripts/lib/readonly.sh,
#            scripts/lib/apps-stable.jq.
# Writes:    docs/CURRENT_STATE.md.
# Flow:      bootstrap.sh / human → verify-state.sh → CURRENT_STATE.md | fail:
#            exit non-zero
#
# verify-state.sh — asserts the M0 target state and writes docs/CURRENT_STATE.md.
#
# Spec §25/§27, TASKS.md M0-5 item 2. Unlike capture-state.sh's check() (findings never fail
# the run), every verify() call here drives the script's own exit code: non-zero on any failure.
#
# M0 scope (TASKS.md M0-5): Application health, one default Grafana datasource, no
# Loki/Crossplane/sample-db, the sample-api digest and /metrics, namespace autonomy levels,
# pod readiness, the audit-log probe, and the Kill Switch. M1 (TASKS.md M1-3) adds the
# dependency-db Application and pod, and informational container restart counts; M1-5 adds the
# sample-api /items check against the Dependency DB. M1b-8 adds the `nexus` Application, the
# Incident CRD with C1-C4 and its Prune=false,Delete=false annotation (M11), and the operator Ready
# on its Git-pinned digest (M12). M2 (G7) adds the Flight Recorder DB (M13), the staged RBAC (M14)
# and the live rollout strategy against Git (M15), and reads the nexus-dev level from Git (M5).
# M3 (G7; --milestone m3) adds K1-K6 present, Ready and in Enforce (M16), the N1-N6 NetworkPolicies
# present (M17) and the Reasoner Ready with the expected index hash (M18). The default milestone is
# m2, which runs M1-M15, M19 (nexus_operator_recorder_up = 1), M20 (the Alertmanager Telegram Secret
# and Alertmanager Ready; ADR-040 decision 12) and the informational I1.
#
# Every kubectl call names the cluster, `--context default`: the reads through k() (lib/readonly.sh),
# the two port-forwards (M4, M10) and the audit probe (M7). None follows the kubeconfig's current context.
#
# Usage: scripts/verify-state.sh [--out PATH] [--milestone m2|m3]
#   --out PATH        where the report is written (default: docs/CURRENT_STATE.md)
#   --milestone M     m2 (default) runs M1-M15, M19 and M20; m3 adds M16-M18 and needs
#                     NEXUS_VERIFY_REASONER_INDEX_HASH (the 64-hex corpus hash from `make index`)
# Env: NEXUS_VERIFY_APPS_TIMEOUT (default 1140) bounds the M1 retry window, in seconds.
#      NEXUS_VERIFY_ITEMS_NAMESPACES (default "nexus-dev nexus-prod") limits the M10 /items check;
#      any value outside those two is a script error.
#      NEXUS_VERIFY_REASONER_INDEX_HASH: the expected Reasoner corpus hash, required by --milestone m3.
#
# Exit codes: 0 every check passed; 1 at least one check failed; 2 script error.

set -uo pipefail

OUT_PATH=docs/CURRENT_STATE.md
MILESTONE=m2
FLAGS=
args=("$@")
i=0
while (( i < ${#args[@]} )); do
  case ${args[$i]} in
    --out) i=$((i+1)); OUT_PATH=${args[$i]:-} ;;
    --milestone) i=$((i+1)); MILESTONE=${args[$i]:-} ;;
    *) echo "verify-state: unknown argument ${args[$i]}" >&2; exit 2 ;;
  esac
  i=$((i+1))
done
[[ -n $OUT_PATH ]] || { echo "verify-state: --out needs a path" >&2; exit 2; }
case $MILESTONE in
  m2) ;;
  m3)
    FLAGS=" --milestone m3"
    [[ ${NEXUS_VERIFY_REASONER_INDEX_HASH:-} =~ ^(sha256:)?[0-9a-f]{64}$ ]] \
      || { echo "verify-state: --milestone m3 needs NEXUS_VERIFY_REASONER_INDEX_HASH (64 lowercase hex digits)" >&2; exit 2; } ;;
  *) echo "verify-state: --milestone must be m2 or m3, got '$MILESTONE'" >&2; exit 2 ;;
esac

ITEMS_NAMESPACES=${NEXUS_VERIFY_ITEMS_NAMESPACES:-nexus-dev nexus-prod}
[[ -n ${ITEMS_NAMESPACES//[[:space:]]/} ]] || { echo "verify-state: NEXUS_VERIFY_ITEMS_NAMESPACES names no namespace" >&2; exit 2; }
for ns in $ITEMS_NAMESPACES; do
  case $ns in
    nexus-dev|nexus-prod) ;;
    *) echo "verify-state: NEXUS_VERIFY_ITEMS_NAMESPACES: unknown namespace $ns (nexus-dev, nexus-prod)" >&2; exit 2 ;;
  esac
done

REPO_ROOT=$(git rev-parse --show-toplevel 2>/dev/null) || { echo "verify-state: not inside a git repository" >&2; exit 2; }
cd "$REPO_ROOT" || exit 2
command -v jq >/dev/null 2>&1 || { echo "verify-state: jq is required" >&2; exit 2; }

export GIT_OPTIONAL_LOCKS=0 GIT_PAGER=cat PAGER=cat
OUT=$(mktemp -d)   # scratch dir for the shared library's guard-violation marker only
trap 'rm -rf -- "$OUT"' EXIT

# shellcheck source=lib/readonly.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/readonly.sh"

REPORT=$(mktemp)
PASS_COUNT=0
FAIL_COUNT=0

log() { printf '%s\n' "$*" >> "$REPORT"; }

# verify <id> <description> <function> [args...]
# The function prints detail lines to stdout and returns 0 (pass) or non-zero (fail).
verify() {
  local id=$1 desc=$2 detail rc
  shift 2
  detail=$("$@" 2>&1); rc=$?
  if (( rc == 0 )); then
    printf '[PASS] %-4s %s\n' "$id" "$desc"
    log "### $id — $desc — PASS"
    PASS_COUNT=$((PASS_COUNT + 1))
  else
    printf '[FAIL] %-4s %s\n' "$id" "$desc"
    log "### $id — $desc — **FAIL**"
    FAIL_COUNT=$((FAIL_COUNT + 1))
  fi
  [[ -n $detail ]] && { printf '%s\n' "$detail" | sed 's/^/       /'; log '```'; log "$detail"; log '```'; }
}

# info <id> <description> <function> [args...]
# Informational only: reported like verify(), but never counted as a pass or a failure.
info() {
  local id=$1 desc=$2 detail
  shift 2
  detail=$("$@" 2>&1)
  printf '[INFO] %-4s %s\n' "$id" "$desc"
  log "### $id — $desc — INFO"
  [[ -n $detail ]] && { printf '%s\n' "$detail" | sed 's/^/       /'; log '```'; log "$detail"; log '```'; }
  return 0
}

# ---------------------------------------------------------------------------
# Expected commits. Each Application tracks a branch (ADR-013/ADR-017): sample-api-dev ->
# experiment/dev-state, every other one -> main. Reading the local checkout would check whatever
# happens to be checked out here, so M1 and M4 read origin/<branch> after one explicit fetch at the
# start of the run. This is the one deliberate exception to the shared g() wrapper's "never
# fetch": fetch only updates remote-tracking refs, it never touches the working tree.
# ---------------------------------------------------------------------------
FETCH_OK=0
git fetch origin main experiment/dev-state >/dev/null 2>&1 && FETCH_OK=1

# ---------------------------------------------------------------------------
# M1. Every Application Synced, Healthy and at the expected commit, in one snapshot, held for
# 60 s (TASKS.md M1-3 commit 7). Judged by the same predicate as bootstrap.sh step h,
# scripts/lib/apps-stable.jq: `Synced` alone is relative to the last revision ArgoCD fetched, so
# for up to ~180 s after a merge every app is Synced/Healthy at the old commit.
#
# Polls every 5 s and passes only after 60 s of consecutive true snapshots, never on the first
# success; any false snapshot resets the streak. At the bound it fails with the last snapshot.
# Every poll is written to the report. Read-only: no refresh annotation.
#
# Bound NEXUS_VERIFY_APPS_TIMEOUT, default 1140 s, derived as additive terms (ADR-020 addenda):
#   reconcile delay 480 s  the repo-server's Git reference cache (--revision-cache-expiration, 3 min
#                          default) in front of the controller's 120 s + up to 60 s jitter refresh:
#                          ~360 s worst case, 382 s measured at M1-5, plus margin. argocd-server is
#                          ClusterIP with no Ingress, so no webhook (ADR-014)
#   rollout         600 s  dependency-db's first start: startupProbe 150 x 2 s + a 300 s image pull
#   stable window    60 s
# Not included: sync-retry backoff after a failed sync (an M1-4-style race needs 1300 s). Changing
# the startupProbe budget, the pull allowance or the reconcile term means re-deriving all four
# ADR-020 values, this default and bootstrap.sh's dependency-db wait included.
# ---------------------------------------------------------------------------
EXPECTED_APPS=(root platform kyverno observability sample-api-dev sample-api-prod dependency-db nexus nexus-bot)
REPO_URL=https://github.com/koussayx8/nexus-platform.git
APPS_STABLE_JQ=scripts/lib/apps-stable.jq   # relative to REPO_ROOT, the working directory
APPS_TIMEOUT=${NEXUS_VERIFY_APPS_TIMEOUT:-1140}
STABLE_WINDOW=60
POLL_INTERVAL=5

v_applications() {
  local main devstate start elapsed streak streak_start=-1 snap detail stable
  (( FETCH_OK )) || { echo "git fetch origin main experiment/dev-state failed: the expected commits are unknown"; return 1; }
  main=$(git rev-parse origin/main) || return 1
  devstate=$(git rev-parse origin/experiment/dev-state) || return 1
  echo "expected: origin/main=$main origin/experiment/dev-state=$devstate"
  echo "bound ${APPS_TIMEOUT}s (NEXUS_VERIFY_APPS_TIMEOUT), stable window ${STABLE_WINDOW}s, poll every ${POLL_INTERVAL}s"
  start=$(date +%s)
  while :; do
    snap=$(k get applications.argoproj.io -n argocd -o json 2>/dev/null) || snap='{"items":[]}'
    detail=$(jq -c -f "$APPS_STABLE_JQ" --arg names "${EXPECTED_APPS[*]}" --arg repo "$REPO_URL" \
      --arg main "$main" --arg devstate "$devstate" --arg detail 1 <<<"$snap") \
      || { echo "evaluating $APPS_STABLE_JQ failed"; return 1; }
    stable=$(jq -r '.stable' <<<"$detail")
    elapsed=$(( $(date +%s) - start ))
    if [[ $stable == true ]]; then
      if (( streak_start < 0 )); then streak_start=$elapsed; fi
      streak=$(( elapsed - streak_start ))
    else
      streak_start=-1; streak=0
    fi
    printf '%s predicate=%s streak=%ss | %s\n' "$(date -u +%FT%TZ)" "$stable" "$streak" \
      "$(jq -r '[.apps[] | "\(.name) \(.sync // "-")/\(.health // "-") expected=\(.expected[0:7]) observed=\((.observed // ["-"]) | map(. // "-" | .[0:7]) | join(","))"] | join("; ")' <<<"$detail")"
    if [[ $stable == true ]] && (( streak >= STABLE_WINDOW )); then
      echo "stable at the expected commits for ${streak}s (after ${elapsed}s)"
      return 0
    fi
    if (( elapsed >= APPS_TIMEOUT )); then
      echo "not stable for ${STABLE_WINDOW}s within the ${APPS_TIMEOUT}s bound; last snapshot:"
      jq -r '.apps[] | "\(.name): sync=\(.sync // "-") health=\(.health // "-") expected=\(.expected) observed=\((.observed // ["-"]) | map(. // "-") | join(",")) ok=\(.ok)"' <<<"$detail"
      return 1
    fi
    sleep "$POLL_INTERVAL"
  done
}

# ---------------------------------------------------------------------------
# M2. Exactly one Grafana datasource with isDefault: true.
# ---------------------------------------------------------------------------
v_grafana_default() {
  local count
  count=$(k get cm -A -l grafana_datasource -o json 2>/dev/null \
    | jq -r '[.items[] | (.data // {})[] | scan("(?i)isDefault\"?\\s*:\\s*true")] | length')
  echo "isDefault:true count across labelled ConfigMaps = ${count:-0}"
  [[ ${count:-0} == 1 ]]
}

# ---------------------------------------------------------------------------
# M3. No Loki, no Crossplane, no sample-db.
# ---------------------------------------------------------------------------
v_no_removed() {
  local rc=0 hits
  hits=$(h list -A -a 2>/dev/null | awk 'NR>1 && tolower($0) ~ /loki|crossplane/')
  [[ -n $hits ]] && { echo "helm releases still present:"; echo "$hits"; rc=1; }
  hits=$(k get deploy,sts -A -o name 2>/dev/null | grep -iE 'loki|sample-db')
  [[ -n $hits ]] && { echo "workloads still present:"; echo "$hits"; rc=1; }
  hits=$(k get crd -o name 2>/dev/null | grep -c 'crossplane\.io')
  [[ ${hits:-0} -gt 0 ]] && { echo "$hits crossplane.io CRDs still present"; rc=1; }
  return $rc
}

# ---------------------------------------------------------------------------
# M4. sample-api: running digest matches Git; /metrics 200 with the two metric names.
# The digest is pinned per overlay (ADR-017), not in the base, and read from origin/<branch>
# after the fetch at the start of the run (see "Expected commits" above).
# ---------------------------------------------------------------------------
v_sample_api() {
  local rc=0
  local pairs=("nexus-dev experiment/dev-state dev" "nexus-prod main prod")
  local pair ns branch overlay git_digest
  for pair in "${pairs[@]}"; do
    read -r ns branch overlay <<<"$pair"
    git_digest=$(git show "origin/$branch:overlays/$overlay/kustomization.yaml" 2>/dev/null | grep -oE 'sha256:[0-9a-f]{64}' | head -n1)
    echo "$ns: Git-pinned digest from origin/$branch:overlays/$overlay/kustomization.yaml = ${git_digest:-NOT FOUND}"
    if [[ -z $git_digest ]]; then rc=1; continue; fi
    local ready
    ready=$(k get pods -n "$ns" -l app.kubernetes.io/name=sample-api -o json 2>/dev/null \
      | jq -r --arg d "$git_digest" '[.items[].status.containerStatuses[]? | select((.imageID // "" | contains($d)) and .ready == true)] | length')
    echo "$ns: ready pods running the pinned digest = ${ready:-0}"
    [[ ${ready:-0} -gt 0 ]] || rc=1
    v_metrics_probe "$ns" || rc=1
  done
  return $rc
}

v_metrics_probe() {   # <namespace> — temporary port-forward, stopped after, timeout-bounded
  local ns=$1 port lport body pid i code
  port=$(k get svc sample-api -n "$ns" -o jsonpath='{.spec.ports[0].port}' 2>/dev/null)
  [[ -n $port ]] || { echo "$ns: no sample-api Service"; return 1; }
  lport=$(( 20000 + RANDOM % 20000 ))
  body=$(mktemp)
  timeout 30 kubectl --context default --request-timeout=15s port-forward -n "$ns" svc/sample-api "$lport:$port" --address 127.0.0.1 >/dev/null 2>&1 &
  pid=$!
  trap '[[ -n ${pid:-} ]] && kill "$pid" 2>/dev/null' RETURN
  for i in $(seq 1 30); do kill -0 "$pid" 2>/dev/null || break; curl -s -o /dev/null "http://127.0.0.1:$lport/metrics" && break; sleep 0.2; done
  code=$(curl -s -o "$body" -w '%{http_code}' --max-time 8 "http://127.0.0.1:$lport/metrics")
  kill "$pid" 2>/dev/null; wait "$pid" 2>/dev/null
  echo "$ns: /metrics HTTP $code"
  local ok=0
  if [[ $code == 200 ]]; then
    grep -q '^http_requests_total' "$body" && grep -q '^http_request_duration_seconds' "$body" && ok=1
    [[ $ok == 1 ]] || echo "$ns: expected metric names not found"
  fi
  rm -f "$body"
  [[ $ok == 1 ]]
}

# ---------------------------------------------------------------------------
# M5. Namespace autonomy levels match ADR-018 (nexus-dev: the level committed on experiment/dev-state).
# ---------------------------------------------------------------------------
v_namespace_levels() {
  local rc=0 ns want got dev_level
  # nexus-dev is owned by sample-api-dev and its level is a commit on experiment/dev-state (the
  # Experiment Runner moves it, spec §3), so the expected value is read from that branch.
  dev_level=$(git show origin/experiment/dev-state:overlays/dev/namespace.yaml 2>/dev/null \
    | sed -nE 's/^[[:space:]]*nexus\.io\/autonomy-level:[[:space:]]*"?([0-9]+)"?[[:space:]]*$/\1/p' | head -n1)
  if [[ -z $dev_level ]]; then
    echo "nexus-dev: no autonomy-level in origin/experiment/dev-state:overlays/dev/namespace.yaml"
    dev_level=UNKNOWN; rc=1
  else
    echo "nexus-dev: expected level $dev_level from origin/experiment/dev-state:overlays/dev/namespace.yaml"
  fi
  for ns_want in "nexus-prod:1" "nexus-data:0" "nexus-dev:$dev_level" "nexus-system:" "nexus-reasoner:" "nexus-load:" "nexus-bot:"; do
    ns=${ns_want%%:*}; want=${ns_want#*:}
    if ! k get ns "$ns" >/dev/null 2>&1; then
      # A namespace that doesn't exist is not the same as one that exists unlabeled — even for
      # the namespaces where "want" is empty, an absent namespace must still fail.
      echo "$ns: NAMESPACE NOT FOUND (want label=${want:-<unset>})"
      rc=1
      continue
    fi
    got=$(k get ns "$ns" -o jsonpath='{.metadata.labels.nexus\.io/autonomy-level}' 2>/dev/null)
    echo "$ns: label=${got:-<unset>} want=${want:-<unset>}"
    [[ ${got:-} == "$want" ]] || rc=1
  done
  return $rc
}

# ---------------------------------------------------------------------------
# M6. Pod readiness: every container ready, except pods in phase Succeeded (skipped, not
# failed); a pod in phase Failed still fails the check (round 3/round-4 fix).
# ---------------------------------------------------------------------------
v_pod_readiness() {
  local rc=0
  local bad
  bad=$(k get pods -A -o json 2>/dev/null | jq -r '
    .items[]
    | select(.status.phase != "Succeeded")
    | . as $p
    | if .status.phase == "Failed" then
        "\($p.metadata.namespace)/\($p.metadata.name) phase=Failed"
      elif ([$p.status.containerStatuses[]?.ready] | all) then empty
      else
        "\($p.metadata.namespace)/\($p.metadata.name) phase=\($p.status.phase) not-all-containers-ready"
      end')
  local skipped
  skipped=$(k get pods -A -o json 2>/dev/null | jq -r '[.items[] | select(.status.phase == "Succeeded")] | length')
  echo "Succeeded pods skipped: ${skipped:-0}"
  if [[ -n $bad ]]; then echo "$bad"; rc=1; else echo "every non-Succeeded pod: all containers ready"; fi
  return $rc
}

# ---------------------------------------------------------------------------
# M7. Audit probe: one identifiable, side-effect-free write, confirmed in the audit log by
# name, plus an apiserver_audit_event_total delta. Policy rule 3 (§14) logs every write,
# including routine lease renewals, so "the log is growing" alone proves nothing — this
# check looks for one specific, unique event instead.
#
# The one deliberate non-read call in this script: --dry-run=server never persists anything,
# but it is a real, audited `create` request, so it is issued directly rather than through the
# shared k() wrapper (which treats every `create` as mutating, dry-run or not).
# ---------------------------------------------------------------------------
AUDIT_LOG=/var/log/nexus-audit/audit.log
v_audit_probe() {
  local probe rc=0 before_m after_m ef create_rc
  probe="verify-state-probe-$(date +%s)-$RANDOM"
  if [[ ! -r $AUDIT_LOG ]]; then
    echo "audit log not readable at $AUDIT_LOG (absent, or not yet bootstrapped with the new path/ACL)"
    return 1
  fi
  before_m=$(k get --raw /metrics 2>/dev/null | awk '/^apiserver_audit_event_total/{s+=$NF} END{print s+0}')
  ef=$(mktemp)
  timeout 15 kubectl --context default --request-timeout=10s create configmap "$probe" -n nexus-system \
    --from-literal=x=1 --dry-run=server -o yaml >/dev/null 2>"$ef"
  create_rc=$?
  if (( create_rc != 0 )); then
    echo "dry-run probe request failed: $(cat "$ef")"; rm -f "$ef"; return 1
  fi
  rm -f "$ef"
  sleep 1   # audit writes are buffered briefly
  after_m=$(k get --raw /metrics 2>/dev/null | awk '/^apiserver_audit_event_total/{s+=$NF} END{print s+0}')
  if grep -q "\"name\":\"$probe\"" "$AUDIT_LOG" 2>/dev/null; then
    echo "probe event '$probe' found in $AUDIT_LOG"
  else
    echo "probe event '$probe' NOT found in $AUDIT_LOG"
    rc=1
  fi
  echo "apiserver_audit_event_total: before=${before_m:-0} after=${after_m:-0}"
  (( ${after_m:-0} > ${before_m:-0} )) || { echo "apiserver_audit_event_total did not increase"; rc=1; }
  return $rc
}

# ---------------------------------------------------------------------------
# M8. Kill Switch active.
# ---------------------------------------------------------------------------
v_killswitch() {
  local state
  state=$(k get configmap nexus-killswitch -n nexus-system -o jsonpath='{.data.state}' 2>/dev/null)
  echo "nexus-killswitch state=${state:-<not found>}"
  [[ $state == active ]]
}

# ---------------------------------------------------------------------------
# M9. The Dependency DB pod is Ready (TASKS.md M1-3 commit 6; ADR-020). Its probes need TCP
# pg_isready and the init marker, so Ready means a completed init. The pod's uid and restartCount
# are printed for the S5 discard rule (change 9).
# ---------------------------------------------------------------------------
v_dependency_db() {
  local jf rc=0 phase ready uid restarts
  jf=$(mktemp)
  if ! k get pod dependency-db-0 -n nexus-data -o json >"$jf" 2>/dev/null; then
    echo "nexus-data/dependency-db-0: NOT FOUND"; rm -f "$jf"; return 1
  fi
  phase=$(jq -r '.status.phase // "-"' "$jf")
  ready=$(jq -r '[.status.containerStatuses[]? | select(.name == "dependency-db") | .ready][0] // false' "$jf")
  uid=$(jq -r '.metadata.uid // "-"' "$jf")
  restarts=$(jq -r '[.status.containerStatuses[]? | select(.name == "dependency-db") | .restartCount][0] // "-"' "$jf")
  echo "nexus-data/dependency-db-0: phase=$phase ready=$ready uid=$uid restartCount=$restarts"
  [[ $phase == Running && $ready == true ]] || rc=1
  rm -f "$jf"
  return $rc
}

# ---------------------------------------------------------------------------
# M11. The Incident CRD (spec §8; ADR-023, ADR-025): Established; CRD Validation C1-C3 present as
# x-kubernetes-validations (each message starts with its ID) and C4 as the replicas bounds [1, 5];
# and the Prune=false,Delete=false sync option, so ArgoCD never deletes Incidents with the CRD.
# ---------------------------------------------------------------------------
v_incident_crd() {
  local jf rc=0 established opts rules c4
  jf=$(mktemp)
  if ! k get crd incidents.nexus.io -o json >"$jf" 2>/dev/null; then
    echo "crd/incidents.nexus.io: NOT FOUND"; rm -f "$jf"; return 1
  fi
  established=$(jq -r '[.status.conditions[]? | select(.type == "Established") | .status][0] // "-"' "$jf")
  opts=$(jq -r '.metadata.annotations["argocd.argoproj.io/sync-options"] // "-"' "$jf")
  rules=$(jq -r '[.. | objects | .["x-kubernetes-validations"]? // empty | .[].message | capture("^(?<id>C[0-9]+):").id] | unique | join(",")' "$jf")
  c4=$(jq -r '[.spec.versions[] | select(.storage) | .schema.openAPIV3Schema.properties.spec.properties.approval.properties.parameters.properties.replicas | "\(.minimum),\(.maximum)"][0] // "-"' "$jf")
  echo "crd/incidents.nexus.io: Established=$established sync-options=$opts CEL rules=${rules:-none} C4 replicas bounds=$c4"
  [[ $established == True ]] || rc=1
  [[ $opts == "Prune=false,Delete=false" ]] || rc=1
  [[ $rules == "C1,C2,C3" ]] || rc=1
  [[ $c4 == "1,5" ]] || rc=1
  rm -f "$jf"
  return $rc
}

# ---------------------------------------------------------------------------
# M12. The NEXUS Operator (M1b-8; ADR-025): exactly one pod of Deployment nexus-operator Ready,
# running the digest pinned in origin/main:operator/k8s/deployment.yaml. Ready means its
# startupProbe passed, i.e. Kopf's startup (RBAC and configuration) succeeded. The restartCount is
# printed: a restart is a stop condition of the M1b-8 live acceptance.
# ---------------------------------------------------------------------------
v_operator() {
  local git_digest jf n ready restarts
  git_digest=$(git show origin/main:operator/k8s/deployment.yaml 2>/dev/null | grep -oE 'sha256:[0-9a-f]{64}' | head -n1)
  echo "nexus-operator: Git-pinned digest from origin/main:operator/k8s/deployment.yaml = ${git_digest:-NOT FOUND}"
  [[ -n $git_digest ]] || return 1
  jf=$(mktemp)
  if ! k get pods -n nexus-system -l app.kubernetes.io/name=nexus-operator -o json >"$jf" 2>/dev/null; then
    echo "nexus-system: listing operator pods failed"; rm -f "$jf"; return 1
  fi
  n=$(jq '.items | length' "$jf")
  ready=$(jq -r --arg d "$git_digest" '[.items[].status.containerStatuses[]? | select(.name == "operator" and (.imageID // "" | contains($d)) and .ready == true)] | length' "$jf")
  restarts=$(jq -r '[.items[].status.containerStatuses[]? | select(.name == "operator") | .restartCount] | map(tostring) | join(",")' "$jf")
  echo "nexus-system: operator pods=$n, Ready on the pinned digest=$ready, restartCount=${restarts:--}"
  rm -f "$jf"
  [[ $n == 1 && $ready == 1 ]]
}

# ---------------------------------------------------------------------------
# M10. sample-api /items reads the Dependency DB (TASKS.md M1-5, change 1): HTTP 200 with at least
# one row, per namespace in NEXUS_VERIFY_ITEMS_NAMESPACES. M1-5 run 1 sets nexus-prod only: until
# the forward-merge, nexus-dev still runs the image without /items. A skipped namespace is named in
# the report. Only the status, the row count and the app's own error code are printed, never rows.
# ---------------------------------------------------------------------------
v_items() {
  local rc=0 ns
  for ns in nexus-dev nexus-prod; do
    if [[ " $ITEMS_NAMESPACES " != *" $ns "* ]]; then
      echo "$ns: skipped (NEXUS_VERIFY_ITEMS_NAMESPACES=$ITEMS_NAMESPACES)"
      continue
    fi
    v_items_probe "$ns" || rc=1
  done
  return $rc
}

v_items_probe() {   # <namespace> — temporary port-forward, stopped after, timeout-bounded
  local ns=$1 port lport body pid i code rows err ok=0
  port=$(k get svc sample-api -n "$ns" -o jsonpath='{.spec.ports[0].port}' 2>/dev/null)
  [[ -n $port ]] || { echo "$ns: no sample-api Service"; return 1; }
  lport=$(( 20000 + RANDOM % 20000 ))
  body=$(mktemp)
  timeout 30 kubectl --context default --request-timeout=15s port-forward -n "$ns" svc/sample-api "$lport:$port" --address 127.0.0.1 >/dev/null 2>&1 &
  pid=$!
  trap '[[ -n ${pid:-} ]] && kill "$pid" 2>/dev/null' RETURN
  for i in $(seq 1 30); do kill -0 "$pid" 2>/dev/null || break; curl -s -o /dev/null "http://127.0.0.1:$lport/health" && break; sleep 0.2; done
  code=$(curl -s -o "$body" -w '%{http_code}' --max-time 8 "http://127.0.0.1:$lport/items")
  kill "$pid" 2>/dev/null; wait "$pid" 2>/dev/null
  if [[ $code == 200 ]]; then
    rows=$(jq -r '.items | length' "$body" 2>/dev/null)
    echo "$ns: /items HTTP 200, rows=${rows:-unparseable}"
    [[ $rows =~ ^[0-9]+$ ]] && (( rows > 0 )) && ok=1
  else
    err=$(jq -r '.error // empty' "$body" 2>/dev/null | grep -xE '[a-z_]{1,40}')
    echo "$ns: /items HTTP $code${err:+ error=$err}"
  fi
  rm -f "$body"
  [[ $ok == 1 ]]
}

# ---------------------------------------------------------------------------
# M13. The Flight Recorder DB StatefulSet is Ready (M2; ADR-031): every desired replica Ready.
# ---------------------------------------------------------------------------
v_fr_db() {
  local jf want ready
  jf=$(mktemp)
  if ! k get statefulset flight-recorder-db -n nexus-system -o json >"$jf" 2>/dev/null; then
    echo "nexus-system/flight-recorder-db: NOT FOUND"; rm -f "$jf"; return 1
  fi
  want=$(jq -r '.spec.replicas // 0' "$jf")
  ready=$(jq -r '.status.readyReplicas // 0' "$jf")
  rm -f "$jf"
  echo "nexus-system/flight-recorder-db: readyReplicas=$ready replicas=$want"
  [[ $want =~ ^[0-9]+$ && $ready =~ ^[0-9]+$ ]] && (( want > 0 && ready == want ))
}

# ---------------------------------------------------------------------------
# M14. Staged RBAC (spec §11): as the operator ServiceAccount, `auth can-i --list` per namespace.
# Verbs are the last bracket group of each row.
#   m2: scale and eviction in nexus-dev; neither in nexus-prod or nexus-data.
#   m3: platform/m3-live also binds the operator's nexus-prod grants (G8, plan D18), so scale and
#       eviction are expected in nexus-dev and nexus-prod, guarded by K1 (nexus-autonomy-floor
#       present, Ready, failurePolicy Fail, Enforce); still neither in nexus-data.
# A namespace that must have no grant fails on any scale or eviction row; a wildcard resource fails
# in nexus-prod and nexus-data.
# ---------------------------------------------------------------------------
OPERATOR_SA=system:serviceaccount:nexus-system:nexus-operator
v_staged_rbac() {
  local rc=0 ns list rows scale evict wild granted=" nexus-dev " k1
  if [[ ${MILESTONE:-m2} == m3 ]]; then
    granted=" nexus-dev nexus-prod "
    if ! k1=$(k get clusterpolicy nexus-autonomy-floor -o json 2>/dev/null); then
      echo "K1 nexus-autonomy-floor: NOT FOUND (the nexus-prod grants are unguarded)"; rc=1
    else
      k1=$(jq -r '
        ((.spec.validationFailureAction // "Audit")) as $dflt
        | [.spec.rules[]? | select(.validate != null) | (.validate.failureAction // $dflt)] as $acts
        | ((.status.ready // false) or ([.status.conditions[]? | select(.type == "Ready" and .status == "True")] | length > 0)) as $ready
        | "ready=\($ready) failurePolicy=\(.spec.failurePolicy // "-") ok=\($ready and (.spec.failurePolicy == "Fail") and ($acts | length > 0) and ($acts | all(. == "Enforce")))"' <<<"$k1")
      echo "K1 nexus-autonomy-floor (guards the nexus-prod grants): $k1"
      [[ $k1 == *"ok=true" ]] || rc=1
    fi
  fi
  for ns in nexus-dev nexus-prod nexus-data; do
    if ! list=$(k auth can-i --list -n "$ns" --as="$OPERATOR_SA" 2>&1); then
      echo "$ns: auth can-i --list failed"; rc=1; continue
    fi
    rows=$(awk 'NR>1 && NF {
        v=$0; sub(/[[:space:]]*$/, "", v); sub(/.*\[/, "", v); sub(/\]$/, "", v)
        print $1 "\t" v }' <<<"$list")
    scale=$(awk -F'\t' '$1 ~ /(^|\.)?deployments(\.apps)?\/scale$/ {print $2}' <<<"$rows")
    evict=$(awk -F'\t' '$1 ~ /^pods\/eviction$/ {print $2}' <<<"$rows")
    wild=$(awk -F'\t' '$1 == "*" || $1 == "*.*" || $1 ~ /\/\*$/ {print $1}' <<<"$rows")
    echo "$ns: scale verbs=[${scale:--}] eviction verbs=[${evict:--}] wildcard resources=[${wild:--}]"
    if [[ $granted == *" $ns "* ]]; then
      [[ " $scale " == *" patch "* && " $scale " == *" update "* && " $evict " == *" create "* ]] || rc=1
      [[ $ns == nexus-dev || -z $wild ]] || rc=1
    else
      [[ -z $scale && -z $evict && -z $wild ]] || rc=1
    fi
  done
  return $rc
}

# ---------------------------------------------------------------------------
# M15. The live sample-api rollout strategy equals Git (ADR-022): type, maxSurge, maxUnavailable,
# from apps/sample-api/k8s/base/deployment.yaml on the branch each namespace tracks. Scaling
# before this holds could take pods away on a rollout.
# ---------------------------------------------------------------------------
git_strategy() {   # <branch> -> "<type> <maxSurge> <maxUnavailable>" from the Deployment's strategy block
  git show "origin/$1:apps/sample-api/k8s/base/deployment.yaml" 2>/dev/null | awk '
    /^  strategy:/ {in_s=1; next}
    in_s && /^  [^ ]/ {in_s=0}
    in_s && $1 == "type:" {t=$2}
    in_s && $1 == "maxSurge:" {s=$2}
    in_s && $1 == "maxUnavailable:" {u=$2}
    END { if (t != "") print t, (s == "" ? "-" : s), (u == "" ? "-" : u) }'
}

v_rollout_strategy() {
  local rc=0 pair ns branch want got
  for pair in "nexus-dev experiment/dev-state" "nexus-prod main"; do
    read -r ns branch <<<"$pair"
    want=$(git_strategy "$branch")
    got=$(k get deployment sample-api -n "$ns" -o json 2>/dev/null \
      | jq -r '.spec.strategy | select(. != null) | "\(.type) \(.rollingUpdate.maxSurge // "-") \(.rollingUpdate.maxUnavailable // "-")"')
    echo "$ns: Git (origin/$branch) = ${want:-NOT FOUND}; live = ${got:-NOT FOUND}"
    [[ -n $want && $want == "$got" ]] || rc=1
  done
  return $rc
}

# ---------------------------------------------------------------------------
# M16 (m3). K1-K6 (spec §11): each ClusterPolicy exists, is Ready, has failurePolicy Fail and every
# validate rule in Enforce (a policy with no validate rule fails: K1-K6 each have one). Audit-mode
# verifyImages (nexus-verify-images) is not one of the six and is not judged here.
# ---------------------------------------------------------------------------
K_POLICIES=(nexus-autonomy-floor nexus-scale-bounds nexus-l2-approval nexus-killswitch nexus-incident-approval nexus-incident-source)
v_policies_enforce() {
  local rc=0 n pol line
  for n in "${!K_POLICIES[@]}"; do
    pol=${K_POLICIES[$n]}
    if ! line=$(k get clusterpolicy "$pol" -o json 2>/dev/null); then
      echo "K$((n+1)) $pol: NOT FOUND"; rc=1; continue
    fi
    line=$(jq -r '
      ((.spec.validationFailureAction // "Audit")) as $dflt
      | [.spec.rules[]? | select(.validate != null) | (.validate.failureAction // $dflt)] as $acts
      | ((.status.ready // false) or ([.status.conditions[]? | select(.type == "Ready" and .status == "True")] | length > 0)) as $ready
      | "ready=\($ready) failurePolicy=\(.spec.failurePolicy // "-") validateRules=\($acts | length) enforce=\([$acts[] | select(. == "Enforce")] | length) ok=\($ready and (.spec.failurePolicy == "Fail") and ($acts | length > 0) and ($acts | all(. == "Enforce")))"' <<<"$line")
    echo "K$((n+1)) $pol: $line"
    [[ $line == *"ok=true" ]] || rc=1
  done
  return $rc
}

# ---------------------------------------------------------------------------
# M17 (m3). The NetworkPolicies behind N1-N6 (spec §18; platform/network): default-deny in every
# NEXUS namespace plus the allows. Presence only: the N1-N6 probes are scripts/tests/network-n1-n6.sh.
# ---------------------------------------------------------------------------
NETPOLS=(
  "nexus-data default-deny" "nexus-data dependency-db-ingress"
  "nexus-dev default-deny" "nexus-dev sample-api-ingress" "nexus-dev sample-api-egress"
  "nexus-prod default-deny" "nexus-prod sample-api-ingress" "nexus-prod sample-api-egress"
  "nexus-load default-deny" "nexus-load locust-internal"
  "nexus-reasoner default-deny" "nexus-reasoner allow-operator-ingress" "nexus-reasoner allow-dns-and-public-https"
  "nexus-system default-deny" "nexus-system operator-ingress" "nexus-system operator-egress" "nexus-system flight-recorder-db-ingress"
  "nexus-bot default-deny" "nexus-bot bot-egress"
)
v_network_policies() {
  local rc=0 pair ns name missing=() present=0
  for pair in "${NETPOLS[@]}"; do
    read -r ns name <<<"$pair"
    if k get networkpolicy "$name" -n "$ns" >/dev/null 2>&1; then present=$((present+1)); else missing+=("$ns/$name"); fi
  done
  echo "NetworkPolicies present: $present of ${#NETPOLS[@]}"
  if (( ${#missing[@]} )); then echo "missing: ${missing[*]}"; rc=1; fi
  return $rc
}

# ---------------------------------------------------------------------------
# M18 (m3). The Reasoner (spec §16; G9): Deployment nexus-reasoner fully Ready, and GET /healthz
# through the API server's service proxy answers status=ready with corpusHash equal to
# NEXUS_VERIFY_REASONER_INDEX_HASH (a bare 64-hex digest; an optional sha256: prefix is ignored on
# both sides). Same probe as experiments/harness/precheck.py.
#
# The /healthz read does not go through k(): k() adds --request-timeout, which kubectl sends as
# `?timeout=20s`; the service proxy passes the query string to the pod, and the Reasoner matches
# its path exactly (reasoner/nexus_reasoner/service.py do_GET), so it answers 404 (Block 3,
# 2026-11-17). The Reasoner image is frozen, so the probe changes: a fixed `get --raw`, bounded by
# `timeout 45` instead, like the M7 probe.
# ---------------------------------------------------------------------------
REASONER_HEALTHZ=/api/v1/namespaces/nexus-reasoner/services/http:nexus-reasoner:8080/proxy/healthz
v_reasoner() {
  local jf rc=0 want ready doc status got expected
  jf=$(mktemp)
  if ! k get deployment nexus-reasoner -n nexus-reasoner -o json >"$jf" 2>/dev/null; then
    echo "nexus-reasoner/nexus-reasoner: NOT FOUND"; rm -f "$jf"; return 1
  fi
  want=$(jq -r '.spec.replicas // 0' "$jf"); ready=$(jq -r '.status.readyReplicas // 0' "$jf")
  rm -f "$jf"
  echo "nexus-reasoner/nexus-reasoner: readyReplicas=$ready replicas=$want"
  [[ $want =~ ^[0-9]+$ && $ready =~ ^[0-9]+$ ]] && (( want > 0 && ready == want )) || rc=1
  if ! doc=$(timeout 45 kubectl --context default get --raw "$REASONER_HEALTHZ" 2>/dev/null); then
    echo "/healthz: no answer through the service proxy"; return 1
  fi
  status=$(jq -r '.status // "-"' <<<"$doc" 2>/dev/null) || { echo "/healthz: unparsable"; return 1; }
  got=$(jq -r '.corpusHash // "" | sub("^sha256:"; "")' <<<"$doc")
  expected=${NEXUS_VERIFY_REASONER_INDEX_HASH#sha256:}
  echo "/healthz: status=$status corpusHash=${got:0:12}... expected=${expected:0:12}..."
  [[ $status == ready ]] || rc=1
  [[ $got =~ ^[0-9a-f]{64}$ && $got == "$expected" ]] || { echo "corpusHash differs from the expected index hash"; rc=1; }
  return $rc
}

# ---------------------------------------------------------------------------
# M19. The operator's Flight Recorder link (ADR-034): Prometheus nexus_operator_recorder_up,
# queried through the API server's service proxy, must be exactly one series equal to 1. A missing
# series, NaN, 0, an unparsable answer or more than one series fails. Same probe as
# experiments/harness/precheck.py.
# ---------------------------------------------------------------------------
v_recorder_up() {
  local doc n v
  if ! doc=$(k get --raw "/api/v1/namespaces/monitoring/services/http:observability-kube-prometh-prometheus:9090/proxy/api/v1/query?query=nexus_operator_recorder_up" 2>/dev/null); then
    echo "nexus_operator_recorder_up: no answer through the Prometheus service proxy"; return 1
  fi
  n=$(jq -r 'if .status == "success" then (.data.result | length) else "-" end' <<<"$doc" 2>/dev/null) \
    || { echo "nexus_operator_recorder_up: unparsable answer"; return 1; }
  [[ $n == 1 ]] || { echo "nexus_operator_recorder_up: $n series (want exactly 1)"; return 1; }
  v=$(jq -r '.data.result[0].value[1] // "-"' <<<"$doc")
  echo "nexus_operator_recorder_up: value=$v"
  [[ $v == 1 ]]
}

# ---------------------------------------------------------------------------
# I1. Container restart counts, informational (TASKS.md M1-3 commit 4): spots flapping pods
# across a rebuild without turning a transient restart into a failure.
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# M20. The Alertmanager Telegram route (ADR-040 decision 12): the Secret monitoring/alertmanager-telegram
# exists with two keys, and every Alertmanager pod is Ready (the Prometheus Operator mounts that Secret
# as a required volume). The Secret is listed through secret_names only, never read (lib/readonly.sh),
# so the check sees the number of keys, not their names; bootstrap.sh writes exactly token and chat_id.
# ---------------------------------------------------------------------------
AM_TELEGRAM_SECRET=alertmanager-telegram
v_alertmanager_telegram() {
  local rc=0 row data pods
  row=$(secret_names -n monitoring "$AM_TELEGRAM_SECRET" --no-headers 2>/dev/null)
  if [[ -z $row ]]; then
    echo "monitoring/$AM_TELEGRAM_SECRET: NOT FOUND"; rc=1
  else
    data=$(awk '{print $3}' <<<"$row")
    echo "monitoring/$AM_TELEGRAM_SECRET: $data keys (want 2: token, chat_id)"
    [[ $data == 2 ]] || rc=1
  fi
  pods=$(k get pods -n monitoring -l app.kubernetes.io/name=alertmanager -o json 2>/dev/null | jq -r '
    .items[] | "\(.metadata.name) phase=\(.status.phase) ready=\([.status.containerStatuses[]?.ready] | (length > 0 and all))"')
  if [[ -z $pods ]]; then
    echo "Alertmanager pods (app.kubernetes.io/name=alertmanager): NONE"; return 1
  fi
  echo "$pods"
  grep -q 'ready=false' <<<"$pods" && rc=1
  return $rc
}

v_restart_counts() {
  k get pods -A -o json 2>/dev/null | jq -r '
    [.items[] | {pod: "\(.metadata.namespace)/\(.metadata.name)",
                 c: [.status.containerStatuses[]? | {name, restarts: .restartCount}]}] as $pods
    | ($pods[] | "\(.pod): " + ([.c[] | "\(.name)=\(.restarts)"] | join(" "))),
      "\($pods | length) pods; \([$pods[].c[] | select(.restarts > 0)] | length) containers restarted at least once"'
}

# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------
log "# NEXUS — Current State"
log ""
log "Generated $(date -u +%FT%TZ) by \`scripts/verify-state.sh${FLAGS}\`. Never hand-edited (spec §25)."
log ""

echo "verify-state: M1 polls every ${POLL_INTERVAL}s until every Application is stable at the expected commit for ${STABLE_WINDOW}s (bound ${APPS_TIMEOUT}s)"
verify M1 "Applications stable at the expected commits"  v_applications
verify M2 "Exactly one default Grafana datasource"       v_grafana_default
verify M3 "No Loki, Crossplane, or sample-db"            v_no_removed
verify M4 "sample-api digest and /metrics"               v_sample_api
verify M5 "Namespace autonomy levels (ADR-018)"          v_namespace_levels
verify M6 "Pod readiness (Succeeded pods skipped)"       v_pod_readiness
verify M7 "Audit log probe (§14)"                        v_audit_probe
verify M8 "Kill Switch active"                           v_killswitch
verify M9 "Dependency DB pod Ready"                      v_dependency_db
verify M10 "sample-api /items reads the Dependency DB"   v_items
verify M11 "Incident CRD: C1-C4, Prune=false,Delete=false" v_incident_crd
verify M12 "NEXUS Operator Ready on its pinned digest"   v_operator
verify M13 "Flight Recorder DB StatefulSet Ready"        v_fr_db
M14_DESC="Staged RBAC: scale and eviction in nexus-dev only"
[[ $MILESTONE == m3 ]] && M14_DESC="Staged RBAC: scale and eviction in nexus-dev and nexus-prod (K1-guarded)"
verify M14 "$M14_DESC" v_staged_rbac
verify M15 "sample-api rollout strategy equals Git"      v_rollout_strategy
verify M19 "Operator Flight Recorder link up (recorder_up = 1)" v_recorder_up
verify M20 "Alertmanager Telegram Secret (2 keys) and Alertmanager Ready" v_alertmanager_telegram
if [[ $MILESTONE == m3 ]]; then
  verify M16 "K1-K6 present, Ready, failurePolicy Fail, Enforce" v_policies_enforce
  verify M17 "N1-N6 NetworkPolicies present"           v_network_policies
  verify M18 "Reasoner Ready with the expected index hash" v_reasoner
fi
info   I1 "Container restart counts (informational)"   v_restart_counts

log ""
log "## Summary"
log ""
log "$PASS_COUNT passed, $FAIL_COUNT failed."

mkdir -p -- "$(dirname -- "$OUT_PATH")" 2>/dev/null
cp -- "$REPORT" "$OUT_PATH"
rm -f -- "$REPORT"

echo
echo "verify-state: $PASS_COUNT passed, $FAIL_COUNT failed; report written to $OUT_PATH"
(( FAIL_COUNT == 0 )) && exit 0 || exit 1
