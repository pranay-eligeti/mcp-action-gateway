"""Audit log: in memory by default, append-only JSON lines when given a path."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path


@dataclass(frozen=True)
class AuditEvent:
    action: str
    status: str
    details: str
    timestamp: str


class AuditLog:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else None
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._events: list[AuditEvent] = []

    def record(self, action: str, status: str, details: str) -> None:
        event = AuditEvent(
            action=action,
            status=status,
            details=details,
            timestamp=datetime.now(timezone.utc).isoformat(),
        )
        if self.path:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(asdict(event)) + "\n")
        else:
            self._events.append(event)

    def list(self) -> list[AuditEvent]:
        if not self.path:
            return list(self._events)
        if not self.path.exists():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()
        return [AuditEvent(**json.loads(line)) for line in lines if line]
