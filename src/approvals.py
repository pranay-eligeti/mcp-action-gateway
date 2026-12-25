"""Human approval for consequential actions, decided outside the MCP protocol.

The model that calls a tool can only *ask*. A person decides with ``python -m src.approve``,
and the decision is signed with a key the model is never given. Every check fails closed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

MIN_KEY_LENGTH = 32
MAX_PENDING = 20
MAX_MESSAGE_LENGTH = 2000
DEFAULT_TTL_SECONDS = 600


class ApprovalError(PermissionError):
    """The action must not run."""


class ApprovalRequired(ApprovalError):
    """A new request was recorded and is waiting for a person."""

    def __init__(self, request_id: str) -> None:
        super().__init__(
            f"Approval required: request {request_id}. A person must run "
            f"`python -m src.approve approve {request_id}`; then call again with this "
            "request_id and the same message."
        )
        self.request_id = request_id


@dataclass(frozen=True)
class ApprovalRequest:
    id: str
    action: str
    payload: dict[str, str]
    status: str
    expires_at: float
    digest: str
    signature: str


def payload_digest(action: str, payload: Mapping[str, str]) -> str:
    canonical = json.dumps(
        {"action": action, "payload": dict(payload)}, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


class ApprovalStore:
    """Requests in SQLite, shared by the server and the person approving."""

    def __init__(
        self,
        state_dir: str | Path,
        key: str,
        *,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if len(key) < MIN_KEY_LENGTH:
            raise ValueError(f"Approval key must be at least {MIN_KEY_LENGTH} characters")
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.state_dir / "approvals.db"
        self.audit_path = self.state_dir / "audit.jsonl"
        self._key = key.encode()
        self.ttl_seconds = ttl_seconds
        self.clock = clock
        # Also refuses a spent request whose database row has been restored.
        self._spent: set[str] = set()
        with self._db() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS approvals ("
                "id TEXT PRIMARY KEY, action TEXT NOT NULL, payload TEXT NOT NULL, "
                "digest TEXT NOT NULL, status TEXT NOT NULL, expires_at REAL NOT NULL, "
                "signature TEXT NOT NULL DEFAULT '')"
            )

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> ApprovalStore | None:
        """Return ``None`` (approvals unavailable) unless both settings are usable."""
        state_dir = env.get("GATEWAY_STATE_DIR", "")
        key = env.get("GATEWAY_APPROVAL_KEY", "")
        if not state_dir or len(key) < MIN_KEY_LENGTH:
            return None
        return cls(state_dir, key)

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            with db:
                yield db

    def _sign(self, request_id: str, digest: str, expires_at: float) -> str:
        message = f"approved|{request_id}|{digest}|{expires_at!r}".encode()
        return hmac.new(self._key, message, hashlib.sha256).hexdigest()

    def create(self, action: str, payload: Mapping[str, str]) -> str:
        if any(len(value) > MAX_MESSAGE_LENGTH for value in payload.values()):
            raise ApprovalError(f"Message too long to review (limit {MAX_MESSAGE_LENGTH})")
        request_id = secrets.token_hex(8)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")  # count and insert under one write lock
            waiting = db.execute(
                "SELECT COUNT(*) FROM approvals WHERE status = 'pending' AND expires_at > ?",
                (self.clock(),),
            ).fetchone()[0]
            if waiting >= MAX_PENDING:
                raise ApprovalError("Refused: too many requests are already waiting for approval")
            db.execute(
                "INSERT INTO approvals (id, action, payload, digest, status, expires_at) "
                "VALUES (?, ?, ?, ?, 'pending', ?)",
                (
                    request_id,
                    action,
                    json.dumps(dict(payload)),
                    payload_digest(action, payload),
                    self.clock() + self.ttl_seconds,
                ),
            )
        return request_id

    def get(self, request_id: str) -> ApprovalRequest:
        with self._db() as db:
            row = db.execute("SELECT * FROM approvals WHERE id = ?", (request_id,)).fetchone()
        if row is None:
            raise ApprovalError("Unknown approval request")
        return ApprovalRequest(**{**dict(row), "payload": json.loads(row["payload"])})

    def pending(self) -> list[ApprovalRequest]:
        with self._db() as db:
            rows = db.execute(
                "SELECT id FROM approvals WHERE status = 'pending' AND expires_at > ? "
                "ORDER BY expires_at",
                (self.clock(),),
            ).fetchall()
        return [self.get(row["id"]) for row in rows]

    def decide(
        self, request_id: str, *, approve: bool, seen: ApprovalRequest | None = None
    ) -> None:
        """Record a person's decision. ``seen`` is what was displayed to them."""
        request = seen or self.get(request_id)
        if self.clock() >= request.expires_at:
            raise ApprovalError("Approval request expired")
        digest = payload_digest(request.action, request.payload)
        signature = self._sign(request_id, digest, request.expires_at) if approve else ""
        with self._db() as db:
            changed = db.execute(
                "UPDATE approvals SET status = ?, signature = ? "
                "WHERE id = ? AND status = 'pending'",
                ("approved" if approve else "rejected", signature, request_id),
            ).rowcount
        if changed != 1:
            raise ApprovalError("Request is not waiting for a decision")

    def consume(self, request_id: str, action: str, payload: Mapping[str, str]) -> None:
        """Spend an approval on exactly this action and payload, or raise."""
        request = self.get(request_id)
        if request_id in self._spent:
            raise ApprovalError("Approval was already used")
        if request.status != "approved":
            state = {"pending": "is still pending", "rejected": "was rejected"}
            raise ApprovalError(f"Approval {state.get(request.status, 'was already used')}")
        if self.clock() >= request.expires_at:
            raise ApprovalError("Approval expired")
        digest = payload_digest(action, payload)
        if digest != request.digest:
            raise ApprovalError("This does not match what was approved")
        if not hmac.compare_digest(
            request.signature, self._sign(request_id, digest, request.expires_at)
        ):
            raise ApprovalError("Approval signature is not valid")
        with self._db() as db:
            changed = db.execute(
                "UPDATE approvals SET status = 'used' WHERE id = ? AND status = 'approved'",
                (request_id,),
            ).rowcount
        if changed != 1:
            raise ApprovalError("Approval was already used")
        self._spent.add(request_id)
