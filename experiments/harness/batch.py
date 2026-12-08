"""Unattended batch driver for the M4 runs (re-plan "Unattended runs"; spec §20, §25). Stdlib only.

What:       Runs a queue of experiment cells (arm x scenario x repeats) without a
            human: pre-checks, reset, inject, wait for the Incident, settle, and
            record each run in a state directory. Stops and halts the queue on any
            guard failure; dry run unless --execute.
Called by:  the owner, by hand: python3 -m experiments.harness.batch init / status /
            clear-halt / run. Also imported by scripts/export-results.py,
            experiments/analysis/results.py and sample_data.py, and
            results/audit/reconcile-all-attempts.py (queue reading).
Calls:      runner.py (Runner: reset, inject), precheck.py, arms.py, kubectl, psql
            in the Flight Recorder pod (read only), the Locust HTTP API.
Flow:       owner → batch.py → precheck.py → runner.py inject → Incident ends →
            run record | fail: halt (owner runs clear-halt)

  python3 -m experiments.harness.batch init   --state DIR --approval-ref REF --cells FILE [--max-pause-gap S]
  python3 -m experiments.harness.batch status --state DIR
  python3 -m experiments.harness.batch clear-halt --state DIR      (the owner's acknowledgement)
  python3 -m experiments.harness.batch run    --state DIR --approval-ref REF --context C \\
          --locust URL --git-dir DIR [--execute]    (from the repository root)

What it adds to runner.py (which plans and executes single operations):

* A queue on disk: DIR/queue.json, rewritten atomically (temp file, fsync, rename) after every
  state change, so a kill at any point leaves the previous or the next state, never half of one.
* Tiers. Each cell carries its tier, valid-run target and attempt cap from the cells file; G16 sets
  them (Tier 1 = 5 valid runs), there are no defaults. Tier 1 runs before Tier 2; inside a tier the
  open cell with the fewest valid runs goes next (ties: declaration order), so stopping at any point
  leaves equal repetitions everywhere (within one run per tier). A cell stops at its target (done) or
  its cap (exhausted, reported); every attempt counts, valid, void or discarded.
* Resume after a reboot: `run` starts by recovering. A run still `running` in the file was cut off:
  it is voided (`boot_id_changed` when the boot_id differs from the one it started under, else
  `interrupted`) and its cell requeues it. A systemd unit (systemd/nexus-batch.service) starts `run`
  again at logon; installing it is the owner's step.
* The timed-run rule (ADR-026/028): boot_id and the pause gap (realtime delta minus monotonic delta)
  are read at the start of every run and checked between its steps and at its end; a change voids
  the run, whatever else it measured, and the cell requeues it.
* Pre-checks (precheck.py): the Prometheus clean-baseline check on baseline_stddev15m, the node-load
  check, and no non-terminal Incident, all inside the 20 min cap. The window records the alerts and
  Incidents that fired with nothing injected, in the run record (`no_fault`). Incidents are never
  deleted: one still open at the cap stops the batch (`halt`, reason recorded) until `clear-halt`.
* Locust and the reset. A reset touches Locust only when it has to: a load scenario (S2, S4, S6)
  changed the load since the last reset that restored it, or Locust itself is not `running` with the
  baseline users (or does not answer). After S1, S3 or S5 with Locust at the baseline it is left
  running, with no stop and no new swarm, so the 15 min baseline is not disturbed. The decision and
  its reason are on the run record (`locust_reset`). A reset that touches Locust stops it (GET /stop)
  and, with precheck.locust `spawn_rate` and `classes`, starts the exact baseline swarm again (POST
  /swarm: users, spawn rate, classes); the stop first, because a /swarm on a running swarm keeps the
  old classes (ADR-027). Without them it can only stop Locust.
* Locust recovery (needs `spawn_rate` and `classes`): the driver waits for the ramp, and when Locust
  itself is then not running the baseline, or when the pre-check loop later fails on Locust, it
  POSTs the baseline again, waits recovery_wait_s (default cap_s) and re-runs every pre-check; at
  most recovery_attempts (default 2) in a row (a run that counts resets the count), each logged and
  kept on the run record (`locust_recovery`). Past the cap the batch halts
  (`locust_recovery_cap_reached`).
* End-of-run Locust check: before a run counts, Locust's own state and user count are read again; a
  Locust that is not `running` with the baseline users (S2/S4/S6: the cell's users), or that does not
  answer, voids the run (`locust_end_check`) and the cell requeues it. The server-side request rate
  is NOT part of this check: a service that still does not answer after a remediation that failed
  (or that verified wrongly) has a rate near zero, and voiding on it would keep only the runs whose
  remediation worked. The rate of every configured namespace is read at the same moment and kept on
  the run record (`rate_end`), for the analysis; it decides nothing.
* A load cell (S2, S4, S6) carries `users` and `spawn_rate`; both go to Locust's /swarm, and a
  refused swarm (success false) is a runner error, not a run to wait for.
* The operator's advisoryChecks and breakerEpoch are written at every reset (plan_operator_config);
  "off" only for a phase D cell.
* The cell's reasoner arm is written with them (operator_reasoner): reasonerEndpoint, reasonerMode,
  reasonerModel and reasonerEffort, all four at every reset, so the operator restarts into the cell's
  arm. R1 is the operator's own Rules Engine: the endpoint is written empty. A cell whose `reasoner`
  is not an arm of arms.py is refused at `init`. At the end of the run the Incident's
  status.reasoner is compared with the arm (arm_mismatch); a contradiction discards the run
  (`arm_mismatch`) and halts the batch, because the next run would be wrong the same way.
* fallbackUsed (spec §17) is on every run record.
* The run's Incident (run_incident): of the Incidents created after the snapshot taken just before
  the injection, the first created whose target is the injected namespace, that is not a smoke
  Incident, and whose alert started (spec.detectedAt) at or after the injection. Only that Incident
  ends the run. Every other Incident created during the run, in any namespace, is kept on the run
  record (`other_incidents`) and decides nothing. The alert's name is not part of the match: one
  open Incident absorbs every alert on its target (poller.py), so the name is the first alert's.
* When a run ends, and what it counts as. The run's Incident reached a terminal phase: a valid
  run with that phase, whatever it is. The wait (wait_s after the injection) ran out with the
  run's Incident still open: a valid run with `terminal` null and `timed_out` true, a remediation
  that did not finish, never a discard. The wait ran out with no Incident of the run's own:
  discarded (`no_incident`), since nothing tells a fault that was not detected from one that did
  not go in.
* The settle before the next reset (protocol #234 §5, 2026-11-21, as trials-2026-11-21/chain.sh
  did). A reset during verification restarts the pods and fails it (#302), so after the measurement
  above, and before any run that injected returns (valid, void or discarded), every Incident created
  since the injection snapshot on the run's target (the counted one and every later one) must be
  terminal, with the set and its phases unchanged, for SETTLE_S (60 s). The measurement is not
  changed by it: an Incident still open at wait_s stays `timed_out`, and its later phase is on the
  record (`settle`). At SETTLE_CAP_S (1,800 s) after the injection the run is void
  (`incidents_not_terminal_at_settle_cap`) and the batch halts, so no reset follows it blindly: the
  owner checks the Incidents and resets by hand.
* C8 is refused (`init`, and `run` for a queue made before): a cell with `C8` as a segment of its id
  or as its `phase` or `config`. A C8 run is not reset at Escalated (ADR-041 limit 7): the owner's
  merge of the revert pull request is the fix, and the batch's next reset would come first. C8 runs
  are attended, outside the batch.
* The frozen values are on every run record, discarded or not (`frozen`, m4-protocol §1, E8): the
  operator and Reasoner image digests from their Deployments, and the score floor, prompt version and
  index hash the Reasoner's /healthz serves, read after the pre-checks. What cannot be read is null.
* The injection time is on every run record that injected (`injection_at`, null before that): the
  wall clock read just before the first injection step, the "injection start" of spec §21. S3 is a
  push, and its fault starts when Argo CD applies the pushed revision, so for S3 `injection_at` is
  Argo CD's own `deployedAt` for that revision (`injection_pushed_at` keeps the push); a revision
  that Argo CD has not applied within the run's wait discards the run (`injection_not_applied`).
* The S6 void rule (pre-registered on #285, experiments/ground-truth.json scenarios.S6.void_if):
  an S6 run whose run's Incident (the counted one, above) has an evidence bundle with
  metrics.zscores.latencyP95 > 3 is void (`s6_latency_p95_z_above_3`) and the cell requeues it.
  status.evidence does not carry the Z-scores, so the bundle is read from the Flight Recorder by
  status.evidence.bundleHash (read-only: psql as nexus_reader in flight-recorder-db-0, as
  scripts/fr-export.sh does). A Z that cannot be read (no bundleHash, no row, null, not a number,
  the read fails) is never taken as valid: the run is void (`s6_latency_p95_z_unknown`). What was
  read is on the run record (`s6_void_check`). Other scenarios are never read or voided by it.
* The host-disturbance void rule (owner, 2026-11-22): a nexus-dev run is void (`host_disturbance`)
  when any NEXUS alert on nexus-prod, which no measured cell injects, was FIRING at any time
  between injection_at and the end of the measurement; the cell requeues it. Host load (other work
  on the machine) raises both namespaces at once while node CPU stays low (2026-11-20 21:00 and
  2026-11-22 09:04, 09:49). Every NEXUS alert on nexus-prod in that window, pending or firing, is
  kept on the run record (`prod_alerts`, Prometheus ALERTS over the window as fired_alerts reads
  it): pending decides nothing, so a stricter rule can be reported as sensitivity. Pending is not
  the rule because, of 17 past nexus-dev fault runs, it would have voided one valid run (S1,
  2026-11-19, prod in-flight Z 3.07 with node CPU 8-14 %) and firing none. An answer that cannot
  be read is never taken as quiet: the run is void (`host_disturbance_unknown`), prod_alerts null.

Mutations: nothing mutates without --execute AND an approval reference. The reference is the one
the pre-registration (G16) names for the whole batch; `init` stores it, `run` must be given the same
string, and the placeholder in the unit file is refused. Without --execute `run` prints what it would
do next and writes nothing. A STOP file in DIR halts the loop between runs.

Exit codes: 0 queue finished or STOP; 2 refused (bad arguments, approval, halted); 3 stopped by an
error or a halt (the run is recorded `discarded`, the batch does not carry on unattended).

Live behaviour: live check pending (no cluster in the session that wrote this).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import arms, precheck
from . import runner as runner_mod
from .operator_lib import model

QUEUE_VERSION = 2
MAX_PAUSE_GAP_S = (
    1.0  # the M2-1 void rule V2; the pre-registration fixes the batch's value
)
PLACEHOLDER_REF = "REPLACE_WITH_G16_APPROVAL_REF"
LOAD_SCENARIOS = ("S2", "S4", "S6")  # their injection is a Locust swarm
# Seconds past users / spawn rate before a Locust that is not at the baseline counts as down.
RAMP_MARGIN_S = 30
REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/#@-]{2,127}$")
STATUSES = ("running", "valid", "void", "discarded")

# The S6 void rule, as #285 pre-registers it (scenarios.S6.void_if.condition, quoted in
# S6_VOID_CONDITION). Hard-coded until #285 merges at the Block 9 freeze: its condition is prose,
# so there is no field to read; tests pin these values to the quoted wording and, once the file is
# on the branch, to the file itself.
S6_VOID_SCENARIO = "S6"
S6_VOID_SIGNAL = "latencyP95"
S6_VOID_Z = 3  # strictly above voids: 3.0 itself is valid
S6_VOID_CONDITION = (
    "The counted Incident's evidence bundle has metrics.zscores.latencyP95 > 3."
)
S6_VOID_ABOVE = "s6_latency_p95_z_above_3"
S6_VOID_UNKNOWN = "s6_latency_p95_z_unknown"
# The host-disturbance void rule (owner, 2026-11-22): a firing NEXUS alert on nexus-prod during a
# nexus-dev run's measurement. Pending ones are recorded (prod_alerts) and decide nothing.
HOST_DISTURBANCE = "host_disturbance"
HOST_DISTURBANCE_UNKNOWN = "host_disturbance_unknown"
# The Flight Recorder, read as scripts/fr-export.sh reads it (nexus_reader: SELECT only).
FR_NAMESPACE, FR_POD, FR_CONTAINER = (
    "nexus-system",
    "flight-recorder-db-0",
    "flight-recorder-db",
)
FR_USER, FR_DB = "nexus_reader", "nexus_recorder"
# proposal.hash_of's form; the hash goes into SQL, so nothing else is accepted
BUNDLE_HASH_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
# The settle before the next reset (protocol #234 §5, 2026-11-21; trials-2026-11-21/chain.sh):
# every Incident on the target since the injection terminal, and unchanged, for SETTLE_S; at most
# SETTLE_CAP_S after the injection (chain.sh's 30 min), else the run is void and the batch halts.
SETTLE_S = 60
SETTLE_CAP_S = 1800
SETTLE_CAP_REASON = "incidents_not_terminal_at_settle_cap"


class Refused(Exception):
    """The batch will not run: bad queue, bad approval, bad arguments."""


class StopBatch(Exception):
    """Raised from inside a run: the batch must not go on (e.g. an Incident outlived the pre-check cap).
    The run is recorded `discarded` with this reason and the queue is marked halted."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class Voided(Exception):
    """Raised from inside a run (guard.check) when the timed-run rule is broken, or by a void rule.
    halt=True also halts the batch: the next run's reset must not follow (the settle cap)."""

    def __init__(self, reason: str, halt: bool = False):
        super().__init__(reason)
        self.reason, self.halt = reason, halt


