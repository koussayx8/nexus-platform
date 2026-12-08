#!/usr/bin/env bash
# Builds the full NEXUS platform on an empty k3s node, step by step (mutation
# script).
#
# What:      Installs k3s and Argo CD at pinned versions, creates the monitoring
#            Secrets, applies the AppProject and the root Application, creates the
#            DB Secrets, the kill switch and the operator config, waits for every
#            Application, then runs verify-state.sh. --plan prints every command and
#            runs nothing.
# Called by: the cluster admin, by hand: scripts/bootstrap.sh [--plan]. Never by an
#            agent.
# Calls:     curl (k3s, Argo CD), sudo steps, kubectl, git show origin/main,
#            scripts/dependency-db-secrets.sh, scripts/flight-recorder-secrets.sh,
#            platform/bootstrap-templates/*, scripts/lib/apps-stable.jq,
#            scripts/verify-state.sh.
# Flow:      admin → bootstrap.sh → k3s → Argo CD → root app → all apps synced →
#            verify-state.sh | fail: fatal, stops at that step
#
# bootstrap.sh — empty k3s to full NEXUS platform (spec §25, ADR-014, ADR-019).
#
# This is a mutation script, categorically different from capture-state.sh/verify-state.sh: it
# does not source scripts/lib/readonly.sh, because almost everything it does is exactly what
# those wrappers exist to forbid. The Cluster Admin runs this directly (rule 6) — it is never
# invoked through an agent's tool.
#
# --plan prints every step's exact command, tagging the ones that need root [SUDO], and
# executes NOTHING: no git fetch, no kubectl call, no curl, no sudo. It is meant to be read
# before the real run. Verified by stubbing every external tool it calls and confirming the
# stub log stays empty (see PR #53's review).
#
# Order (ADR-019):
#   0. merge-order guard (preflight — before touching anything, and re-checked before step e)
#   a. k3s (pinned version, §14 audit policy, audit-log pre-created for group-readable rotation)
#   b. kubeconfig
#   c. monitoring namespace + grafana-admin Secret + alertmanager-telegram Secret
#   d. ArgoCD (pinned version)
#   e. merge-order guard (again), then the AppProject and the root Application
#   f. wait for the platform Application
#   f2. the Dependency DB Secrets (scripts/dependency-db-secrets.sh; ADR-020)
#   f3. the Flight Recorder DB Secrets (scripts/flight-recorder-secrets.sh; ADR-031)
#   g. nexus-killswitch and nexus-operator-config (created directly, never through ArgoCD)
#   h. wait until every Application is Synced, Healthy and at the expected commit in one snapshot,
#      held for 60 s (scripts/lib/apps-stable.jq)
#   i. verify-state.sh
#
# Usage: scripts/bootstrap.sh [--plan]
# Timeout overrides: NEXUS_WAIT_TIMEOUT_DEFAULT (default 600), NEXUS_WAIT_TIMEOUT_OBSERVABILITY
# (default 1200), NEXUS_WAIT_TIMEOUT_DEPENDENCY_DB and NEXUS_WAIT_TIMEOUT_NEXUS (default 900 each),
# or NEXUS_WAIT_TIMEOUT_<NAME> for any specific Application.
# NEXUS_ARGOCD_ROLLOUT_TIMEOUT (default 600) covers each of the three ArgoCD rollout waits.
# Exit codes: 0 success; 1 a step failed or refused to proceed; 2 script/argument error.

# Every real command is checked explicitly and fails through fatal(), which names the step.
# set -e is the backstop for any command that is not (TASKS.md M1-3 commit 2): the ERR trap names
# its line and exits 1. -E carries the trap into functions; bash still skips it inside if/while
# conditions and in any non-final part of a && or || list, so checked failures report only once.
set -Eeuo pipefail

PLAN=0
for a in "$@"; do
  case $a in
    --plan) PLAN=1 ;;
    *) echo "bootstrap: unknown argument $a" >&2; exit 2 ;;
  esac
done

# Resolved from the script's own location, not `git rev-parse` — --plan must call no external
# tool at all, including git, and this script always lives at <repo>/scripts/bootstrap.sh.
REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd) || { echo "bootstrap: cannot resolve the repository root" >&2; exit 2; }
cd "$REPO_ROOT" || exit 2

