"""Test seams: two optional async callbacks, None in production.

What:       before_intake and before_status_write let tests pause the operator at
            two points to force a race. Production never sets them.
Called by:  main.py (intake handler) and reconcile.py (Loop), which await them when
            set; set only by operator/tests (unit and envtest).
Calls:      nothing.
Flow:       test sets hook → main.py / reconcile.py await it → normal code continues

Test seams. Production leaves both as None; only operator/tests/ sets them.

before_intake(name)          awaited at the start of the intake handler
before_status_write(name)    awaited by the loop between its read and its status write
The envtest P5 race uses them to force a stale resourceVersion (operator/tests/envtest/).
"""

from collections.abc import Awaitable, Callable

before_intake: Callable[[str], Awaitable[None]] | None = None
before_status_write: Callable[[str], Awaitable[None]] | None = None
