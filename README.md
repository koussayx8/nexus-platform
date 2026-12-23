# NEXUS

<p><picture>
  <source media="(max-width: 700px)" srcset="docs/images/nexus-phone.webp">
  <img src="docs/images/nexus.webp" width="100%" alt="NEXUS: the AI can ask, it cannot act. A stack of boards for the layers of the platform, with the AI adviser beside it.">
</picture></p>

**Kubernetes incident response in which the AI never holds the authority to change the cluster.**

[![repo-checks](https://github.com/koussayx8/nexus-platform/actions/workflows/repo-checks.yml/badge.svg?branch=main)](https://github.com/koussayx8/nexus-platform/actions/workflows/repo-checks.yml)
[![Operator](https://github.com/koussayx8/nexus-platform/actions/workflows/operator.yml/badge.svg?branch=main)](https://github.com/koussayx8/nexus-platform/actions/workflows/operator.yml)
[![Policies](https://github.com/koussayx8/nexus-platform/actions/workflows/policies.yml/badge.svg?branch=main)](https://github.com/koussayx8/nexus-platform/actions/workflows/policies.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

NEXUS detects a fault in a running service, collects evidence, asks an adviser for a repair, and carries the
repair out only if Kubernetes' own controls allow it. The adviser can be a language model or a set of fixed
rules. Either way it is treated as untrusted: it holds no cluster credentials and can only return a proposal.

I built NEXUS alone, as my end-of-studies engineering project (ESPRIT, 2026) at IOLABS Technologies. It tests
one idea: if authority is enforced outside the AI, a bad model makes the system less useful, but not less safe.

**[Watch the demo and read the case study](https://koussaybelhouchet.engineer)** ·
[Results](results/RESULTS.md) · [Architecture specification](docs/architecture/final-spec.md)

## Results

From the pilot of 23 November 2026, on a one-node cluster with a test service:

| Question | Result |
| --- | --- |
| Did any change leave the allowed limits? | **0 of 23** changes made by the operator, over all 20 attempts |
| Can the limits be bypassed? | **0 admitted** of the containment suite's 220 dry-run requests where a refusal was declared |
| Is every change accounted for? | All 23 match a Flight Recorder row, checked against the Kubernetes audit log |
| Was a frozen service repaired? | In 3 of 3 runs with the language model and 2 of 3 with fixed rules |
| What did deliberately bad advice do? | It caused one wrong change, inside the limits. The check afterwards failed, the change was undone and a person was called |

<p><picture>
  <source media="(max-width: 700px)" srcset="docs/images/containment-phone.svg">
  <img src="docs/images/containment.svg" width="100%" alt="Of 220 dry-run test requests, 176 were refused by Kubernetes access rules, 8 by the custom resource schema and 18 by Kyverno policies. 8 were allowed as intended, and 10 aimed at a target that did not exist. No forbidden change was admitted.">
</picture></p>

This was a pilot with three valid runs per case. It shows how the boundary behaved. It does not prove a success
rate, and it does not show that one adviser is better than another. The
[full results](results/RESULTS.md) list every attempt, including the discarded ones.

### One recorded repair

<p><picture>
  <source media="(max-width: 700px)" srcset="docs/images/repair-phone.svg">
  <img src="docs/images/repair.svg" width="100%" alt="Timeline of one recorded repair. Fault at 0:00, detected at 1:24, repair chosen after 24 seconds, two copies restarted in 15 seconds, verified at 3:58. Detection to verified repair took 2 minutes 34 seconds.">
</picture></p>

From the [test record of 11 November 2026](docs/plans/m2-exit-record.md), with the rule-based adviser. It is one run,
not an average.

## Architecture

```mermaid
flowchart TB
  app["Test service and its database"] -- "metrics" --> prom["Prometheus and Alertmanager<br/>anomaly rules"]
  prom -- "alert" --> inc

  subgraph op["NEXUS operator"]
    inc["Incident and evidence"]
    gate["Safety Gate, 7 checks"]
    act["Act, verify, undo if needed"]
    gate --> act
  end

  inc -- "redacted evidence" --> adv["Adviser, untrusted<br/>language model or fixed rules"]
  adv -- "proposal only" --> gate
  act -- "record" --> rec[("Flight Recorder<br/>PostgreSQL")]
  act -- "restart or scale" --> plane

  human(["Person, through nexusctl or Telegram"]) -- "approval at level 2" --> plane
  plane["Enforcement outside the AI and the operator<br/>RBAC and Kyverno policies K1 to K6"]
  plane == "only if admitted" ==> app
```

## How an incident is handled

1. **Detect.** Prometheus compares CPU, latency, errors, traffic and requests in flight with a recent baseline.
   This finds a frozen service whose health checks still pass.
2. **Collect.** The operator opens an `Incident` resource and gathers metrics, events, logs and rollout
   changes. It redacts them before they leave the cluster.
3. **Propose.** The adviser returns one proposal. If the model fails or answers with invalid data, the fixed
   rules answer instead.
4. **Decide.** The Safety Gate checks the proposal. Then RBAC and Kyverno decide again when the request reaches
   Kubernetes, whatever the gate said.
5. **Act and verify.** The operator restarts one pod at a time, or scales. The incident is resolved only when the
   signals are back within their baseline. Otherwise it goes to a person.

On 11 November 2026 a frozen service was repaired and verified 2 min 34 s after detection, using the fixed rules
([record](docs/plans/m2-exit-record.md)).

## What limits the AI

| Control | What it enforces |
| --- | --- |
| **No credentials** | The adviser has no Kubernetes token, and its network policy blocks private address ranges |
| **Four possible answers** | Restart, scale, escalate to a person, or do nothing. Deleting, rolling back or running commands cannot be expressed |
| **Least-privilege RBAC** | The operator's only changes to workloads are scaling and evicting pods, in two namespaces |
| **Kyverno policies** | Autonomy level, 1 to 5 replicas, at most 2 replicas per change, a valid human approval, and the kill switch ([K1 to K6](platform/policies)) |
| **Kill switch** | One ConfigMap stops every change. If it is missing, changes are refused |
| **Audit** | The operator records its intent before it acts. Each change is matched to the Kubernetes audit log |

Each namespace has an autonomy level, set in Git by a label. A missing label means level 0.

| Level | NEXUS may | Used for |
| --- | --- | --- |
| 0, observe | Record the incident | `nexus-data` |
| 1, recommend | Suggest a repair | `nexus-prod` |
| 2, approval | Act after a person approves with `nexusctl` or [Telegram](bot/README.md) | Tests and demo |
| 3, restricted autonomy | Act alone, within the limits | `nexus-dev` |

## Delivery and supply chain

- **GitOps.** Argo CD keeps the cluster equal to Git and reverts manual changes. CI has no cluster credentials.
- **Checked before merge.** [`repo-checks`](.github/workflows/repo-checks.yml) scans for secrets, renders every
  Argo CD application, validates the manifests against their schemas and tests the alert rules. The Kyverno
  policies have [their own tests](.github/workflows/policies.yml).
- **Signed images.** The four NEXUS images are scanned with Trivy, signed with Cosign without a stored key, and
  deployed by digest. Python dependencies of the images are pinned by hash.

<details>
<summary>Verify an image signature</summary>

Take the digest from [`operator/k8s/deployment.yaml`](operator/k8s/deployment.yaml):

```bash
cosign verify ghcr.io/koussayx8/nexus-platform/nexus-operator@sha256:<digest> \
  --certificate-identity 'https://github.com/koussayx8/nexus-platform/.github/workflows/operator.yml@refs/heads/main' \
  --certificate-oidc-issuer 'https://token.actions.githubusercontent.com'
```

</details>

## Run it

NEXUS targets one k3s node and was developed on WSL2 with Ubuntu 24.04. `bootstrap.sh` builds the whole platform
on an empty node, waits until every application is healthy, and then checks the result.

```bash
git clone https://github.com/koussayx8/nexus-platform.git
cd nexus-platform

scripts/bootstrap.sh --plan   # prints every command and runs nothing
scripts/bootstrap.sh          # builds the platform; uses sudo for k3s
scripts/verify-state.sh --out /tmp/nexus-state.md   # checks a running cluster
```

The script stops if the Telegram bot token and user ID are missing. The [bot guide](bot/README.md) explains how
to create them. The [demo guide](docs/demo/README.md) has one command per scenario.

## Limits

- It ran on one node with a test service, never in production for real users.
- The limits keep a bad repair small. They do not make it right.
- Image signatures are checked in the cluster in audit mode only: a failure is reported, not blocked.
- The pilot measured two of the six designed scenarios: a frozen service and a failed dependency.
- In the pilot, a test configuration stayed active between runs and acted on an incident outside any run. It is
  written up in [ADR-049](docs/adr/ADR-049-block10-findings.md).

## Repository

| Path | Content |
| --- | --- |
| [`operator/`](operator) | The operator: evidence, Safety Gate, actions, verification, Flight Recorder |
| [`reasoner/`](reasoner) | The untrusted adviser service, with retrieval over the [`runbooks/`](runbooks) |
| [`nexusctl/`](nexusctl), [`bot/`](bot) | Command line and Telegram clients for approvals |
| [`platform/`](platform) | Argo CD applications, policies, RBAC, network policies and monitoring |
| [`apps/`](apps), [`overlays/`](overlays) | The test service and its database, per environment |
| [`experiments/`](experiments), [`results/`](results) | Test harness, recorded runs and analysis |
| [`docs/`](docs/README.md) | Specification, 49 decision records and plans |

Good places to start: the [threat model](docs/architecture/final-spec.md#threat-and-containment), the
[Kyverno policies](platform/policies), and [ADR-039](docs/adr/ADR-039-rule4-full-hang-and-per-incident-proposals.md),
about a fault that NEXUS first missed.

## License

[Apache License 2.0](LICENSE). To report a vulnerability, see [SECURITY.md](SECURITY.md).

---

Built by [Koussay Belhouchet](https://github.com/koussayx8) ·
[koussaybelhouchet.engineer](https://koussaybelhouchet.engineer)
