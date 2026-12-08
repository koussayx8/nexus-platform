"""Reads the kill switch state from ConfigMap nexus-killswitch: active or halted.

What:       state_of() returns "active" only when data.state is "active"; anything
            else, or a missing ConfigMap, is "halted". Advisory: Kyverno K4 is the
            real block.
Called by:  poller.py (each poll, logs changes), gate.py (stage 5), act.py (before
            executing).
Reads:      ConfigMap nexus-system/nexus-killswitch (created by
            scripts/bootstrap.sh).
Flow:       caller reads ConfigMap → killswitch.state_of() → active | halted

The kill switch, as M1b-8 reads it (plan M1b-8 rev 3 §1.4; spec §11 K4, §16).

Authority over operator mutations is Kyverno's (K4, M3); the Safety Gate's stage-5 check is
advisory (M2). M1b-8 has neither and makes no mutation, so the state changes no transition:
detection and recording go on while halted. The operator reads it once per poll and logs it at
start and on every change. Anything but data.state "active" is halted; a missing ConfigMap is
treated as halted (§16).
"""

CONFIGMAP = "nexus-killswitch"


def state_of(configmap: dict | None) -> str:
    if configmap is None:
        return "missing"
    return (
        "active" if (configmap.get("data") or {}).get("state") == "active" else "halted"
    )
