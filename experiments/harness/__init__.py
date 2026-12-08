"""Package marker for the M4 evaluation harness (standard library only).

What:       Holds no code. Makes experiments.harness importable as a package.
Called by:  Python, when any experiments.harness module is imported (harness CLIs,
            the reasoner image, scripts/export-results.py, experiments/analysis).
Calls:      nothing.
Flow:       python -m experiments.harness.<module> → this package → the module

NEXUS M4 evaluation harness (spec sections 15, 16, 20, 21). Standard library only."""