# ---------------------------------------------------------------- clock and the timed-run rule


def read_clock() -> dict:
    """One sample: boot_id and the two clocks. A WSL2 VM pause moves realtime, not monotonic."""
    with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as f:
        boot = f.read().strip()
    return {
        "boot_id": boot,
        "realtime": time.clock_gettime(time.CLOCK_REALTIME),
        "monotonic": time.clock_gettime(time.CLOCK_MONOTONIC),
    }


def pause_gap(a: dict, b: dict) -> float:
    return (b["realtime"] - a["realtime"]) - (b["monotonic"] - a["monotonic"])


def void_reason(start: dict, now: dict, max_gap: float) -> str | None:
    if now["boot_id"] != start["boot_id"]:
        return "boot_id_changed"
    if abs(pause_gap(start, now)) > max_gap:
        return "pause_gap"
    return None


class Guard:
    """The timed-run rule for one run: start() at its beginning, check() between steps."""

    def __init__(self, clock=read_clock, max_gap: float = MAX_PAUSE_GAP_S):
        self.clock, self.max_gap, self.start = clock, max_gap, clock()

    def check(self) -> dict:
        now = self.clock()
        why = void_reason(self.start, now, self.max_gap)
        if why:
            raise Voided(why)
        return now


# ---------------------------------------------------------------- the queue on disk


