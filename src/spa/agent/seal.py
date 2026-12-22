"""The token that lets binding code build a run binding or a qualification scope.

A ``protected`` import contract lets only ``spa.agent.ports`` (which checks it) and the two
binding modules (``spa.db.agent_session``, ``spa.db.agent_qualify``) import it, so no other
production code can build a scope by hand. ``dataclasses.replace`` still derives a scope
from a real one; like AD-4's role switch, that limit is cooperative, not a defence.
"""

SEAL = object()