# ---------------------------------------------------------------------------------------
# Fixed configuration
# ---------------------------------------------------------------------------------------
K3S_VERSION=v1.34.6+k3s1
K3S_INSTALL_URL="https://raw.githubusercontent.com/k3s-io/k3s/v1.34.6%2Bk3s1/install.sh"
ARGOCD_VERSION=v3.3.8
ARGOCD_INSTALL_URL="https://raw.githubusercontent.com/argoproj/argo-cd/v3.3.8/manifests/install.yaml"
AUDIT_DIR=/var/log/nexus-audit
AUDIT_LOG=$AUDIT_DIR/audit.log
AUDIT_POLICY_FILE=/etc/rancher/k3s/audit-policy.yaml
K3S_CONFIG=/etc/rancher/k3s/config.yaml
NEXUS_DIR=$HOME/.nexus
# Confirmed by `helm template observability prometheus-community/kube-prometheus-stack ...`:
# release name "observability" + chart's own "-grafana" suffix (round 4). The chart's grafana.admin
# keys (existingSecret: grafana-admin, userKey: admin-user, passwordKey: admin-password —
# platform/observability/kube-prometheus-stack-values.yaml:78-81) are exactly the keys the Secret
# below is created with.
GRAFANA_DEPLOYMENT=observability-grafana
# The Alertmanager Telegram route (ADR-040 decision 12): the bot's token and the owner's numeric
# Telegram user ID, both written by the owner at a silent prompt (bot/README.md owner steps 3, 6).
# The Prometheus Operator mounts the Secret as a required volume: without it Alertmanager does not start.
TELEGRAM_TOKEN_FILE=$NEXUS_DIR/telegram-bot.token
TELEGRAM_CHAT_ID_FILE=$NEXUS_DIR/telegram-chat-id
EXPECTED_APPS=(root platform kyverno observability sample-api-dev sample-api-prod dependency-db nexus)
REPO_URL=https://github.com/koussayx8/nexus-platform.git
APPS_STABLE_JQ=scripts/lib/apps-stable.jq   # relative to REPO_ROOT, the working directory
STABLE_WINDOW=60                             # seconds of consecutive true snapshots (step h)
POLL_INTERVAL=5
MARKER_PATHS=(
  platform/argocd/root.yaml
  platform/argocd/projects/nexus.yaml
  platform/kyverno/values.yaml
  platform/bootstrap-templates/nexus-killswitch.yaml
)

WAIT_TIMEOUT_DEFAULT=${NEXUS_WAIT_TIMEOUT_DEFAULT:-600}
WAIT_TIMEOUT_OBSERVABILITY=${NEXUS_WAIT_TIMEOUT_OBSERVABILITY:-1200}
# dependency-db, 900 s (ADR-020 addendum, counted from step h start): 160 retry backoff + 600
# rollout (300 startupProbe + 300 pull) + 60 stable = 820, rounded up for rebuild contention.
# No Git-pickup term: bootstrap creates the Applications from an empty repo-server cache. Coupled
# with verify-state.sh's default: changing the startupProbe budget, the pull allowance or the
# reconcile term means re-deriving all four ADR-020 values.
WAIT_TIMEOUT_DEPENDENCY_DB=900
# nexus, 900 s (ADR-025, same derivation as dependency-db): 160 retry backoff (a sync before the
# `platform` Application has created nexus-system) + 600 rollout (360 startupProbe + 240 pull) + 60
# stable = 820, rounded up. Coupled with the operator's startupProbe and the ADR-020 values.
WAIT_TIMEOUT_NEXUS=900
ARGOCD_ROLLOUT_TIMEOUT=${NEXUS_ARGOCD_ROLLOUT_TIMEOUT:-600}
timeout_for_app() {   # timeout_for_app <name> -> echoes the resolved timeout in seconds
  local name=$1
  local var=NEXUS_WAIT_TIMEOUT_${name^^}
  var=${var//-/_}
  if [[ -n ${!var:-} ]]; then echo "${!var}"; return; fi
  case $name in
    observability) echo "$WAIT_TIMEOUT_OBSERVABILITY" ;;
    dependency-db) echo "$WAIT_TIMEOUT_DEPENDENCY_DB" ;;
    nexus) echo "$WAIT_TIMEOUT_NEXUS" ;;
    *) echo "$WAIT_TIMEOUT_DEFAULT" ;;
  esac
}

# ---------------------------------------------------------------------------------------
# Plumbing
# ---------------------------------------------------------------------------------------
# Every step header carries its UTC wall-clock start (TASKS.md M1-3 commit 3), so a rebuild's
# durations can be read from the log alone. Bash's printf %()T builtin, not date: --plan must call
# no external tool.
step() {   # step <label> [SUDO]
  local ts
  TZ=UTC0 printf -v ts '%(%Y-%m-%dT%H:%M:%SZ)T' -1
  if [[ -n ${2:-} ]]; then printf '\n%s [%s] %s\n' "$ts" "$2" "$1"; else printf '\n%s %s\n' "$ts" "$1"; fi
}

fatal() { echo "bootstrap: FATAL — $*" >&2; exit 1; }
trap 'echo "bootstrap: FATAL — unchecked command failed at line $LINENO (exit $?); set -e stopped the run" >&2; exit 1' ERR

# run_cmd <label> [SUDO|""] -- <command...>
# Prints the label and the exact command, then runs it unless --plan is set. Single source of
# truth: what --plan prints is exactly what would run for real, never a separately maintained copy.
# Only for single, non-piped commands — anything with a pipe or shared state is written out by
# hand instead, so the printed text and the executed text can never drift apart.
#
# A failing command is fatal, immediately, named by its label — this function does not merely
# propagate an exit code for some caller to remember to check. `set -e` is only the backstop: its
# semantics are suspended inside any if/while/&&/|| condition, which is exactly where several of
# this script's real command invocations live.
run_cmd() {
  local label=$1 tag=$2
  shift 2
  [[ ${1:-} == -- ]] && shift
  step "$label" "$tag"
  printf '  $ %s\n' "$*"
  (( PLAN )) && return 0
  "$@" || fatal "$label (exit $?)"
}