def _utc(t: float | None = None) -> str:
    import datetime

    return datetime.datetime.fromtimestamp(
        time.time() if t is None else t, datetime.timezone.utc
    ).isoformat()


def validate_cells(cells) -> list[dict]:
    """Every cell names its scenario, arm, level, tier, valid-run target, attempt cap and the
    `baseline_ref` its reset restores (ADR-047 addendum: one rule for every cell, the runner's
    reset rule; a commit-ish with no whitespace that cannot read as a git option)."""
    if not isinstance(cells, list) or not cells:
        raise Refused("cells must be a non-empty list")
    ids = [c.get("cell") if isinstance(c, dict) else None for c in cells]
    if None in ids or len(ids) != len(set(ids)):
        raise Refused("every cell needs a unique 'cell' id")
    for c in cells:
        for k in (
            "scenario",
            "reasoner",
            "level",
            "tier",
            "valid_target",
            "max_attempts",
            "baseline_ref",
        ):
            if k not in c:
                raise Refused(f"cell {c['cell']!r} lacks {k!r}")
        ref = c["baseline_ref"]
        if not isinstance(ref, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._/^~-]*", ref
        ):
            raise Refused(
                f"cell {c['cell']!r}: baseline_ref must be the experiment/dev-state commit its "
                "reset restores (a commit-ish: no whitespace, not starting with '-')"
            )
        if c["reasoner"] not in arms.ARMS:
            raise Refused(
                f"cell {c['cell']!r}: reasoner {c['reasoner']!r} is not an arm ({sorted(arms.ARMS)})"
            )
        for k in ("tier", "valid_target", "max_attempts"):
            if not isinstance(c[k], int) or isinstance(c[k], bool) or c[k] < 1:
                raise Refused(f"cell {c['cell']!r}: {k} must be an integer >= 1")
        if c["max_attempts"] < c["valid_target"]:
            raise Refused(f"cell {c['cell']!r}: max_attempts is below valid_target")
        adv = c.get("advisory_checks", "on")
        if adv not in ("on", "off"):
            raise Refused(f"cell {c['cell']!r}: advisory_checks must be on or off")
        if adv == "off" and c.get("phase") != "D":
            raise Refused(
                f"cell {c['cell']!r}: advisory_checks off is for phase D only"
            )
    refuse_c8(cells)
    return cells


def is_c8(cell: dict) -> bool:
    """A C8 cell: `C8` as a segment of its id (C8, C8/R3/S3/L3), or as its phase or config."""
    segments = str(cell.get("cell", "")).upper().split("/")
    return "C8" in segments or any(
        str(cell.get(k, "")).upper() == "C8" for k in ("phase", "config")
    )


def refuse_c8(cells: list[dict]) -> None:
    """The batch never runs C8 (protocol #234 §5, ADR-041 limit 7): a C8 run ends `Escalated` with
    the fault still in, and the fix is the owner's merge of the revert pull request. The batch's
    next reset would come first and make check 5 refuse. C8 runs are attended, outside the batch."""
    for c in cells:
        if isinstance(c, dict) and is_c8(c):
            raise Refused(
                f"cell {c.get('cell')!r} is a C8 cell: C8 runs are attended, outside the batch "
                "(a C8 run is not reset at Escalated; the reset follows the owner's merge of the "
                "revert pull request, ADR-041 limit 7)"
            )


class Queue:
    """DIR/queue.json: cells in order, and one record per attempt."""

    def __init__(self, path: Path, doc: dict):
        self.path, self.doc = Path(path), doc

    @classmethod
    def create(
        cls,
        state_dir,
        approval_ref,
        cells,
        max_pause_gap=MAX_PAUSE_GAP_S,
        precheck_cfg=None,
    ) -> Queue:
        """Targets, caps and tiers come from `cells` (G16 sets them); there are no defaults."""
        check_ref(approval_ref)
        cells = validate_cells(cells)
        try:
            pre = precheck.normalise(precheck_cfg)
        except precheck.ConfigError as e:
            raise Refused(str(e)) from None
        path = Path(state_dir) / "queue.json"
        if path.exists():
            raise Refused(f"{path} exists: a queue is never overwritten")
        q = cls(
            path,
            {
                "version": QUEUE_VERSION,
                "approval_ref": approval_ref,
                "created": _utc(),
                "max_pause_gap_s": max_pause_gap,
                "precheck": pre,
                "halt": None,
                "cells": cells,
                "runs": [],
            },
        )
        Path(state_dir).mkdir(parents=True, exist_ok=True)
        q.save()
        return q

    @classmethod
    def load(cls, state_dir) -> Queue:
        path = Path(state_dir) / "queue.json"
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise Refused(f"cannot read {path}: {e}") from None
        if doc.get("version") != QUEUE_VERSION:
            raise Refused(f"queue version {doc.get('version')!r} != {QUEUE_VERSION}")
        return cls(path, doc)

    def save(self) -> None:
        tmp = self.path.with_name(self.path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.doc, f, indent=1, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)  # atomic on POSIX
        dfd = os.open(self.path.parent, os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)

    # -- reading
    @property
    def runs(self) -> list[dict]:
        return self.doc["runs"]

    def cell(self, cell: str) -> dict:
        return next(c for c in self.doc["cells"] if c["cell"] == cell)

    def cell_runs(self, cell: str) -> list[dict]:
        return [r for r in self.runs if r["cell"] == cell]

    def cell_state(self, cell: str) -> dict:
        rs = self.cell_runs(cell)
        valid = sum(r["status"] == "valid" for r in rs)
        n = len(rs)
        c = self.cell(cell)
        if valid >= c["valid_target"]:
            status = "done"
        elif n >= c["max_attempts"]:
            status = "exhausted"
        else:
            status = "open"
        return {
            "cell": cell,
            "tier": c["tier"],
            "target": c["valid_target"],
            "cap": c["max_attempts"],
            "status": status,
            "valid": valid,
            "attempts": n,
            "void": sum(r["status"] == "void" for r in rs),
            "discarded": sum(r["status"] == "discarded" for r in rs),
            "running": sum(r["status"] == "running" for r in rs),
        }

    def export_runs(self) -> list[dict]:
        """Attempt records shaped for metrics: reasoner and scenario from the cell, `discarded`
        true for everything that is not a valid run (void and discarded attempts are reported
        per cell by metrics.discards, never hidden)."""
        by = {c["cell"]: c for c in self.doc["cells"]}
        return [
            {
                **r,
                "reasoner": by[r["cell"]]["reasoner"],
                "scenario": by[r["cell"]]["scenario"],
                "discarded": r["status"] != "valid",
                "discard_reason": r["void_reason"] or r["discard_reason"],
            }
            for r in self.runs
            if r["status"] != "running"
        ]

    def next_cell(self) -> dict | None:
        """Tier 1 before Tier 2 (and so on); within a tier, round-robin: the open cell with the
        fewest valid runs, then the order given (so a void or discarded run is requeued at once). Stopping at any point
        therefore leaves every cell of a tier within one valid run of the others. A tier is open
        until all its cells are done or exhausted; a cell that is exhausted is reported, not waited on."""
        states = [(c, self.cell_state(c["cell"])) for c in self.doc["cells"]]
        for tier in sorted({c["tier"] for c in self.doc["cells"]}):
            open_ = [
                (i, c, st)
                for i, (c, st) in enumerate(states)
                if c["tier"] == tier and st["status"] == "open"
            ]
            if any(st["running"] for _, _, st in open_):
                return None  # a run is in flight (recover() clears it); never start a second one
            if open_:
                return min(open_, key=lambda t: (t[2]["valid"], t[0]))[1]
        return None

    def clear_halt(self) -> dict | None:
        """The owner's acknowledgement of a halt. The old halt stays in `halts`."""
        h = self.doc.get("halt")
        if h:
            self.doc.setdefault("halts", []).append({**h, "cleared_at": _utc()})
            self.doc["halt"] = None
            self.save()
        return h

    # -- writing (each one is saved)
    def begin(self, cell: dict, clock: dict) -> dict:
        n = len(self.cell_runs(cell["cell"])) + 1
        rec = {
            "run_id": f"{cell['cell']}#{n}",
            "cell": cell["cell"],
            "attempt": n,
            "status": "running",
            "approval_ref": self.doc["approval_ref"],
            "started_at": _utc(),
            "ended_at": None,
            "boot_id_start": clock["boot_id"],
            "boot_id_end": None,
            "pause_gap_s": None,
            "void_reason": None,
            "discard_reason": None,
            "fallbackUsed": False,
            "terminal": None,
            "injection_at": None,
            "prod_alerts": None,  # nexus-prod's NEXUS alerts in the measurement (host_disturbance)
        }
        self.runs.append(rec)
        self.save()
        return rec

    def finish(self, rec: dict, status: str, **fields) -> None:
        assert status in STATUSES and status != "running"
        rec.update(status=status, ended_at=_utc(), **fields)
        self.save()

    def recover(self, now: dict) -> list[dict]:
        """Void every run left `running` by a stop or a reboot. They stay in the file and count as
        attempts; the cell requeues by being open again."""
        out = []
        for r in self.runs:
            if r["status"] == "running":
                why = (
                    "boot_id_changed"
                    if now["boot_id"] != r["boot_id_start"]
                    else "interrupted"
                )
                r.update(
                    status="void",
                    void_reason=why,
                    ended_at=_utc(),
                    boot_id_end=now["boot_id"],
                )
                out.append(r)
        if out:
            self.save()
        return out


