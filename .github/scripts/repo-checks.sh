#!/usr/bin/env bash
# The required repo check: secrets scan, kustomize and kubeconform, Application
# render, tests.
#
# What:       Runs the numbered steps listed below: GitLeaks, kustomize build of every
#             kustomization, kubeconform, render-apps.sh, promtool, shellcheck,
#             pinned actions, offline tests (jq, verify-state, bump_digest,
#             ignoreDifferences, configmap refs, forward-merge check, ...).
# Called by:  the repo-checks job in .github/workflows/repo-checks.yml
#             (bash .github/scripts/repo-checks.sh "$RANGE").
# Calls:      gitleaks, kustomize, kubeconform, helm, promtool, shellcheck,
#             render-apps.sh, configmap-refs.py, scripts/tests/*.
# Flow:       PR → repo-checks.yml → repo-checks.sh → all pass: green | any fail:
#             red
#
# repo-checks.sh — the required check on every pull request to main and dev (ADR-012).
#
#   1. GitLeaks over the given commit range, and over the committed tree at HEAD.
#      Never the full history: dead credentials stay there by design (ADR-010).
#   2. kustomize build of every kustomization outside parked paths.
#   3. kubeconform -strict on that output, with pinned Kubernetes and CRD schemas.
#   4. Every ArgoCD Application rendered as ArgoCD would (helm template with the value files from
#      Git, kustomize build, directories), checked against its AppProject, then kubeconform -strict.
#   5. Offline fixture tests for scripts/lib/apps-stable.jq (TASKS.md M1-3 commit 1).
#   6. Offline tests for verify-state.sh's /items check (TASKS.md M1-5), isolated from any cluster
#      (KUBECONFIG=/nonexistent, a stub kubectl first on PATH).
#   7. Offline fixture tests for scripts/lib/detection-inputs.jq (M1b-6c; jq only).
#   8. promtool check and unit tests for the PrometheusRules in platform/observability/alerts
#      (TASKS.md M1b-7, ADR-024).
#   9. Removed: the S5 pin guard, after S5 was graded (ADR-025 addendum, 2026-10-16). The number is
#      kept so that references to step 10 stay valid.
#  10. Offline unit tests for the M1b-9 calibration ramp and knee script (experiments/calibration;
#      standard library only, no network, ADR-026).
#
# 11. shellcheck (warning and above) over every tracked *.sh file (TASKS.md Hygiene).
# 13. Every `uses:` in .github/workflows is pinned by a 40-hex commit SHA (TASKS.md Hygiene).
# 12. Offline unit tests for bump_digest.py, the digest-bump pull request's rewriter (standard
#     library only).
#
# 14. The ignoreDifferences boundary check (G4, spec §13, I12) and the offline tests of the
#     boundary check, the audit_id join (G5) and the Alertmanager route (G6).
#
# 15. Every ConfigMap that a rendered Application's workloads reference (volumes, envFrom,
#     valueFrom) is in that Application's render, or allow-listed by name (configmap-refs.py).
# 17. Offline tests for verify-state.sh --milestone m3 (G7: K1-K6, N1-N6, Reasoner), stub kubectl.
# 18. scripts/forward-merge-check.sh on fixture trees: a forward-merge's tree must equal main's.
# 16. The audit policy and rotation in scripts/bootstrap.sh: rule order, operator and approver
#     writes at RequestResponse, every other write at Metadata (audit-policy.sh, ADR-036).
# 19. No rendered Application deploys the all-zero placeholder digest (sha256:0{64}): an image
#     that was never built is wired into ArgoCD only after its digest bump (the Reasoner, Block 3).
# 20. The Alertmanager Telegram Secret: bootstrap.sh's create-or-update step and verify-state.sh's
#     M20, stub kubectl (alertmanager-telegram-secret.sh, ADR-040 decision 12).
#
# Usage: repo-checks.sh "<git log range>"   e.g. "abc123..def456"
# Needs gitleaks, kustomize, kubeconform, helm, yq, promtool, shellcheck, jq, curl and python3 on
# PATH (CI installs pinned, checksummed builds).
set -euo pipefail

RANGE=${1:?usage: repo-checks.sh "<git log range>"}
PARKED_RE='^platform/crossplane/'              # parked (ADR-011): GitLeaks only
K8S_VERSION=1.34.6                             # k3s v1.34.6+k3s1 on the pre-M0 cluster
K8S_SCHEMAS='https://raw.githubusercontent.com/yannh/kubernetes-json-schema/de494cc24a8c0b999c3240319d0dab08626d31da/{{.NormalizedKubernetesVersion}}-standalone{{.StrictSuffix}}/{{.ResourceKind}}{{.KindSuffix}}.json'
CRD_SCHEMAS='https://raw.githubusercontent.com/datreeio/CRDs-catalog/ad3b08c5045129d7bb1eeffd8e61719b2c8dd1e2/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json'

cd "$(git rev-parse --show-toplevel)"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

echo "::group::GitLeaks: commit range ($RANGE)"
gitleaks git --redact --no-banner --log-opts="$RANGE" .
echo "::endgroup::"

echo "::group::GitLeaks: committed tree at $(git rev-parse --short HEAD)"
mkdir "$work/tree"
git archive --format=tar HEAD | tar -x -C "$work/tree"
gitleaks dir --redact --no-banner "$work/tree"
echo "::endgroup::"

