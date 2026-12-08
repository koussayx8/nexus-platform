"""Package marker for nexus-client, the typed Incident access used by nexusctl and the
bot.

What:       Holds no code. The docstring below says the client adds no authority:
            every write uses the caller's own identity and is decided by RBAC and
            Kyverno.
Called by:  Python, when any nexus_client module is imported (nexusctl, bot).
Calls:      nothing.
Flow:       nexusctl / bot → nexus_client.<module>

nexus-client: the typed Incident, approval pinning and Kubernetes access behind nexusctl.

It adds no authority: every write is made with the human's own kubeconfig and is authorised by
RBAC, Kyverno K5/K6 and the CRD rules, exactly like any other client's (spec §16A).
"""