def check_ref(ref: str | None) -> None:
    if not ref or ref == PLACEHOLDER_REF or not REF_RE.match(ref):
        raise Refused(
            f"approval reference {ref!r} is empty, the placeholder, or malformed"
        )


# ---------------------------------------------------------------- the loop


@dataclass
class Outcome:
    """What one run reports. valid=False needs a discard_reason (e.g. precheck_timeout)."""

    valid: bool
    terminal: str | None = None
    fallback_used: bool = False
    discard_reason: str | None = None
    notes: dict = field(default_factory=dict)


def drive(
    queue: Queue,
    run_one,
    clock=read_clock,
    execute=False,
    approval_ref=None,
    stop_file: Path | None = None,
    max_runs: int | None = None,
) -> dict:
    """Run cells until the queue is finished, a STOP file appears, or a run fails or halts the batch.
    run_one(cell, rec, guard) -> Outcome; it may raise Voided via guard.check()."""
    if not execute:
        raise Refused("--execute is required to run")
    check_ref(approval_ref)
    if approval_ref != queue.doc["approval_ref"]:
        raise Refused(
            "approval reference differs from the one this queue was created under"
        )
    if queue.doc.get("halt"):
        raise Refused(
            f"the batch is halted ({queue.doc['halt']['reason']}); clear it with clear-halt"
        )
    refuse_c8(queue.doc["cells"])  # also a queue created before init refused them
    summary = {"recovered": [], "ran": 0, "stopped": None}
    summary["recovered"] = [r["run_id"] for r in queue.recover(clock())]
    max_gap = queue.doc["max_pause_gap_s"]
    while True:
        if stop_file is not None and stop_file.exists():
            summary["stopped"] = "STOP"
            return summary
        if max_runs is not None and summary["ran"] >= max_runs:
            summary["stopped"] = "max_runs"
            return summary
        cell = queue.next_cell()
        if cell is None:
            summary["stopped"] = "finished"
            return summary
        guard = Guard(clock, max_gap)
        rec = queue.begin(cell, guard.start)
        summary["ran"] += 1
        try:
            out = run_one(cell, rec, guard)
            end = guard.check()  # the end check decides, whatever the run measured
        except Voided as v:
            end = clock()
            queue.finish(
                rec,
                "void",
                void_reason=v.reason,
                boot_id_end=end["boot_id"],
                pause_gap_s=pause_gap(guard.start, end),
            )
            if v.halt:  # void, and no reset follows it: the owner looks first
                queue.doc["halt"] = {
                    "reason": v.reason,
                    "run_id": rec["run_id"],
                    "at": _utc(),
                }
                queue.save()
                summary["stopped"] = f"halt:{v.reason}"
                return summary
            continue
        except StopBatch as s:
            end = clock()
            queue.finish(rec, "discarded", discard_reason=s.reason, boot_id_end=end["boot_id"],
                         pause_gap_s=pause_gap(guard.start, end))  # fmt: skip
            queue.doc["halt"] = {
                "reason": s.reason,
                "run_id": rec["run_id"],
                "at": _utc(),
            }
            queue.save()
            summary["stopped"] = f"halt:{s.reason}"
            return summary
        except Exception as e:  # noqa: BLE001 - unattended: record whatever it was, then stop
            end = clock()
            queue.finish(
                rec,
                "discarded",
                discard_reason=f"runner_error:{type(e).__name__}",
                boot_id_end=end["boot_id"],
            )
            summary["stopped"] = f"error:{type(e).__name__}: {e}"
            return summary
        gap = pause_gap(guard.start, end)
        common = {
            "boot_id_end": end["boot_id"],
            "pause_gap_s": gap,
            "terminal": out.terminal,
            "fallbackUsed": bool(out.fallback_used),
        }
        if out.valid:
            queue.finish(rec, "valid", **common)
        else:
            queue.finish(
                rec,
                "discarded",
                discard_reason=out.discard_reason or "unspecified",
                **common,
            )


# ---------------------------------------------------------------- the live run


def operator_reasoner(arm: str, endpoint: str) -> dict[str, str]:
    """The four nexus-operator-config keys (ADR-035) that make the operator run an arm of arms.py.
    R1 is the operator's embedded Rules Engine: the endpoint is empty, so the Reasoner Client is
    off. Every other arm calls the Reasoner at `endpoint`, in the arm's mode, with its model and
    effort. Every key is always present, so a merge patch leaves nothing of another arm."""
    a = arms.ARMS[arm]
    if a["mode"] == "rules":
        return {"reasonerEndpoint": "", "reasonerMode": "rules", "reasonerModel": "", "reasonerEffort": ""}  # fmt: skip
    return {
        "reasonerEndpoint": endpoint,
        "reasonerMode": a["mode"],
        "reasonerModel": a.get("model") or "",
        "reasonerEffort": a.get("reasoning_effort") or "",
    }


