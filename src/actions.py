"""Safe action adapters used by the MCP gateway."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from urllib.parse import urlsplit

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
        ref = ""  # ties every audit entry to the request a person saw
        try:
            self.policy.authorize(action)
            self._check_executable(action)
            if self.policy.requires_approval(action):
                if request_id:
                    ref = f"request {request_id[:32]}: "
                self._require_approval(action, payload, request_id)
            if action == "notify_n8n":
                return await self._notify_n8n(payload, ref)
            if action == "log_event":
                message = payload.get("message", "")
                self.audit.record(action, "success", message)
                return {"status": "ok", "action": action}
            raise ValueError(f"Unknown registered action: {action}")
        except ApprovalRequired as exc:
            self.audit.record(action, "approval_requested", f"request {exc.request_id}")
            raise
        except ApprovalError as exc:
            self.audit.record(action, "denied", ref + str(exc))
            raise
        except Exception as exc:
            self.audit.record(action, "error", ref + str(exc))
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
        subject = self._approval_subject(action, payload)
        if not request_id:
            raise ApprovalRequired(self.approvals.create(action, subject))
        self.approvals.consume(request_id, action, subject)

    def _approval_subject(self, action: str, payload: dict[str, str]) -> dict[str, str]:
        """What a person approves: the message, and what running it will really do."""
        subject = {**payload, "mode": self.config.mode}
        if action == "notify_n8n":
            url = self.config.n8n_webhook_url if self.config.mode == "live" else None
            subject["destination"] = "nowhere (simulation)"
            if url:
                # Host for the reader, fingerprint for the binding; the path may hold a token.
                fingerprint = hashlib.sha256(url.encode()).hexdigest()[:12]
                subject["destination"] = f"{urlsplit(url).hostname} #{fingerprint}"
        return subject

    async def _notify_n8n(self, payload: dict[str, str], ref: str) -> dict[str, str]:
        done = {"action": "notify_n8n", "mode": self.config.mode}
        if self.config.mode != "live":
            self.audit.record("notify_n8n", "dry_run", ref + "Simulated; nothing was sent")
            return {"status": "dry_run", **done}

        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.post(self.config.n8n_webhook_url, json=payload)
                response.raise_for_status()
        except (httpx.HTTPError, httpx.InvalidURL):
            # HTTP exception text can include a private webhook URL or query token.
            raise RuntimeError("n8n webhook delivery failed") from None
        self.audit.record("notify_n8n", "success", ref + "Webhook delivered")
        return {"status": "sent", **done}