# ---------------------------------------------------------------------------------------
# 0/e. merge-order guard — run as a preflight before step a, and again right before applying
# the AppProject/root Application (step e), in case time passed between the two.
# ---------------------------------------------------------------------------------------
merge_order_guard() {   # merge_order_guard <context label>
  local context=$1 p
  step "merge-order guard ($context): origin/main must already contain the M0-4/M0-5 convergence, and origin/experiment/dev-state must already contain origin/main"
  printf '  $ git fetch origin main experiment/dev-state\n'
  for p in "${MARKER_PATHS[@]}"; do printf '  $ git cat-file -e origin/main:%s\n' "$p"; done
  printf '  $ git merge-base --is-ancestor origin/main origin/experiment/dev-state\n'
  (( PLAN )) && return 0

  git fetch origin main experiment/dev-state
  for p in "${MARKER_PATHS[@]}"; do
    git cat-file -e "origin/main:$p" 2>/dev/null || fatal "origin/main does not yet contain $p — merge dev into main first"
  done
  git merge-base --is-ancestor origin/main origin/experiment/dev-state \
    || fatal "origin/main is not yet merged into origin/experiment/dev-state"
}

# ---------------------------------------------------------------------------------------
# a. k3s
# ---------------------------------------------------------------------------------------
AUDIT_POLICY_YAML='apiVersion: audit.k8s.io/v1
kind: Policy
omitStages:
  - RequestReceived
rules:
  # Rules are evaluated in order; the first match wins (ADR-036; spec §14, with v1.1 changes).
  # 1. nexus-operator reads of Incidents: not audited. Placed before rule 2, or the operator reconcile
  #    loop would log every Incident at RequestResponse on every list.
  - level: None
    users: ["system:serviceaccount:nexus-system:nexus-operator"]
    verbs: ["get", "list", "watch"]
    resources:
      - group: nexus.io
        resources: ["incidents", "incidents/status"]
  # 2. nexus-operator on the two mutating subresources and the Incident CRD (spec §14 rule 1)
  - level: RequestResponse
    users: ["system:serviceaccount:nexus-system:nexus-operator"]
    resources:
      - group: apps
        resources: ["deployments/scale"]
      - group: ""
        resources: ["pods/eviction"]
      - group: nexus.io
        resources: ["incidents", "incidents/status"]
  # 3. group nexus-approvers on incidents (spec §14 rule 2)
  - level: RequestResponse
    userGroups: ["nexus-approvers"]
    resources:
      - group: nexus.io
        resources: ["incidents"]
  # 4. routine noise, by any identity: lease renewals, and permission checks that change nothing
  - level: None
    verbs: ["update", "patch"]
    resources:
      - group: coordination.k8s.io
        resources: ["leases"]
  - level: None
    verbs: ["create"]
    resources:
      - group: authorization.k8s.io
        resources: ["selfsubjectaccessreviews", "selfsubjectrulesreviews"]
  # 5. any other write by any identity (spec §14 rule 3)
  - level: Metadata
    verbs: ["create", "update", "patch", "delete", "deletecollection"]
  # 6. reads, watches, health checks (spec §14 rule 4)
  - level: None
'

# secrets-encryption: Secrets encrypted at rest from the first server start (ADR-019 addendum).
K3S_CONFIG_YAML="secrets-encryption: true
disable:
  - traefik
  - servicelb
kube-apiserver-arg:
  - audit-policy-file=$AUDIT_POLICY_FILE
  - audit-log-path=$AUDIT_LOG
  - audit-log-maxage=30
  - audit-log-maxbackup=30
  - audit-log-maxsize=100
"

