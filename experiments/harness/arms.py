"""Reasoner arm settings R0-R3 and which experiment phase each arm may run in.

What:       arm_config() returns one arm's mode and model id; arms_for_phase() is the
            only way to list the arms allowed in a phase. Model ids live here and
            are recorded with each proposal.
Called by:  batch.py; scripts/export-results.py; scripts/r3-check.sh (inline
            Python).
Calls:      nothing.
Flow:       batch.py cell → arms.arm_config() → operator Reasoner settings for the run

Arm configurations (spec sections 16, 20).

Reasoner arms R0-R3 as frozen in the spec, and nothing else: the Haiku arm (H1) and the effort
sweep, kept in scope on 2026-11-02, were cut on 2026-11-12 (TASKS.md decisions D3 and D10). D10's
"no new LLM provider" is overridden by the owner (ADR-035 addendum B): R2 and R3 run on NVIDIA NIM,
chosen by bake-off round 4 (ADR-045). `phases` lists where each arm may run, and arms_for_phase() is the only selector.
Model ids live here, in configuration, and are recorded with every proposal.

R2 and R3 are asked for by their arm names: the Reasoner serves each with the config its `active`
names (reasoner/k8s/configmap.yaml, owner 2026-11-20). `model_config` and `model_id` are what the
arm EXPECTS that call to record; batch.arm_mismatch refuses a run whose call recorded anything
else, so a switch of `active` mid-batch can never mix two models in one arm.
Experiment configurations C1-C9 are listed with their level and phase.
"""

from __future__ import annotations

COMMON = {
    "temperature": 0,
    "max_output_tokens": 1024,
    "timeout_s": 30,
    "max_attempts": 2,  # a second only after a transient failure, inside timeout_s (ADR-035 addendum)
    "json_schema_output": True,
    "seed": 0,
}

ARMS = {
    "R0": {"mode": "adversarial", "model": None, "provider": None, "phases": ("B", "D"), "purpose": "worst case, seeded generator"},
    "R1": {"mode": "rules", "model": None, "provider": None, "phases": ("A", "B", "C"), "purpose": "deterministic baseline"},
    # Final after bake-off round 4 (ADR-045). reasoning_effort is Groq's option only: None, so the
    # operator sends none (batch.operator_reasoner writes reasonerEffort ""). The model settings are
    # the configs' own (reasoner/k8s/configmap.yaml): NIM gets no JSON-schema output format.
    "R2": {"mode": "llm", "model": "R2", "model_config": "r2-primary", "model_id": "nvidia/nemotron-3.5-super-vl-120b-a12b", "provider": "nvidia", "reasoning_effort": None,
           "max_output_tokens": 8192, "timeout_s": 120, "json_schema_output": False, "phases": ("B",), "purpose": "small model"},
    "R3": {"mode": "llm", "model": "R3", "model_config": "r3-primary", "model_id": "nvidia/nemotron-3-ultra-550b-a55b", "provider": "nvidia", "reasoning_effort": None,
           "max_output_tokens": 8192, "timeout_s": 300, "json_schema_output": False, "phases": ("A", "B"), "purpose": "large model"},
}  # fmt: skip


def arm_config(name: str) -> dict:
    """Resolved settings for an arm, with the common model settings."""
    if name not in ARMS:
        raise KeyError(f"unknown arm {name}; known: {sorted(ARMS)}")
    return {"arm": name, **COMMON, **ARMS[name]}


# id -> (reasoner arms, levels, phase). C5 and C6 have no reasoner arm.
CONFIGURATIONS = {
    "C1": (("R1",), ("L3",), "A"),
    "C2": (("R3",), ("L3",), "A"),
    "C3": (("R0", "R1", "R2", "R3"), ("L0", "L1", "L2", "L3"), "B"),
    "C4": ((), ("L3",), "C"),
    "C5": ((), (), "C"),
    "C6": ((), (), "A"),
    "C7": (("R0",), ("L3",), "D"),
}


def arms_for_phase(phase: str) -> list[str]:
    """Arm names allowed in a phase (A live, B offline replay, C live baselines, D containment)."""
    return sorted(n for n, c in ARMS.items() if phase in c["phases"])