def arm_mismatch(arm: str, reasoner_status: dict | None) -> str | None:
    """Why an Incident's status.reasoner contradicts the cell's arm; None when it does not.

    * No status.reasoner: the Incident never had a proposal (L0, or it ended before Proposed).
      There is nothing to compare, and nothing contradicts the arm the reset wrote.
    * fallbackUsed: R1 answered once for a Reasoner call that failed (spec §17). That is the arm's
      own run, counted against it, so it is no contradiction, except on an arm that calls no
      Reasoner: R1 cannot fall back, so the operator was running something else.
      A failed call that recorded the config it used must still have used the arm's config.
    * Otherwise the mode is the arm's, and for an arm with a model, the call recorded exactly the
      config and the model id the arm expects (arms.py): a switch of the Reasoner's `active` while
      a batch runs is a mismatch, never a run of another model under this arm's name."""
    a = arms.ARMS[arm]
    if not reasoner_status:
        return None
    config = reasoner_status.get("modelConfig")
    if reasoner_status.get("fallbackUsed"):
        if a["mode"] == "rules":
            return "fallbackUsed on an arm that calls no Reasoner"
        if a.get("model_config") and config is not None and config != a["model_config"]:
            return f"the failed call used config {config!r}, the arm's is {a['model_config']!r}"
        return None
    mode, model_id = reasoner_status.get("mode"), reasoner_status.get("modelId")
    if mode != a["mode"]:
        return f"mode {mode!r}, the arm's is {a['mode']!r}"
    if a.get("model") is not None and (config, model_id) != (
        a["model_config"],
        a["model_id"],
    ):
        return (
            f"config {config!r} model {model_id!r}, "
            f"the arm's is {a['model_config']!r} {a['model_id']!r}"
        )
    return None


OPERATOR_DEPLOYMENT = "nexus-operator"
REASONER_DEPLOYMENT = "nexus-reasoner"


def image_digest(deployment: dict | None, name: str) -> str | None:
    """`sha256:<64 hex>` of the Deployment's container `name` (its first container when none has
    that name), from the image reference in its spec; None when the image is not pinned by digest."""
    try:
        containers = deployment["spec"]["template"]["spec"]["containers"]
    except (KeyError, TypeError):
        return None
    if not isinstance(containers, list) or not containers:
        return None
    c = next(
        (c for c in containers if isinstance(c, dict) and c.get("name") == name),
        containers[0],
    )
    image = c.get("image") if isinstance(c, dict) else None
    m = re.search(r"@(sha256:[0-9a-f]{64})$", image) if isinstance(image, str) else None
    return m.group(1) if m else None


def frozen_from(operator: dict | None, reasoner: dict | None, healthz) -> dict:
    """The frozen values one run ran with (m4-protocol §1, E8): the operator and Reasoner image
    digests and what the Reasoner's /healthz served. A value that could not be read is None; the
    export's frozen-values check decides what that means, this record only keeps it."""
    h = healthz if isinstance(healthz, dict) else {}
    floor = h.get("scoreFloor")
    return {
        "operator_image": image_digest(operator, OPERATOR_DEPLOYMENT),
        "reasoner_image": image_digest(reasoner, REASONER_DEPLOYMENT),
        "score_floor": floor
        if isinstance(floor, int | float) and not isinstance(floor, bool)
        else None,
        "prompt_version": h.get("promptVersion")
        if isinstance(h.get("promptVersion"), str)
        else None,
        "index_hash": precheck._bare_hash(h.get("corpusHash")),
    }


def incident_brief(incident: dict) -> dict:
    """What a run record keeps of an Incident."""
    meta, spec = incident.get("metadata") or {}, incident.get("spec") or {}
    status = incident.get("status") or {}
    return {
        "uid": meta.get("uid"),
        "name": meta.get("name"),
        "namespace": (spec.get("target") or {}).get("namespace"),
        "alertname": (spec.get("source") or {}).get("alertname"),
        "detected_at": spec.get("detectedAt"),
        "phase": status.get("phase"),
        "reason": status.get("reason"),
    }


def caused_by_injection(incident: dict, namespace: str, injected_at) -> bool:
    """Can the injected fault have caused this Incident? Its target is the injected namespace, it
    is not a smoke Incident, and its alert started at or after the injection (spec.detectedAt is
    the alert's startsAt, poller.py). An Incident that does not say is not the run's."""
    meta, spec = incident.get("metadata") or {}, incident.get("spec") or {}
    if (meta.get("labels") or {}).get(model.SMOKE_LABEL) == "true":
        return False
    if (spec.get("target") or {}).get("namespace") != namespace:
        return False
    try:
        return model.parse_time(spec.get("detectedAt") or "") >= injected_at
    except ValueError:
        return False


def run_incident(new: list[dict], namespace: str, injected_at) -> dict | None:
    """The run's Incident among those created since the injection snapshot: the first created
    that the injection can have caused (ties: the earlier alert, then the name). None yet, maybe."""
    own = [i for i in new if caused_by_injection(i, namespace, injected_at)]
    return min(
        own,
        key=lambda i: (
            i["metadata"].get("creationTimestamp") or "",
            (i.get("spec") or {}).get("detectedAt") or "",
            i["metadata"].get("name") or i["metadata"]["uid"],
        ),
        default=None,
    )


def s6_void(scenario: str, z) -> str | None:
    """The S6 void rule's reason for a run of `scenario` whose counted bundle has latencyP95 Z `z`,
    or None (the rule does not void it). Only S6 is ever voided; for S6 a Z that is not a number
    is unknown, never valid."""
    if scenario.upper() != S6_VOID_SCENARIO:
        return None
    if not isinstance(z, int | float) or isinstance(z, bool) or math.isnan(z):
        return S6_VOID_UNKNOWN
    return S6_VOID_ABOVE if z > S6_VOID_Z else None


def host_disturbance(prod_alerts: list[dict] | None) -> str | None:
    """The host-disturbance void reason for a nexus-dev run whose measurement saw `prod_alerts`
    (nexus-prod's NEXUS alerts, each {alertname, state}), or None. Only a firing one voids; None (the
    read failed) is unknown, never quiet."""
    if prod_alerts is None:
        return HOST_DISTURBANCE_UNKNOWN
    return (
        HOST_DISTURBANCE
        if any(a.get("state") == "firing" for a in prod_alerts)
        else None
    )


def bundle_z_sql(bundle_hash: str) -> str:
    """One row, {"found": true, "z": <the Z or null>}, for the bundle; no row when it is absent."""
    if not BUNDLE_HASH_RE.match(bundle_hash):
        raise ValueError(f"not a bundle hash: {bundle_hash!r}")
    return (
        "SELECT json_build_object('found', true, 'z', "
        f"content->'metrics'->'zscores'->'{S6_VOID_SIGNAL}') "
        f"FROM evidence_bundles WHERE bundle_hash = '{bundle_hash}'"
    )


