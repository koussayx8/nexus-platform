"""Package marker for the Reasoner service.

What:       Holds no code. The docstring below says the service is untrusted,
            stateless, stdlib-only, and which operator and harness files the image
            copies in.
Called by:  Python, when any nexus_reasoner module is imported.
Calls:      nothing.
Flow:       python -m nexus_reasoner → this package → __main__.py

The NEXUS Reasoner service (spec section 16): untrusted, stateless, no Kubernetes credentials.

Standard library only. It imports three of the operator's stdlib-only modules (catalogue, proposal,
rules) and the harness's bm25.py; the image copies those files at build time, the repository keeps
one copy of each.
"""