step_a_k3s() {
  step "k3s: refuse to proceed if already installed (ADR-014: uninstall runs before bootstrap)"
  printf '  $ command -v k3s || test -e /etc/systemd/system/k3s.service\n'
  if (( ! PLAN )); then
    if command -v k3s >/dev/null 2>&1 || [[ -e /etc/systemd/system/k3s.service ]]; then
      fatal "k3s is already installed — run the uninstall first"
    fi
  fi

  step "k3s: write the §14 audit policy" SUDO
  printf '  $ sudo install -d -m 0755 %s\n' "$(dirname "$AUDIT_POLICY_FILE")"
  printf '  $ sudo tee %s <<'"'"'YAML'"'"'\n' "$AUDIT_POLICY_FILE"
  printf '%s' "$AUDIT_POLICY_YAML" | sed 's/^/  /'
  printf '  YAML\n'
  if (( ! PLAN )); then
    sudo install -d -m 0755 "$(dirname "$AUDIT_POLICY_FILE")" || fatal "creating $(dirname "$AUDIT_POLICY_FILE") failed"
    printf '%s' "$AUDIT_POLICY_YAML" | sudo tee "$AUDIT_POLICY_FILE" >/dev/null || fatal "writing $AUDIT_POLICY_FILE failed"
  fi

  step "k3s: pre-create the audit log — group-readable mode survives every rotation (ADR-019)" SUDO
  printf '  $ sudo install -d -m 0750 -o root -g adm %s\n' "$AUDIT_DIR"
  printf '  $ sudo install -m 0640 -o root -g adm /dev/null %s\n' "$AUDIT_LOG"
  if (( ! PLAN )); then
    sudo install -d -m 0750 -o root -g adm "$AUDIT_DIR" || fatal "creating $AUDIT_DIR failed"
    sudo install -m 0640 -o root -g adm /dev/null "$AUDIT_LOG" || fatal "pre-creating $AUDIT_LOG failed"
  fi

  step "k3s: write the apiserver config (Secrets encryption, disabled addons, audit flags) to config.yaml, not INSTALL_K3S_EXEC — editable later without reinstalling" SUDO
  printf '  $ sudo install -d -m 0755 %s\n' "$(dirname "$K3S_CONFIG")"
  printf '  $ sudo tee %s <<'"'"'YAML'"'"'\n' "$K3S_CONFIG"
  printf '%s' "$K3S_CONFIG_YAML" | sed 's/^/  /'
  printf '  YAML\n'
  if (( ! PLAN )); then
    sudo install -d -m 0755 "$(dirname "$K3S_CONFIG")" || fatal "creating $(dirname "$K3S_CONFIG") failed"
    printf '%s' "$K3S_CONFIG_YAML" | sudo tee "$K3S_CONFIG" >/dev/null || fatal "writing $K3S_CONFIG failed"
  fi

  step "k3s: optional docker.io mirror auth" SUDO
  if [[ -f $NEXUS_DIR/dockerhub.env ]]; then
    printf '  present -> ~/.nexus/dockerhub.env\n'
    printf '  $ sudo install -d -m 0755 /etc/rancher/k3s\n'
    printf '  $ sudo tee /etc/rancher/k3s/registries.yaml <<YAML   (then chmod 0600)\n'
    printf '  configs:\n    "docker.io":\n      auth:\n        username: $DOCKERHUB_USER\n        password: <REDACTED>\n  YAML\n'
    if (( ! PLAN )); then
      # shellcheck disable=SC1091
      source "$NEXUS_DIR/dockerhub.env"
      : "${DOCKERHUB_USER:?dockerhub.env must set DOCKERHUB_USER}" "${DOCKERHUB_TOKEN:?dockerhub.env must set DOCKERHUB_TOKEN}"
      sudo install -d -m 0755 /etc/rancher/k3s || fatal "creating /etc/rancher/k3s failed"
      umask 077
      printf 'configs:\n  "docker.io":\n    auth:\n      username: %s\n      password: %s\n' \
        "$DOCKERHUB_USER" "$DOCKERHUB_TOKEN" | sudo tee /etc/rancher/k3s/registries.yaml >/dev/null \
        || fatal "writing /etc/rancher/k3s/registries.yaml failed"
      sudo chmod 0600 /etc/rancher/k3s/registries.yaml || fatal "chmod on registries.yaml failed"
    fi
  else
    printf '  (skipped: ~/.nexus/dockerhub.env absent)\n'
  fi

  # Download first, run second — never pipe curl into sh. And never `VAR=... sudo cmd`: sudo does
  # not propagate an env var set that way unless the invoking user's sudoers config explicitly
  # keeps it (INSTALL_K3S_VERSION isn't a standard env_keep entry, so it would be silently dropped
  # and the pin would not actually apply). install.sh is designed to be run as the normal user —
  # it escalates via sudo itself for the specific steps that need root.
  step "k3s: install $K3S_VERSION — download the pinned tag's install.sh, then run it (no pipe into sh)" SUDO
  printf '  $ tmp=$(mktemp)\n'
  printf '  $ curl -fsSL -o "$tmp" %s\n' "$K3S_INSTALL_URL"
  printf '  $ INSTALL_K3S_VERSION=%s sh "$tmp"   # install.sh escalates via sudo itself\n' "$K3S_VERSION"
  printf '  $ k3s --version   # must report %s, or this is fatal\n' "$K3S_VERSION"
  printf '  $ rm -f "$tmp"\n'
  if (( ! PLAN )); then
    local tmp
    tmp=$(mktemp) || fatal "mktemp failed for the install.sh download target"
    trap 'rm -f "$tmp"' RETURN
    curl -fsSL -o "$tmp" "$K3S_INSTALL_URL" || fatal "downloading install.sh from $K3S_INSTALL_URL failed"
    INSTALL_K3S_VERSION="$K3S_VERSION" sh "$tmp" || fatal "k3s install.sh failed"
    k3s --version 2>/dev/null | grep -qF "$K3S_VERSION" \
      || fatal "k3s --version does not report $K3S_VERSION after install"
  fi
}

# ---------------------------------------------------------------------------------------
# b. kubeconfig
# ---------------------------------------------------------------------------------------
step_b_kubeconfig() {
  step "kubeconfig: back up the existing one, if present"
  printf '  $ test -f ~/.kube/config && cp -a ~/.kube/config ~/.kube/config.bak-$(date -u +%%Y%%m%%dT%%H%%M%%SZ)\n'
  if (( ! PLAN )) && [[ -f $HOME/.kube/config ]]; then
    # A failed defensive backup is a warning, not fatal: it doesn't block correctness, and the
    # step immediately after this overwrites the same file anyway.
    cp -a "$HOME/.kube/config" "$HOME/.kube/config.bak-$(date -u +%Y%m%dT%H%M%SZ)" \
      || echo "bootstrap: WARNING — could not back up the existing ~/.kube/config, continuing" >&2
  fi

  run_cmd "kubeconfig: create ~/.kube at 0700 as this user, before the config file is installed into it" "" -- \
    install -d -m 0700 "$HOME/.kube"

  run_cmd "kubeconfig: copy from k3s, owned by this user, mode 0600" SUDO -- \
    sudo install -m 0600 -o "$USER" -g "$(id -gn)" /etc/rancher/k3s/k3s.yaml "$HOME/.kube/config"
}

