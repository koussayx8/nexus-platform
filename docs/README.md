# NEXUS documentation

Start with the [project README](../README.md). This page indexes everything under `docs/` and says
which documents are authoritative and which are historical.

## Authoritative

| Document | What it is |
| --- | --- |
| [`architecture/final-spec.md`](architecture/final-spec.md) | The architecture specification, version 1.1, frozen ([ADR-048](adr/ADR-048-spec-v1.1.md)). It changes only through an ADR and a version bump. Start with §1 (the hypothesis), §10 (trust and security) and §12 (autonomy model). |
| [`adr/`](adr/) | One Architecture Decision Record per decision. The [table below](#architecture-decisions) lists them, with notes on which ones later records supersede in part. |
| [`CURRENT_STATE.md`](CURRENT_STATE.md) | Observed cluster and repository state, **generated** by `scripts/verify-state.sh` and never edited by hand. |
| [`../TASKS.md`](../TASKS.md) | The current milestone, its phases and gates, and the "Later" list of out-of-scope findings. |
| [`../CHANGELOG.md`](../CHANGELOG.md) | Release notes, one section per tag. |

## Architecture decisions

Early records describe tools that were later removed from the architecture. Where the notes name a later
record, that one governs.

| ADR | Decision | Notes |
| --- | --- | --- |
| [001](adr/ADR-001-kyverno-over-opa.md) | Kyverno over OPA Gatekeeper | |
| [002](adr/ADR-002-ci-pipeline-design.md) | CI pipeline design | |
| [003](adr/ADR-003-autonomy-ladder.md) | Autonomy ladder | Five levels as first written; the specification uses four (L0–L3), see 018 |
| [004](adr/ADR-004-gitops-strategy.md) | GitOps strategy | |
| [005](adr/ADR-005-idp-design.md) | Internal developer platform design | Backstage is frozen |
| [006](adr/ADR-006-crossplane-design.md) | Crossplane design | Parked, see 011 |
| [007](adr/ADR-007-observability-stack.md) | Observability stack | Loki removed, see 016 |
| [008](adr/ADR-008-k3s-over-kind.md) | k3s over kind | |
| [009](adr/ADR-009-incident-flight-recorder.md) | Incident flight recorder | |
| [010](adr/ADR-010-m0-triage-and-secret-files.md) | M0 triage and secret-bearing files | |
| [011](adr/ADR-011-repository-cleanup.md) | Repository cleanup | Lists every archived and parked path |
| [012](adr/ADR-012-required-checks.md) | One unfiltered required check | |
| [013](adr/ADR-013-experiment-branch.md) | `experiment/dev-state` is never force-pushed | |
| [014](adr/ADR-014-converge-in-git-then-rebuild.md) | Converge in Git, then rebuild | |
| [015](adr/ADR-015-kyverno-application.md) | Kyverno as an Application | |
| [016](adr/ADR-016-observability-application.md) | The observability Application | |
| [017](adr/ADR-017-sample-api-overlays-and-image-pin.md) | sample-api overlays and the pinned, verified image | Records the signing identity |
| [018](adr/ADR-018-autonomy-levels.md) | Autonomy levels are namespace labels declared in Git | |
| [019](adr/ADR-019-bootstrap-and-audit-policy.md) | Bootstrap order and the audit policy | |
| [020](adr/ADR-020-dependency-db.md) | The Dependency DB, `/items` and S5 | |
| [021](adr/ADR-021-agent-guard-model.md) | Development workflow guardrails | |
| [022](adr/ADR-022-fault-hooks-and-deadlock-observability.md) | Fault hooks and observability under a deadlock | |
| [023](adr/ADR-023-incident-crd-and-kopf-persistence.md) | The Incident CRD and Kopf's status-only persistence | |
| [024](adr/ADR-024-detection-rules.md) | Detection rules: lagged-baseline Z-scores | |
| [025](adr/ADR-025-operator-skeleton.md) | The operator skeleton | |
| [026](adr/ADR-026-load-baseline.md) | The Locust load baseline and the R1 calibration | |
| [027](adr/ADR-027-sample-api-cpu-limit.md) | sample-api's CPU limit is one core | |
| [028](adr/ADR-028-dependency-db-cpu-limit.md) | The Dependency DB's CPU limit follows ADR-027's principle | |
| [029](adr/ADR-029-m2-working-agreement.md) | The M2 working agreement | Deferred in part, see its addendum |
| [030](adr/ADR-030-cloud-hosting.md) | Cloud hosting | Not built: every measurement ran on WSL2 |
| [031](adr/ADR-031-flight-recorder-db.md) | The Flight Recorder database and its writer | |
| [032](adr/ADR-032-operator-rbac-staging.md) | Staged RBAC for the operator | `nexus-prod` grants followed with 033 |
| [033](adr/ADR-033-m3-policies-network-and-nexusctl.md) | Kyverno policies, NetworkPolicies and `nexusctl` | |
| [034](adr/ADR-034-evidence-diagnosing-recorder-wiring-and-metrics.md) | Evidence collection, diagnosis and operator metrics | |
| [035](adr/ADR-035-operator-reasoner-client.md) | The operator's Reasoner client | |
| [036](adr/ADR-036-audit-policy-noise-and-retention.md) | Audit policy: noise and retention | |
| [037](adr/ADR-037-c6-deferred.md) | The K8sGPT comparison is deferred | |
| [038](adr/ADR-038-operator-l2-states.md) | Approval states at level 2 | |
| [039](adr/ADR-039-rule4-full-hang-and-per-incident-proposals.md) | Detecting a full hang; proposals keyed per incident | |
| [040](adr/ADR-040-telegram-approval-bot.md) | The Telegram approval bot | |
| [041](adr/ADR-041-c8-revert-pr-from-fork.md) | The revert pull request, opened from a fork | |
| [042](adr/ADR-042-prompt-v2-log-excerpt.md) | A log excerpt per pod in the prompt | See 045 |
| [043](adr/ADR-043-retrieval-decision-expansion.md) | Retrieval adds the decision part of the top runbooks | |
| [044](adr/ADR-044-evidence-v1.2-and-escalation-suggestion.md) | More evidence, and a suggestion with each escalation | |
| [045](adr/ADR-045-prompt-v3-budget-references-nim.md) | Prompt budget and the choice of models | |
| [046](adr/ADR-046-d23-runbook-polish-recheck.md) | Runbook wording: the retrieval re-check | |
| [047](adr/ADR-047-block9-runner-rules.md) | Rules of the experiment runner | |
| [048](adr/ADR-048-spec-v1.1.md) | Specification version 1.1 | |
| [049](adr/ADR-049-block10-findings.md) | Findings from the pilot | |

## Reading order

| If you want to… | Read |
| --- | --- |
| Understand the idea | README → spec §1 → spec §10 |
| See how an incident is handled | spec §6 (lifecycle), §7 (state machine), §9 (Action Catalogue), §12 (autonomy levels) |
| See how detection works | [ADR-024](adr/ADR-024-detection-rules.md), spec §3 |
| See how the cluster is built and checked | [ADR-014](adr/ADR-014-converge-in-git-then-rebuild.md), [ADR-019](adr/ADR-019-bootstrap-and-audit-policy.md), `scripts/bootstrap.sh`, `scripts/verify-state.sh` |
| See how the operator works | [ADR-023](adr/ADR-023-incident-crd-and-kopf-persistence.md), [ADR-025](adr/ADR-025-operator-skeleton.md) |
| Check the supply chain | [ADR-017](adr/ADR-017-sample-api-overlays-and-image-pin.md), [ADR-012](adr/ADR-012-required-checks.md), the README's section on delivery and supply chain |
| Know what was measured | [`results/RESULTS.md`](../results/RESULTS.md), then [ADR-049](adr/ADR-049-block10-findings.md) |

## Plans and records

| Document | What it is |
| --- | --- |
| [`plans/m1-plan.md`](plans/m1-plan.md) | The approved M1 plan, frozen at approval. Current state lives in `TASKS.md` and ADR-020. |
| [`gitops-validation-log.md`](gitops-validation-log.md) | Early GitOps validation (May 2026): sync from Git and self-heal. Written before the M0 rebuild, so resource names differ from today's. |
| [`screenshots/`](screenshots/) | Screenshots from that early validation. |

## Historical

These predate the frozen specification. Where they conflict with it, the specification governs. They
mention tools that are no longer part of the architecture.

| Document | What it is |
| --- | --- |
| [`NEXUS_STATUS.md`](NEXUS_STATUS.md) | Weekly status notes from the first four weeks. |
| [`CUT_LIST.md`](CUT_LIST.md) | The original scope contract (keep / cut / defer). |
| [`CONTRIBUTION.md`](CONTRIBUTION.md) | The original research-contribution statement. The current contribution is stated in spec §1. |

## Conventions

- **Specification, ADRs, `CURRENT_STATE.md`** — the specification is frozen; every later decision gets an
  ADR; `CURRENT_STATE.md` is regenerated, not edited.
- **Branches** — work goes to `dev` by pull request; `main` is promoted from `dev` by a gate pull request.
  Both are protected by the required `repo-checks` check ([ADR-012](adr/ADR-012-required-checks.md)).
- **Commits** — conventional (`type(scope): summary`), one concern per commit.
