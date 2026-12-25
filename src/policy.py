"""Simple allowlist policy for gateway actions."""

from __future__ import annotations

from dataclasses import dataclass

# Actions that reach outside this process. They need approval whatever the configuration says.
EXTERNAL_ACTIONS = frozenset({"notify_n8n"})


@dataclass(frozen=True)
class ActionPolicy:
    allowed_actions: frozenset[str]
    require_approval_for: frozenset[str]

    def authorize(self, action: str) -> None:
        if action not in self.allowed_actions:
            raise PermissionError(f"Action not allowed: {action}")

    def requires_approval(self, action: str) -> bool:
        return action in self.require_approval_for | EXTERNAL_ACTIONS