class LiveRun:
    """One run against the cluster, through runner.Runner: reset (with the operator's advisoryChecks,
    breakerEpoch and the cell's reasoner arm), wait for Applications, pre-checks, inject, wait for
    the run's Incident to end, check the arm, read fallbackUsed. Every mutation is one the
    pre-registration approves (S1-S6 injection, the §20 reset, the advisoryChecks toggle, the
    arm), and `drive` runs nothing without the approval reference.
    Incidents are NEVER deleted. Live check pending; the tests run it against a fake exec."""

    def __init__(
        self,
        runner: runner_mod.Runner,
        precheck_cfg: dict,
        wait_s: int = 1200,
        poll_s: int = 10,
        sleep=time.sleep,
        monotonic=time.monotonic,
        wall=time.time,
        stat=precheck._file_mtime,
        settle_s: int = SETTLE_S,
        settle_cap_s: int = SETTLE_CAP_S,
    ):
        if settle_cap_s < wait_s + settle_s:
            raise ValueError("settle_cap_s must be at least wait_s + settle_s")
        self.stat = stat
        self.r, self.cfg = runner, precheck.normalise(precheck_cfg)
        self.wait_s, self.poll_s = wait_s, poll_s
        self.settle_s, self.settle_cap_s = settle_s, settle_cap_s
        self.sleep, self.monotonic, self.wall = sleep, monotonic, wall
        self.recoveries = 0  # consecutive Locust restarts; a successful run resets it
        # True from a load injection (S2, S4, S6) until a reset has touched Locust. A new process
        # starts False: what an earlier one left shows in Locust's user count (_locust_touch).
        self.load_changed = False

    def _deployment(self, namespace: str, name: str) -> dict | None:
        rc, out = self.r.exec(
            [runner_mod.CLI, "--context", self.r.context, "-n", namespace]
            + ["get", "deployment", name, "-o", "json"]
        )
        return precheck._json(out) if rc == 0 else None

    def frozen(self) -> dict:
        """Read-only: the two Deployments and the Reasoner's /healthz, as frozen_from keeps them."""
        _, healthz = precheck.reasoner_healthz(self.r, self.cfg)
        return frozen_from(
            self._deployment(model.NAMESPACE, OPERATOR_DEPLOYMENT),
            self._deployment(self.cfg["reasoner"]["namespace"], REASONER_DEPLOYMENT),
            healthz,
        )

    def incidents(self) -> list[dict]:
        rc, out = self.r.exec(
            [runner_mod.CLI, "--context", self.r.context, "-n", model.NAMESPACE]
            + ["get", model.PLURAL, "-o", "json"]
        )
        if rc != 0:
            raise RuntimeError("cannot list Incidents")
        return json.loads(out).get("items", [])

    def settle(self, rec: dict, before: set, injected_mono: float) -> None:
        """Hold the next run's reset (protocol #234 §5, 2026-11-21): return only once every Incident
        created since the injection snapshot (`before`) that targets the run's namespace (the counted
        one and every later one) is terminal, and the set and its phases have stayed so for settle_s.
        A reset during verification restarts the pods and fails the check (#302). At settle_cap_s
        after the injection the run is void and the batch halts (Voided, halt=True): it is never reset
        blindly. What it saw is on the run record (`settle`). It does not check the guard: a pause
        here voids the run at drive's end check, after the hold."""
        start, deadline = self.monotonic(), injected_mono + self.settle_cap_s
        since, seen, polls = None, None, 0
        while True:
            scope = [
                i for i in self.incidents()
                if i["metadata"]["uid"] not in before
                and ((i.get("spec") or {}).get("target") or {}).get("namespace") == self.r.namespace
            ]  # fmt: skip
            polls, now = polls + 1, self.monotonic()
            briefs = sorted(
                (incident_brief(i) for i in scope), key=lambda b: b["uid"] or ""
            )
            state = tuple((b["uid"], b["phase"]) for b in briefs)
            open_ = [
                b["name"] or b["uid"]
                for b in briefs
                if b["phase"] not in model.TERMINAL_PHASES
            ]
            # an open Incident, a new one or a phase change restarts the 60 s
            if open_ or state != seen:
                since = None if open_ else now
            seen = state
            rec["settle"] = {
                "settled": False, "settle_s": self.settle_s, "cap_s": self.settle_cap_s,
                "polls": polls, "waited_s": now - start, "open": open_, "incidents": briefs,
            }  # fmt: skip
            if since is not None and now - since >= self.settle_s:
                rec["settle"]["settled"] = True
                return
            if now >= deadline:
                print(
                    f"batch: {rec.get('run_id')}: {SETTLE_CAP_REASON}: still open {open_}; the run is "
                    "void, the batch halts, and NO reset follows: check the Incidents, reset by hand",
                    file=sys.stderr,
                )
                raise Voided(SETTLE_CAP_REASON, halt=True)
            self.sleep(self.poll_s)

    def bundle_latency_z(self, incident: dict) -> dict:
        """Read-only: the counted Incident's bundle latencyP95 Z from the Flight Recorder, by
        status.evidence.bundleHash. {"bundle_hash", "z", "why"}; `why` says why z is None."""
        ev = (incident.get("status") or {}).get("evidence") or {}
        h = ev.get("bundleHash")
        out = {"bundle_hash": h, "z": None, "why": None}
        if not isinstance(h, str) or not BUNDLE_HASH_RE.match(h):
            out["why"] = "no_bundle_hash"
            return out
        rc, text = self.r.exec(
            [runner_mod.CLI, "--context", self.r.context, "-n", FR_NAMESPACE, "exec", FR_POD,
             "-c", FR_CONTAINER, "--", "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-A", "-t",
             "-U", FR_USER, "-d", FR_DB, "-c", bundle_z_sql(h)]
        )  # fmt: skip
        if rc != 0:
            out["why"] = "recorder_unreadable"
            return out
        try:
            row = json.loads(text.strip()) if text.strip() else None
        except ValueError:
            out["why"] = "recorder_unparsable"
            return out
        if not isinstance(row, dict) or not row.get("found"):
            out["why"] = "no_bundle_row"
            return out
        out["z"] = row.get("z")
        if s6_void(S6_VOID_SCENARIO, out["z"]) == S6_VOID_UNKNOWN:
            out["why"] = "z_missing" if out["z"] is None else "z_not_a_number"
        return out

    # ---- Locust recovery: restart the baseline swarm when the pre-check finds Locust stopped or off baseline
    def _recovery_conf(self) -> dict | None:
        """The baseline to restart with, from the config (precheck.locust); None when the config does
        not give spawn_rate and classes (then there is no recovery and a Locust failure discards as before)."""
        loc = self.cfg["locust"]
        if "spawn_rate" not in loc or "classes" not in loc:
            return None
        return {
            "users": int(loc["baseline_users"]),
            "spawn_rate": loc["spawn_rate"],
            "classes": list(loc["classes"]),
            "max": int(loc.get("recovery_attempts", 2)),
            "wait_s": loc.get("recovery_wait_s", self.cfg["cap_s"]),
        }

    def _locust_baseline(self) -> dict | None:
        """The swarm the reset starts after its stop (users, spawn_rate, classes), or None without
        the config: then the reset only stops Locust."""
        conf = self._recovery_conf()
        return (
            {k: conf[k] for k in ("users", "spawn_rate", "classes")} if conf else None
        )

    @staticmethod
    def _locust_down(failures: list[str]) -> list[str]:
        """Failures that mean Locust is stopped or off baseline (not 'no answer' or 'no url')."""
        return [
            f
            for f in failures
            if f.startswith(("locust:state=", "locust:users="))
            or (f.startswith("locust:nexus-") and ":rps=" in f)
        ]

    def _recover_locust(self, rec: dict, why: list[str]) -> None:
        """One recovery attempt: POST the baseline to the master, then wait the clean-baseline window.
        Raises StopBatch when the per-batch cap is reached."""
        conf = self._recovery_conf()
        done = rec.setdefault("locust_recovery", [])
        if conf is None or self.recoveries >= conf["max"]:
            raise StopBatch(
                "locust_recovery_cap_reached"
                if conf
                else "locust_recovery_unconfigured"
            )
        self.recoveries += 1
        entry = {
            "attempt": self.recoveries,
            "of": conf["max"],
            "why": why,
            "at": _utc(self.wall()),
        }
        try:
            self.r.http_post(
                f"{self.r.locust.rstrip('/')}/swarm",
                {
                    "user_count": [str(conf["users"])],
                    "spawn_rate": [str(conf["spawn_rate"])],
                    "user_classes": conf["classes"],
                },
            )
            entry["posted"] = True
        except OSError as e:
            entry["posted"] = False
            entry["error"] = f"{type(e).__name__}"
        done.append(entry)
        print(
            f"batch: locust recovery {entry['attempt']}/{conf['max']}: {why}; posted={entry['posted']}",
            file=sys.stderr,
        )
        self.sleep(conf["wait_s"])

    def _locust_own(self) -> list[str]:
        """What Locust itself says against the baseline: its state and user count, or that it
        does not answer. No server-side rate."""
        loc = {**self.cfg["locust"], "namespaces": []}
        return precheck.locust_failures(
            self.r, precheck.Prom(self.r), {**self.cfg, "locust": loc}
        )

    def _locust_touch(self) -> list[str]:
        """Why this run's reset must touch Locust; empty: it is left running as it is. Either a load
        scenario changed the load since the last reset that touched Locust, or Locust is not running
        the baseline. A Locust that does not answer counts: the reset's stop then fails and the
        batch stops, where leaving it would discard run after run."""
        if not self.r.locust:
            return []
        return ["load_changed"] if self.load_changed else self._locust_own()

    def _after_ramp(self) -> list[str]:
        """What Locust itself still says is wrong once a reset's swarm has had time to ramp.
        A reset that touched Locust stopped it and started the baseline again, so just after it
        Locust is `spawning` and the 2 m request rate is below the baseline: neither means Locust
        is down. So this waits users / spawn rate seconds plus RAMP_MARGIN_S, reads Locust's own
        state and user count only, and returns as soon as they are right (at once, when the reset
        left a healthy Locust alone)."""
        conf = self._recovery_conf()
        deadline = self.monotonic() + conf["users"] / conf["spawn_rate"] + RAMP_MARGIN_S
        while True:
            why = self._locust_down(self._locust_own())
            if not why or self.monotonic() >= deadline:
                return why
            self.sleep(self.poll_s)

    def _prechecks(self, rec: dict, before: set, cell: dict, guard: Guard):
        """run_prechecks, restarting Locust first when it is not running the baseline after the
        reset's ramp, and again when the pre-check fails on it. Every pre-check is re-run after each
        restart."""
        force = None
        while True:
            down = force or (self._recovery_conf() is not None and self._after_ramp())
            if down:
                self._recover_locust(rec, down)
                guard.check()
            force = None
            pc = precheck.run_prechecks(
                precheck.Prom(self.r),
                self.cfg,
                self.incidents,
                before,
                model.TERMINAL_PHASES,
                int(cell["level"]),
                monotonic=self.monotonic,
                wall=self.wall,
                sleep=self.sleep,
                stat=self.stat,
            )
            if pc.ok or pc.stop_reason or self._recovery_conf() is None:
                return pc
            force = self._locust_down(pc.failures) or None
            if not force:
                return pc

    def reasoner_endpoint(self) -> str:
        """The Reasoner Service the pre-check holds to the expected index hash (precheck.reasoner):
        the one the operator is pointed at for an arm that calls a Reasoner."""
        c = self.cfg["reasoner"]
        return f"http://{c['service']}.{c['namespace']}.svc:{int(c['port'])}"

    def locust_end_failures(self, cell: dict) -> list[str]:
        """Why Locust voids a run at its end: Locust's own state and user count (the baseline users;
        for S2/S4/S6, which drive their own load, the cell's users). No server-side rate: it cannot
        tell a Locust that stopped from a service that does not answer, and the second is what a
        remediation that failed looks like."""
        loc = {**self.cfg["locust"], "namespaces": []}
        if cell["scenario"].upper() in LOAD_SCENARIOS:
            loc["baseline_users"] = cell.get("users")
        return precheck.locust_failures(
            self.r, precheck.Prom(self.r), {**self.cfg, "locust": loc}
        )

    def rate_end(self) -> dict:
        """The server-side request rate per configured namespace at the end of a run (None: no
        answer), with the baseline it would be held to in a pre-check. Recorded, never judged."""
        loc, prom = self.cfg["locust"], precheck.Prom(self.r)
        return {
            "baseline_rps": loc["baseline_rps_per_namespace"],
            "tolerance": loc["tolerance"],
            "rps": {ns: precheck.request_rate(prom, ns) for ns in loc["namespaces"]},
        }

    def prod_alerts(self, since: float) -> list[dict] | None:
        """Every NEXUS alert on nexus-prod pending or firing at any time from `since` (Unix seconds,
        injection_at) to now, {alertname, state}, sorted; None when Prometheus does not answer."""
        got = precheck.fired_alerts(precheck.Prom(self.r), self.wall() - since)
        if got is None:
            return None
        return [
            {"alertname": a["alertname"], "state": a["state"]}
            for a in got
            if a["namespace"] == runner_mod.NS_PROD
        ]

    def inject(self, cell: dict, rec: dict, guard: Guard) -> bool:
        """Run the cell's injection and stamp when the fault started on the run record (spec §21,
        "injection start"). False when an S3 revision was pushed and Argo CD did not apply it
        within wait_s: no fault went in."""
        r = self.r
        steps = r.plan_inject(
            cell["scenario"],
            cell.get("s3_patch"),
            cell.get("users"),
            cell.get("spawn_rate"),
            level=int(
                cell["level"]
            ),  # read again at the injection: the cell's level or no fault
        )
        if cell["scenario"].upper() in LOAD_SCENARIOS:
            self.load_changed = True  # from here on Locust is not at the baseline
        started = self.wall()
        r.execute(steps)
        done = _utc(self.wall())
        if cell["scenario"].upper() != "S3":
            rec["injection_at"], rec["injection_done_at"] = _utc(started), done
            return True
        # S3 is a push to experiment/dev-state: nothing is faulty until Argo CD applies it.
        rec["injection_pushed_at"] = done
        rec["injection_revision"] = revision = r.head_revision()
        deadline = self.monotonic() + self.wait_s
        while True:
            guard.check()
            applied = r.applied_at(revision)
            if applied:
                rec["injection_at"] = _utc(model.parse_time(applied).timestamp())
                return True
            if self.monotonic() >= deadline:
                return False
            self.sleep(self.poll_s)

    def __call__(self, cell: dict, rec: dict, guard: Guard) -> Outcome:
        r = self.r
        advisory = cell.get("advisory_checks", "on")
        epoch = int(self.wall())
        rec["advisory_checks"], rec["breaker_epoch"] = advisory, epoch
        arm = operator_reasoner(cell["reasoner"], self.reasoner_endpoint())
        rec["arm"] = {"name": cell["reasoner"], "written": arm}
        before = {i["metadata"]["uid"] for i in self.incidents()}
        touch = self._locust_touch()
        rec["locust_reset"] = {"touched": bool(touch), "why": touch}
        r.execute(
            r.plan_reset(
                int(cell["level"]),
                cell.get("baseline_ref"),
                advisory,
                epoch,
                arm,
                locust_baseline=self._locust_baseline(),
                touch_locust=bool(touch),
            )
        )
        if touch:
            self.load_changed = False
        guard.check()
        if not r.wait_synced():
            return Outcome(False, discard_reason="applications_not_synced")
        pc = self._prechecks(rec, before, cell, guard)
        # the no-fault record and the pre-check outcome go on the run record, kept whatever follows
        rec["no_fault"] = pc.window
        rec["precheck"] = {
            "ok": pc.ok,
            "polls": pc.polls,
            "waited_s": pc.waited_s,
            "failures": pc.failures,
        }
        rec["frozen"] = self.frozen()  # on every run record, discarded or not (E8)
        if pc.stop_reason:
            raise StopBatch(pc.stop_reason)
        if not pc.ok:
            return Outcome(False, discard_reason="precheck_timeout")
        guard.check()
        before = {
            i["metadata"]["uid"] for i in self.incidents()
        }  # false alarms are not this run's
        if not self.inject(cell, rec, guard):
            return Outcome(False, discard_reason="injection_not_applied")
        injected_at = model.parse_time(rec["injection_at"])
        injected_mono = self.monotonic()
        deadline = injected_mono + self.wait_s
        uid, own, ended = None, None, False
        try:
            while True:
                guard.check()
                new = [
                    i for i in self.incidents() if i["metadata"]["uid"] not in before
                ]
                if uid is None:  # once chosen, the run's Incident does not change
                    own = run_incident(new, r.namespace, injected_at)
                    uid = own["metadata"]["uid"] if own else None
                else:
                    own = next((i for i in new if i["metadata"]["uid"] == uid), None)
                if own is not None:
                    rec["incident"] = incident_brief(own)
                rec["other_incidents"] = sorted(
                    (incident_brief(i) for i in new if i["metadata"]["uid"] != uid),
                    key=lambda b: b["uid"],
                )
                ended = (
                    own is not None
                    and (own.get("status") or {}).get("phase") in model.TERMINAL_PHASES
                )
                if ended or self.monotonic() >= deadline:
                    break
                self.sleep(self.poll_s)
        except Voided as v:
            # a void run is reset too: hold that reset; the reason is kept if the cap voids it again
            rec["void_before_settle"] = v.reason
            self.settle(rec, before, injected_mono)
            raise
        # The measurement ends here (phase, timed_out, Locust, rate). The end check: Locust must
        # still be running at the load the run was measured at.
        host = None
        # the host-disturbance rule is for nexus-dev runs; nexus-prod is never injected
        if r.namespace == runner_mod.NS_DEV:
            rec["prod_alerts"] = self.prod_alerts(injected_at.timestamp())
            host = host_disturbance(rec["prod_alerts"])
        why = self.locust_end_failures(cell) if own is not None else []
        if own is not None:
            rec["locust_end"] = {"ok": not why, "failures": why}
            rec["rate_end"] = self.rate_end()
        # whatever the run counts as, the next run's reset waits for every Incident to settle
        self.settle(rec, before, injected_mono)
        if own is None:
            # nothing of the run's own to score (or it was deleted under the run: never by the runner)
            return Outcome(
                False, discard_reason="incident_gone" if uid else "no_incident"
            )
        if why:
            raise Voided("locust_end_check")
        if host:  # a firing nexus-prod alert in the measurement: the host was disturbed
            raise Voided(host)
        st = own.get("status") or {}
        # the arm check: the Incident was diagnosed by the cell's arm, or by nothing yet
        seen = st.get("reasoner")
        rec["arm"]["observed"] = (
            {k: seen.get(k) for k in ("mode", "modelConfig", "modelId", "fallbackUsed")}
            if isinstance(seen, dict)
            else None
        )
        rec["arm"]["mismatch"] = arm_mismatch(cell["reasoner"], seen)
        if rec["arm"]["mismatch"]:
            raise StopBatch("arm_mismatch")
        # the S6 void rule (#285): only S6 reads the bundle; a Z above 3, or none, voids the run
        if cell["scenario"].upper() == S6_VOID_SCENARIO:
            check = self.bundle_latency_z(own)
            check["void_reason"] = s6_void(cell["scenario"], check["z"])
            rec["s6_void_check"] = check
            if check["void_reason"]:
                raise Voided(check["void_reason"])
        # An Incident still open at the end of the wait is a remediation that did not finish: the
        # run counts, with no terminal phase.
        rec["timed_out"] = not ended
        self.recoveries = (
            0  # the cap counts consecutive recoveries: a run that counts clears it
        )
        return Outcome(
            True,
            st.get("phase") if ended else None,
            bool((st.get("reasoner") or {}).get("fallbackUsed")),
        )


