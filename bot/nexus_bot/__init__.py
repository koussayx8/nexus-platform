"""Package marker for nexus-bot, the Telegram approval bot.

What:       Holds no code. The docstring below says the bot is a client like
            nexusctl: it reads as its own ServiceAccount and writes spec.approval
            only by impersonating the approver.
Called by:  Python, when any nexus_bot module is imported.
Calls:      nothing.
Flow:       python -m nexus_bot.main → this package → main.py

nexus-bot: the Telegram approval bot (ADR-040, TASKS.md D9 and D21).

A client, like nexusctl. It reads Incidents as its own ServiceAccount and writes `spec.approval`
only by impersonating the approver; RBAC, Kyverno K5 and the CRD rules decide every write.
"""