echo "::group::kustomize build (parked paths skipped)"
mkdir "$work/out"
mapfile -t dirs < <(git ls-files '*kustomization.yaml' '*kustomization.yml' | xargs -r -n1 dirname | grep -vE "$PARKED_RE" | sort -u)
for d in "${dirs[@]}"; do
  echo "kustomize build $d"
  kustomize build "$d" > "$work/out/${d//\//_}.yaml"
done
echo "built ${#dirs[@]} kustomizations"
echo "::endgroup::"

# CRD objects are skipped here too (no pinned top-level CustomResourceDefinition schema). The
# Incident CRD in platform/crds/ is validated by a real API server instead: incident-crd.sh on the
# envtest harness (M1b-6), run by hand.
echo "::group::kubeconform (Kubernetes $K8S_VERSION, pinned CRD catalog)"
kubeconform -strict -summary -output text \
  -kubernetes-version "$K8S_VERSION" \
  -schema-location "$K8S_SCHEMAS" \
  -schema-location "$CRD_SCHEMAS" \
  -skip CustomResourceDefinition \
  "$work/out"
echo "::endgroup::"

echo "::group::Render every Application and check its AppProject"
bash "$(dirname "$0")/render-apps.sh" "$work/render"
echo "::endgroup::"

echo "::group::No rendered Application deploys a placeholder image digest"
if placeholders=$(grep -nE '@sha256:0{64}' "$work"/render/apps/*.yaml); then
  echo "::error::the all-zero placeholder digest is in a rendered Application (merge its digest bump first):"
  echo "$placeholders"; exit 1
fi
echo "none"
echo "::endgroup::"

echo "::group::Every ConfigMap an Application's workloads reference exists in its render"
bash scripts/tests/configmap-refs.sh
python3 "$(dirname "$0")/configmap-refs.py" "$work/render/meta"
echo "::endgroup::"

# No pinned schema source has a top-level CustomResourceDefinition schema (yannh ships only its
# sub-schemas), so CRD objects are skipped; the custom resources themselves are validated (ADR-012).
echo "::group::kubeconform on rendered Applications (Kubernetes $K8S_VERSION)"
kubeconform -strict -summary -output text \
  -kubernetes-version "$K8S_VERSION" \
  -schema-location "$K8S_SCHEMAS" \
  -schema-location "$CRD_SCHEMAS" \
  -skip CustomResourceDefinition \
  "$work/render/apps"
echo "::endgroup::"

echo "::group::apps-stable.jq fixture tests"
bash scripts/tests/apps-stable.sh
echo "::endgroup::"

echo "::group::verify-state /items tests (offline, stub kubectl)"
KUBECONFIG=/nonexistent bash scripts/tests/verify-items.sh
echo "::endgroup::"

echo "::group::audit policy and rotation written by bootstrap.sh (offline, ADR-036)"
bash scripts/tests/audit-policy.sh
echo "::endgroup::"

echo "::group::verify-state M2 checks (offline, stub kubectl)"
KUBECONFIG=/nonexistent bash scripts/tests/verify-m2.sh
echo "::endgroup::"

echo "::group::verify-state M3 checks (offline, stub kubectl)"
KUBECONFIG=/nonexistent bash scripts/tests/verify-m3.sh
echo "::endgroup::"

echo "::group::Alertmanager Telegram Secret: bootstrap step and verify-state M20 (offline, stub kubectl)"
KUBECONFIG=/nonexistent bash scripts/tests/alertmanager-telegram-secret.sh
echo "::endgroup::"

echo "::group::forward-merge tree check (offline, fixture trees)"
bash scripts/tests/forward-merge-check.sh
echo "::endgroup::"

echo "::group::detection-inputs.jq fixture tests (M1b-6c)"
bash scripts/tests/detection-inputs.sh
echo "::endgroup::"

echo "::group::PrometheusRule check and unit tests (promtool)"
bash scripts/tests/promtool-rules.sh
echo "::endgroup::"

echo "::group::calibration ramp and knee tests (M1b-9, offline)"
python3 -m unittest discover -s experiments/calibration -p 'test_*.py' -v
echo "::endgroup::"

echo "::group::shellcheck (tracked *.sh, warning and above)"
git ls-files -z '*.sh' | xargs -0 shellcheck --severity=warning
echo "::endgroup::"

echo "::group::bump_digest.py tests (offline)"
python3 -m unittest discover -s .github/scripts -p 'test_*.py' -v
echo "::endgroup::"

echo "::group::ignoreDifferences boundary (G4, I12)"
python3 scripts/check-ignore-differences.py
echo "::endgroup::"

echo "::group::boundary, audit_id join and Alertmanager route tests (G4, G5, G6; offline)"
python3 -m unittest discover -s scripts/tests -p 'test_*.py' -v
echo "::endgroup::"

echo "::group::workflow actions pinned by commit SHA"
if unpinned=$(git ls-files '.github/workflows/*.yml' '.github/workflows/*.yaml' \
  | xargs grep -nE '^[[:space:]]*-?[[:space:]]*uses:' | grep -vE 'uses:[[:space:]]*(\./|[^[:space:]@]+@[0-9a-f]{40}([[:space:]]|$))'); then
  echo "::error::actions not pinned by commit SHA:"; echo "$unpinned"; exit 1
fi
echo "all pinned"
echo "::endgroup::"