# ---------------------------------------------------------------------------------------
# c. monitoring namespace and grafana-admin
# ---------------------------------------------------------------------------------------
step_c_monitoring() {
  step "monitoring: create the namespace (idempotent)"
  printf '  $ kubectl get namespace monitoring >/dev/null 2>&1 || kubectl create namespace monitoring\n'
  if (( ! PLAN )); then
    kubectl get namespace monitoring >/dev/null 2>&1 \
      || kubectl create namespace monitoring || fatal "creating namespace monitoring failed"
  fi

  step "grafana-admin: generate-or-reuse ~/.nexus/grafana-admin (0600, no trailing newline, umask 077)"
  printf '  $ install -d -m 0700 %s   # if missing\n' "$NEXUS_DIR"
  printf "  \$ test -f %s/grafana-admin || (umask 077; python3 -c 'import secrets,sys; sys.stdout.write(secrets.token_urlsafe(32))' > %s/grafana-admin)\n" "$NEXUS_DIR" "$NEXUS_DIR"

  local fresh=0
  if (( ! PLAN )); then
    [[ -d $NEXUS_DIR ]] || install -d -m 0700 "$NEXUS_DIR" || fatal "creating $NEXUS_DIR failed"
    if [[ ! -f $NEXUS_DIR/grafana-admin ]]; then
      ( umask 077; python3 -c 'import secrets,sys; sys.stdout.write(secrets.token_urlsafe(32))' > "$NEXUS_DIR/grafana-admin" ) \
        || fatal "generating grafana-admin failed"
      [[ -s $NEXUS_DIR/grafana-admin ]] || fatal "grafana-admin was generated empty"
      fresh=1
    fi
  fi

  step "grafana-admin: create the Secret if absent; delete+recreate only if the value is freshly generated; never kubectl apply"
  printf '  $ kubectl get secret grafana-admin -n monitoring\n'
  printf '  $ # absent -> kubectl create secret generic grafana-admin -n monitoring --from-literal=admin-user=admin --from-file=admin-password=%s/grafana-admin\n' "$NEXUS_DIR"
  printf '  $ # present AND value just (re)generated -> kubectl delete secret grafana-admin -n monitoring --ignore-not-found; then the create above; then kubectl rollout restart deployment/%s -n monitoring\n' "$GRAFANA_DEPLOYMENT"
  printf '  $ # present AND value reused unchanged -> no-op\n'
  if (( ! PLAN )); then
    if kubectl get secret grafana-admin -n monitoring >/dev/null 2>&1; then
      if (( fresh )); then
        kubectl delete secret grafana-admin -n monitoring --ignore-not-found \
          || fatal "deleting the old grafana-admin Secret failed"
        kubectl create secret generic grafana-admin -n monitoring \
          --from-literal=admin-user=admin --from-file=admin-password="$NEXUS_DIR/grafana-admin" \
          || fatal "creating the rotated grafana-admin Secret failed"
        # Grafana's DB here is not persisted (chart default, unoverridden in our values — round 3
        # point 1): a restart alone re-bootstraps the admin user against the new password.
        kubectl rollout restart deployment/"$GRAFANA_DEPLOYMENT" -n monitoring \
          || fatal "restarting $GRAFANA_DEPLOYMENT after rotating grafana-admin failed"
      fi
      # else: reused unchanged, touch nothing
    else
      kubectl create secret generic grafana-admin -n monitoring \
        --from-literal=admin-user=admin --from-file=admin-password="$NEXUS_DIR/grafana-admin" \
        || fatal "creating the grafana-admin Secret failed"
    fi
  fi

  step_c_alertmanager_telegram
}