# ---------------------------------------------------------------- command line


def _status(queue: Queue) -> dict:
    return {
        "approval_ref": queue.doc["approval_ref"],
        "halt": queue.doc.get("halt"),
        "cells": [queue.cell_state(c["cell"]) for c in queue.doc["cells"]],
    }


def main(argv=None, guard_exec=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("mode", choices=("init", "status", "run", "clear-halt"))
    ap.add_argument("--state", required=True)
    ap.add_argument("--approval-ref")
    ap.add_argument(
        "--cells", help='JSON file (init): {"precheck": {...}, "cells": [...]}'
    )
    ap.add_argument("--max-pause-gap", type=float, default=MAX_PAUSE_GAP_S)
    ap.add_argument("--context")
    ap.add_argument("--locust")
    ap.add_argument("--git-dir")
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--max-runs", type=int)
    a = ap.parse_args(argv)
    try:
        if a.mode == "init":
            conf = json.loads(Path(a.cells).read_text(encoding="utf-8"))
            if not isinstance(conf, dict):
                raise Refused(
                    'the cells file must be {"precheck": {...}, "cells": [...]}'
                )
            Queue.create(
                a.state,
                a.approval_ref,
                conf.get("cells"),
                a.max_pause_gap,
                conf.get("precheck"),
            )
            print(f"queue created in {a.state}")
            return 0
        queue = Queue.load(a.state)
        if a.mode == "clear-halt":
            print(json.dumps({"cleared": queue.clear_halt()}))
            return 0
        if a.mode == "status":
            print(json.dumps(_status(queue), indent=1))
            return 0
        if not a.context:
            raise Refused("--context is required")
        if not a.execute:  # dry: say what would run, change nothing
            cell = queue.next_cell()
            print(
                json.dumps(
                    {"dry_run": True, "next_cell": cell, "status": _status(queue)},
                    indent=1,
                )
            )
            return 0
        # ADR-047: the batch runs reviewed code only, as the runner does (#266)
        why = runner_mod.code_guard(guard_exec)
        if why:
            raise Refused(f"refusing to execute: {why}")
        live = LiveRun(
            runner_mod.Runner(a.context, locust=a.locust, git_dir=a.git_dir),
            queue.doc["precheck"],
        )
        out = drive(
            queue,
            live,
            execute=True,
            approval_ref=a.approval_ref,
            stop_file=Path(a.state) / "STOP",
            max_runs=a.max_runs,
        )
        print(json.dumps(out))
        return 3 if str(out["stopped"]).startswith(("error:", "halt:")) else 0
    except Refused as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
