"""Safe action adapters used by the MCP gateway."""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from .approvals import ApprovalError, ApprovalRequired, ApprovalStore
from .audit import AuditLog
from .policy import ActionPolicy

MODES = ("simulate", "live")


@dataclass(frozen=True)
class GatewayConfig:
    n8n_webhook_url: str | None = None
    # "simulate" never sends anything; real execution has to be asked for by name.
    mode: str = "simulate"

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise ValueError(f"Unknown gateway mode {self.mode!r}; use one of {MODES}")


class ActionRegistry:
    def __init__(
        self,
        policy: ActionPolicy,
        audit: AuditLog,
        config: GatewayConfig,
        approvals: ApprovalStore | None = None,
    ) -> None:
        self.policy = policy
        self.audit = audit
        self.config = config
        self.approvals = approvals

    async def get_system_status(self) -> dict[str, str]:
        return {
            "gateway": "online",
            "mode": self.config.mode,
            "approvals": "available" if self.approvals else "unavailable",
            "execution": "allowlisted-actions-only",
        }

    async def run_action(
        self, action: str, payload: dict[str, str], request_id: str | None = None
    ) -> dict[str, str]:
        try:
            self.policy.authorize(action)
            self._check_executable(action)
            if self.policy.requires_approval(action):
                self._require_approval(action, payload, request_id)
            if action == "notify_n8n":
                return await self._notify_n8n(payload)
            if action == "log_event":
                message = payload.get("message", "")
                self.audit.record(action, "success", message)
                return {"status": "ok", "action": action}
            raise ValueError(f"Unknown registered action: {action}")
        except ApprovalRequired as exc:
            self.audit.record(action, "approval_requested", f"request {exc.request_id}")
            raise
        except ApprovalError as exc:
            self.audit.record(action, "denied", str(exc))
            raise
        except Exception as exc:
            self.audit.record(action, "error", str(exc))
            raise

    def _check_executable(self, action: str) -> None:
        """Refuse before anyone is asked to approve something that cannot run."""
        live = self.config.mode == "live"
        if action == "notify_n8n" and live and not self.config.n8n_webhook_url:
            raise PermissionError("Live mode is not configured: N8N_WEBHOOK_URL is missing")

    def _require_approval(
        self, action: str, payload: dict[str, str], request_id: str | None
    ) -> None:
        if self.approvals is None:
            raise ApprovalError(f"Approval is unavailable on this server, so {action} is disabled")
        if not request_id:
            raise ApprovalRequired(self.approvals.create(action, payload))
        self.approvals.consume(request_id, action, payload)

    async def _notify_n8n(self, payload: dict[str, str]) -> dict[str, str]:
        done = {"action": "notify_n8n", "mode": self.config.mode}
        if self.config.mode != "live":
            self.audit.record("notify_n8n", "dry_run", "Simulated; nothing was sent")
            return {"status": "dry_run", **done}

        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.post(self.config.n8n_webhook_url, json=payload)
                response.raise_for_status()
        except (httpx.HTTPError, httpx.InvalidURL):
            # HTTP exception text can include a private webhook URL or query token.
            raise RuntimeError("n8n webhook delivery failed") from None
        self.audit.record("notify_n8n", "success", "Webhook delivered")
        return {"status": "sent", **done}