# owner_file_ok <path>: present, a regular file, not empty, mode 0600 or tighter.
# Reads only the mode and the size, never the content.
owner_file_ok() {
  local file=$1 mode
  [[ -f $file ]] || fatal "$file is missing; the alertmanager-telegram Secret is not created without both files (bot/README.md owner step 6)"
  [[ -s $file ]] || fatal "$file is empty; the alertmanager-telegram Secret is not created without both values"
  mode=$(stat -c %a "$file") || fatal "reading the mode of $file failed"
  (( (8#$mode & 8#077) == 0 )) || fatal "$file has mode $mode; make it 0600 (chmod 600)"
}

# c2. alertmanager-telegram: create or update, from the two owner files, never from argv. The values
# reach kubectl only as file paths; the manifest goes through a pipe, never to the output. Applied
# server-side, so no kubectl.kubernetes.io/last-applied-configuration annotation (which would copy
# both values into the Secret's metadata); --force-conflicts takes over the fields of a Secret made
# by hand with `kubectl create`. Safe to re-run: an unchanged Secret is left unchanged.
step_c_alertmanager_telegram() {
  step "alertmanager-telegram: both owner files must exist (0600, not empty; the chat ID digits only), else stop"
  printf '  $ test -f %s && test -f %s\n' "$TELEGRAM_TOKEN_FILE" "$TELEGRAM_CHAT_ID_FILE"
  if (( ! PLAN )); then
    owner_file_ok "$TELEGRAM_TOKEN_FILE"
    owner_file_ok "$TELEGRAM_CHAT_ID_FILE"
    # Alertmanager trims whitespace and parses an int64 (chat_id_file). Matched in a pipe, never kept.
    tr -d '\r\n' < "$TELEGRAM_CHAT_ID_FILE" | grep -qxE '[1-9][0-9]{0,18}' \
      || fatal "$TELEGRAM_CHAT_ID_FILE is not a numeric Telegram user ID (digits only)"
  fi

  step "alertmanager-telegram: create or update the Secret (keys token, chat_id; ADR-040 decision 12)"
  printf '  $ kubectl create secret generic alertmanager-telegram -n monitoring --from-file=token=%s --from-file=chat_id=%s --dry-run=client -o yaml | kubectl apply --server-side --force-conflicts --field-manager=nexus-bootstrap -f - >/dev/null\n' \
    "$TELEGRAM_TOKEN_FILE" "$TELEGRAM_CHAT_ID_FILE"
  (( PLAN )) && return 0
  kubectl create secret generic alertmanager-telegram -n monitoring \
    --from-file=token="$TELEGRAM_TOKEN_FILE" --from-file=chat_id="$TELEGRAM_CHAT_ID_FILE" \
    --dry-run=client -o yaml \
    | kubectl apply --server-side --force-conflicts --field-manager=nexus-bootstrap -f - >/dev/null \
    || fatal "creating or updating the alertmanager-telegram Secret failed"
  echo "  alertmanager-telegram: applied (keys token, chat_id)"
}

# wait_argocd_rollout <kind/name> <label-selector> <what> — on timeout, dumps pods, describe and
# events to stderr before calling fatal, the same philosophy wait_for_app already uses for
# Applications. A cold multi-image pull (ArgoCD's ~193MB image, contended across 6 pods on first
# pull) can legitimately take several minutes — see ADR-019's account of the timeout this
# replaces.
wait_argocd_rollout() {
  local resource=$1 selector=$2 what=$3
  kubectl -n argocd rollout status "$resource" --timeout="${ARGOCD_ROLLOUT_TIMEOUT}s" && return 0
  echo "bootstrap: $what did not roll out within ${ARGOCD_ROLLOUT_TIMEOUT}s — dumping diagnostics" >&2
  echo "--- kubectl -n argocd get pods -o wide ---" >&2
  kubectl -n argocd get pods -o wide >&2
  echo "--- kubectl -n argocd describe pod -l $selector ---" >&2
  kubectl -n argocd describe pod -l "$selector" >&2
  echo "--- kubectl -n argocd get events --sort-by=.lastTimestamp ---" >&2
  kubectl -n argocd get events --sort-by=.lastTimestamp >&2
  fatal "$what did not roll out within ${ARGOCD_ROLLOUT_TIMEOUT}s"
}

# ---------------------------------------------------------------------------------------
# d. ArgoCD
# ---------------------------------------------------------------------------------------
step_d_argocd() {
  step "ArgoCD: create the namespace (idempotent)"
  printf '  $ kubectl get namespace argocd >/dev/null 2>&1 || kubectl create namespace argocd\n'
  if (( ! PLAN )); then
    kubectl get namespace argocd >/dev/null 2>&1 \
      || kubectl create namespace argocd || fatal "creating namespace argocd failed"
  fi

  run_cmd "ArgoCD: install $ARGOCD_VERSION with server-side apply (its manifest exceeds the client-side annotation limit)" "" -- \
    kubectl apply --server-side --force-conflicts -n argocd -f "$ARGOCD_INSTALL_URL"

  step "ArgoCD: wait for the server, the application controller and the repo server to roll out (timeout ${ARGOCD_ROLLOUT_TIMEOUT}s each; a cold pull of the ~193MB ArgoCD image under contention across 6 pods took ~4-5 minutes on this machine's first run — see ADR-019)"
  printf '  $ kubectl -n argocd rollout status deployment/argocd-server --timeout=%ss\n' "$ARGOCD_ROLLOUT_TIMEOUT"
  printf '  $ kubectl -n argocd rollout status statefulset/argocd-application-controller --timeout=%ss\n' "$ARGOCD_ROLLOUT_TIMEOUT"
  printf '  $ kubectl -n argocd rollout status deployment/argocd-repo-server --timeout=%ss\n' "$ARGOCD_ROLLOUT_TIMEOUT"
  printf '  $ # on timeout for any of the three: kubectl -n argocd get pods -o wide; describe pod -l <component>; get events --sort-by=.lastTimestamp (to stderr), then fatal\n'
  if (( ! PLAN )); then
    wait_argocd_rollout deployment/argocd-server app.kubernetes.io/name=argocd-server argocd-server
    wait_argocd_rollout statefulset/argocd-application-controller app.kubernetes.io/name=argocd-application-controller argocd-application-controller
    wait_argocd_rollout deployment/argocd-repo-server app.kubernetes.io/name=argocd-repo-server argocd-repo-server
  fi

  step "argocd-admin: poll for argocd-initial-admin-secret (timeout 120s), then read it to a temp file and move it into place; a failed or empty read is fatal"
  printf '  $ for up to 120s: kubectl -n argocd get secret argocd-initial-admin-secret\n'
  printf '  $ umask 077; kubectl -n argocd get secret argocd-initial-admin-secret -o go-template=... > %s/.argocd-admin.tmp; test -s <tmp> || FATAL; mv <tmp> %s/argocd-admin; chmod 0600\n' "$NEXUS_DIR" "$NEXUS_DIR"
  if (( ! PLAN )); then
    local waited=0
    while (( waited < 120 )); do
      kubectl -n argocd get secret argocd-initial-admin-secret >/dev/null 2>&1 && break
      sleep 5; waited=$((waited + 5))
    done
    (( waited >= 120 )) && fatal "argocd-initial-admin-secret did not appear within 120s"

    [[ -d $NEXUS_DIR ]] || install -d -m 0700 "$NEXUS_DIR" || fatal "creating $NEXUS_DIR failed"
    local tmp
    tmp="$NEXUS_DIR/.argocd-admin.tmp.$$"
    trap 'rm -f "$tmp"' EXIT
    ( umask 077
      kubectl -n argocd get secret argocd-initial-admin-secret \
        -o go-template='{{.data.password | base64decode}}' > "$tmp" ) \
      || fatal "could not read a fresh ArgoCD admin password from argocd-initial-admin-secret"
    if [[ ! -s $tmp ]]; then
      fatal "could not read a fresh ArgoCD admin password from argocd-initial-admin-secret"
    fi
    mv "$tmp" "$NEXUS_DIR/argocd-admin" || fatal "moving the ArgoCD admin password into place failed"
    chmod 0600 "$NEXUS_DIR/argocd-admin" || fatal "chmod on ~/.nexus/argocd-admin failed"
    trap - EXIT
  fi
}

# ---------------------------------------------------------------------------------------
# e. the AppProject and the root Application (merge-order guard re-checked first)
# ---------------------------------------------------------------------------------------
step_e_root_application() {
  merge_order_guard "before applying the AppProject/root Application"

  step "root Application: apply the AppProject, then root.yaml, both read from origin/main"
  printf '  $ git show origin/main:platform/argocd/projects/nexus.yaml | kubectl apply --server-side -f -\n'
  printf '  $ git show origin/main:platform/argocd/root.yaml           | kubectl apply --server-side -f -\n'
  (( PLAN )) && return 0

  git show origin/main:platform/argocd/projects/nexus.yaml | kubectl apply --server-side -f - \
    || fatal "applying the AppProject from origin/main failed"
  git show origin/main:platform/argocd/root.yaml | kubectl apply --server-side -f - \
    || fatal "applying root.yaml from origin/main failed"
}

# ---------------------------------------------------------------------------------------
# f. wait for the platform Application (owns nexus-system, needed before step g)
# ---------------------------------------------------------------------------------------
wait_for_app() {   # wait_for_app <name> <timeout-seconds>
  local name=$1 timeout=$2 waited=0 sync='' health=''
  while (( waited < timeout )); do
    sync=$(kubectl get "applications.argoproj.io/$name" -n argocd -o jsonpath='{.status.sync.status}' 2>/dev/null)
    health=$(kubectl get "applications.argoproj.io/$name" -n argocd -o jsonpath='{.status.health.status}' 2>/dev/null)
    [[ $sync == Synced && $health == Healthy ]] && return 0
    sleep 5; waited=$((waited + 5))
  done
  echo "bootstrap: $name did not reach Synced/Healthy within ${timeout}s — last status: sync=${sync:-<none>} health=${health:-<none>}" >&2
  echo "bootstrap: $name .status.conditions:" >&2
  kubectl get "applications.argoproj.io/$name" -n argocd -o jsonpath='{.status.conditions}' 2>&1 >&2
  echo >&2
  return 1
}

step_f_wait_platform() {
  local t
  t=$(timeout_for_app platform)
  step "wait for the platform Application to be Synced/Healthy (timeout ${t}s) — it owns nexus-system, needed before the Kill Switch ConfigMaps can be created"
  printf '  $ kubectl get application platform -n argocd -o jsonpath=... (polled every 5s, %ss timeout)\n' "$t"
  (( PLAN )) && return 0
  wait_for_app platform "$t" || fatal "platform Application did not reach Synced/Healthy within ${t}s"
}

# ---------------------------------------------------------------------------------------
# f2. the Dependency DB Secrets — after step f, because the platform Application owns nexus-data
# and nexus-prod; the script itself waits for nexus-dev (created by sample-api-dev). It prints
# only Secret names, "exists" or "created" each, never a value.
# ---------------------------------------------------------------------------------------
step_f2_dependency_db_secrets() {
  run_cmd "dependency-db Secrets: generate-or-reuse ~/.nexus/dependency-db-*, then create the three Secrets if absent (ADR-020)" "" -- \
    ./scripts/dependency-db-secrets.sh
}

# ---------------------------------------------------------------------------------------
# f3. the Flight Recorder DB Secrets — nexus-system comes from the platform Application (step f),
# monitoring from step c. Names only in the output, never a value (ADR-031).
# ---------------------------------------------------------------------------------------
step_f3_flight_recorder_secrets() {
  run_cmd "flight-recorder Secrets: generate-or-reuse ~/.nexus/flight-recorder-*, then create the three Secrets if absent (ADR-031)" "" -- \
    ./scripts/flight-recorder-secrets.sh
}

# ---------------------------------------------------------------------------------------
# g. nexus-killswitch and nexus-operator-config (create-only, direct, never through ArgoCD)
# ---------------------------------------------------------------------------------------
step_g_killswitch() {
  local name
  for name in nexus-killswitch nexus-operator-config; do
    step "$name: create only if absent, read from origin/main (excluded from ArgoCD — spec line 924)"
    printf '  $ kubectl get configmap %s -n nexus-system || git show origin/main:platform/bootstrap-templates/%s.yaml | kubectl create -f -\n' "$name" "$name"
    (( PLAN )) && continue
    if ! kubectl get configmap "$name" -n nexus-system >/dev/null 2>&1; then
      git show "origin/main:platform/bootstrap-templates/$name.yaml" | kubectl create -f - \
        || fatal "creating ConfigMap $name failed"
    fi
  done
}

# ---------------------------------------------------------------------------------------
# h. every Application stable at the expected commit, simultaneously, for STABLE_WINDOW seconds
# ---------------------------------------------------------------------------------------
# One snapshot per poll, judged by the shared predicate scripts/lib/apps-stable.jq (TASKS.md M1-3
# commit 1): Synced and Healthy alone would pass on the pre-merge state, and checking each app once,
# in sequence, let `root` pass early and drift back to OutOfSync unnoticed (the M0-5 rebuild).
# The expected commits are origin/main and origin/experiment/dev-state as fetched by the
# merge-order guard. Read-only: no refresh annotation, only ArgoCD's own reconcile.
#
# Bounds: each Application must first be seen stable within its own timeout (timeout_for_app); the
# whole step ends at the largest per-app timeout plus STABLE_WINDOW. Any false snapshot resets the
# streak; the step passes only after STABLE_WINDOW seconds of consecutive true snapshots.
step_h_wait_all() {
  local name t max_t=0
  for name in "${EXPECTED_APPS[@]}"; do
    t=$(timeout_for_app "$name")
    if (( t > max_t )); then max_t=$t; fi
  done
  step "wait until every Application is Synced, Healthy and at the expected commit in one snapshot, held for ${STABLE_WINDOW}s (per-app timeouts; step bound $((max_t + STABLE_WINDOW))s)"
  printf '  $ main=$(git rev-parse origin/main); devstate=$(git rev-parse origin/experiment/dev-state)\n'
  printf '  $ every %ss: kubectl get applications.argoproj.io -n argocd -o json | jq -f %s --arg names "%s" --arg repo %s --arg main "$main" --arg devstate "$devstate" --arg detail 1\n' \
    "$POLL_INTERVAL" "$APPS_STABLE_JQ" "${EXPECTED_APPS[*]}" "$REPO_URL"
  for name in "${EXPECTED_APPS[@]}"; do
    printf '  #   %s: first seen stable within %ss\n' "$name" "$(timeout_for_app "$name")"
  done
  (( PLAN )) && return 0

  local main devstate
  main=$(git rev-parse origin/main) || fatal "resolving origin/main failed"
  devstate=$(git rev-parse origin/experiment/dev-state) || fatal "resolving origin/experiment/dev-state failed"

  local start elapsed snap detail stable streak_start=-1 ok
  local -A seen=()
  start=$SECONDS
  while :; do
    snap=$(kubectl get applications.argoproj.io -n argocd -o json 2>/dev/null) || snap='{"items":[]}'
    detail=$(printf '%s' "$snap" | jq -c -f "$APPS_STABLE_JQ" --arg names "${EXPECTED_APPS[*]}" \
      --arg repo "$REPO_URL" --arg main "$main" --arg devstate "$devstate" --arg detail 1) \
      || fatal "evaluating $APPS_STABLE_JQ failed"
    stable=$(jq -r '.stable' <<<"$detail")
    elapsed=$((SECONDS - start))
    for name in "${EXPECTED_APPS[@]}"; do
      ok=$(jq -r --arg n "$name" '.apps[] | select(.name == $n) | .ok' <<<"$detail")
      [[ $ok == true ]] && seen[$name]=1
      if [[ -z ${seen[$name]:-} ]] && (( elapsed >= $(timeout_for_app "$name") )); then
        echo "bootstrap: last snapshot of $name: $(jq -c --arg n "$name" '.apps[] | select(.name == $n)' <<<"$detail")" >&2
        fatal "Application $name was not Synced/Healthy at its expected commit within $(timeout_for_app "$name")s"
      fi
    done
    if [[ $stable == true ]]; then
      if (( streak_start < 0 )); then streak_start=$elapsed; fi
      if (( elapsed - streak_start >= STABLE_WINDOW )); then
        printf '  every Application stable at the expected commit for %ss (after %ss)\n' "$STABLE_WINDOW" "$elapsed"
        return 0
      fi
    else
      streak_start=-1
    fi
    if (( elapsed >= max_t + STABLE_WINDOW )); then
      echo "bootstrap: last snapshot: $(jq -c '.apps[] | {name, sync, health, expected, observed, ok}' <<<"$detail" | tr '\n' ' ')" >&2
      fatal "the Applications were not stable together for ${STABLE_WINDOW}s within $((max_t + STABLE_WINDOW))s"
    fi
    sleep "$POLL_INTERVAL"
  done
}

# ---------------------------------------------------------------------------------------
# i. verify-state.sh
# ---------------------------------------------------------------------------------------
step_i_verify() {
  run_cmd "run verify-state.sh (writes docs/CURRENT_STATE.md, non-zero exit on any failure)" "" -- \
    ./scripts/verify-state.sh
}

# ---------------------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------------------
if (( PLAN )); then
  echo "bootstrap.sh --plan — printing every step; nothing below is executed."
fi

merge_order_guard "preflight, before touching anything"
step_a_k3s
step_b_kubeconfig
step_c_monitoring
step_d_argocd
step_e_root_application
step_f_wait_platform
step_f2_dependency_db_secrets
step_f3_flight_recorder_secrets
step_g_killswitch
step_h_wait_all
step_i_verify

echo
echo "bootstrap: done"
