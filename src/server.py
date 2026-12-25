"""MCP server exposing safe, typed actions through a policy boundary."""

from __future__ import annotations

import json
import os
from pathlib import Path

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .actions import ActionRegistry, GatewayConfig
from .approvals import ApprovalStore
from .audit import AuditLog
from .policy import ActionPolicy

mcp = MCPServer("Pranay Action Gateway")

state_dir = os.getenv("GATEWAY_STATE_DIR")
audit_log = AuditLog(Path(state_dir) / "audit.jsonl" if state_dir else None)
policy = ActionPolicy(
    allowed_actions=frozenset({"log_event", "notify_n8n"}),
    require_approval_for=frozenset({"notify_n8n"}),
)
registry = ActionRegistry(
    policy=policy,
    audit=audit_log,
    config=GatewayConfig(
        n8n_webhook_url=os.getenv("N8N_WEBHOOK_URL"),
        mode=os.getenv("GATEWAY_MODE") or "simulate",
    ),
    approvals=ApprovalStore.from_env(os.environ),
)


@mcp.tool()
async def get_system_status() -> dict[str, str]:
    """Return gateway status and the current execution mode."""
    return await registry.get_system_status()


@mcp.tool()
async def run_action(action: str, message: str = "", request_id: str = "") -> dict[str, str]:
    """Run one allowlisted gateway action with policy and audit controls.

    Sensitive actions need a person's approval, given outside this protocol. The first call
    returns a request id; after a person approves it, call again with that request_id and the
    same message.
    """
    try:
        return await registry.run_action(
            action, {"message": message}, request_id=request_id or None
        )
    except PermissionError as exc:
        # ToolError text reaches the caller; other exception messages are masked by the SDK.
        raise ToolError(str(exc)) from None


@mcp.resource("gateway://policy")
def gateway_policy() -> str:
    """Expose the active gateway allowlist as read-only context."""
    return json.dumps(
        {
            "allowed_actions": sorted(policy.allowed_actions),
            "approval_required_for": sorted(
                filter(policy.requires_approval, policy.allowed_actions)
            ),
        },
        indent=2,
    )


@mcp.resource("gateway://audit")
def gateway_audit() -> str:
    """Expose the local audit trail as read-only context."""
    return json.dumps([event.__dict__ for event in audit_log.list()], indent=2)


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
