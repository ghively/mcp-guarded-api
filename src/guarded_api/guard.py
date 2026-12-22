"""The guard rails between an agent and the API.

Two pieces:

* Policy: hard rules that no confirmation can override. Protected projects
  can never be deleted through this server, and a single action may not
  delete more than a set number of records (its "blast radius").
* ConfirmationStore: destructive actions are never done on the first call.
  The first call returns a summary and a one-time token bound to the exact
  action and arguments. Only a second call with that token does the work.
  Tokens expire, work once, and cannot be pointed at different arguments.

Every decision this server makes is written to an audit log (JSON lines on stderr, and to a
file if GUARD_AUDIT_LOG is set). Stdout is left alone because the MCP stdio
transport uses it.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

PROJECT_ID = re.compile(r"PRJ-[A-Z]{2,12}")


@dataclass(frozen=True)
class Policy:
    protected_projects: frozenset[str] = frozenset({"PRJ-BILLING"})
    max_blast_radius: int = 8  # most records one action may delete
    # Most records this server may delete per hour, so a refused delete can't be
    # split into many small ones. None means "same as max_blast_radius".
    max_deletes_per_hour: int | None = None
    # If true (the default), a delete runs only when the host can ask the user directly (MCP
    # elicitation). If false, a host without elicitation falls back to the token alone, so
    # whoever holds the token can delete.
    require_user_confirmation: bool = True

    @property
    def hourly_budget(self) -> int:
        return self.max_blast_radius if self.max_deletes_per_hour is None else self.max_deletes_per_hour

    @classmethod
    def from_env(cls) -> Policy:
        """Read settings. A bad value stops the server rather than quietly dropping a protection.

        GUARD_PROTECTED_PROJECTS adds to the default protected project; it never replaces it."""
        protected = cls.protected_projects
        raw = os.environ.get("GUARD_PROTECTED_PROJECTS")
        if raw is not None:
            entries = [p.strip() for p in raw.split(",")]
            bad = [p for p in entries if not PROJECT_ID.fullmatch(p)]
            if bad or not entries:
                raise ValueError(
                    f"GUARD_PROTECTED_PROJECTS must be comma-separated project IDs like PRJ-BILLING; got {raw!r}"
                )
            protected = protected | frozenset(entries)
        radius = _positive_int("GUARD_MAX_BLAST_RADIUS", cls.max_blast_radius)
        budget = _positive_int("GUARD_MAX_DELETES_PER_HOUR", radius)
        strict = os.environ.get("GUARD_REQUIRE_USER_CONFIRMATION", "true").strip().lower()
        if strict not in ("true", "false", "1", "0"):
            raise ValueError(f"GUARD_REQUIRE_USER_CONFIRMATION must be true or false; got {strict!r}")
        return cls(
            protected_projects=protected,
            max_blast_radius=radius,
            max_deletes_per_hour=budget,
            require_user_confirmation=strict in ("true", "1"),
        )

    def check_delete_project(self, project_id: str, ticket_count: int) -> str | None:
        """Return a reason to refuse, or None if allowed (after confirmation)."""
        if project_id in self.protected_projects:
            return f"{project_id} is a protected project and cannot be deleted through this server."
        if ticket_count + 1 > self.max_blast_radius:
            return (
                f"Deleting {project_id} would remove {ticket_count} tickets plus the project, "
                f"which is over the limit of {self.max_blast_radius} records per action."
            )
        return None

    def check_delete_ticket(self, ticket: dict[str, Any]) -> str | None:
        if ticket.get("project") in self.protected_projects:
            return f"{ticket['id']} belongs to protected project {ticket['project']} and cannot be deleted here."
        return None


def _positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    if not re.fullmatch(r"[0-9]{1,6}", raw.strip()) or int(raw) < 1:
        raise ValueError(f"{name} must be a whole number of 1 or more; got {raw!r}")
    return int(raw)


@dataclass
class DeletionBudget:
    """Records deleted in the last hour, across all calls in this server process.

    Each delete is counted before it is sent, and stays counted if its outcome is unknown."""

    limit: int
    window_seconds: float = 3600.0
    clock: Callable[[], float] = time.monotonic
    _spent: list[tuple[float, int]] = field(default_factory=list)

    def used(self) -> int:
        cutoff = self.clock() - self.window_seconds
        self._spent = [(t, n) for t, n in self._spent if t > cutoff]
        return sum(n for _, n in self._spent)

    def check(self, records: int) -> str | None:
        used = self.used()
        if used + records > self.limit:
            return (
                f"This would delete {records} record(s); {used} were already deleted in the last hour "
                f"(or may have been), and the limit is {self.limit} per hour. Splitting a large delete into small ones "
                f"does not get around the per-action limit."
            )
        return None

    def spend(self, records: int) -> tuple[float, int]:
        entry = (self.clock(), records)
        self._spent.append(entry)
        return entry

    def refund(self, entry: tuple[float, int]) -> None:
        """Give back a spend, only when the API said it did not process the request."""
        if entry in self._spent:
            self._spent.remove(entry)


class ConfirmationError(Exception):
    pass


@dataclass
class PendingAction:
    action: str
    params: dict[str, Any]
    summary: str
    expires_at: float


@dataclass
class ConfirmationStore:
    ttl_seconds: int = 120
    clock: Callable[[], float] = time.monotonic
    _pending: dict[str, PendingAction] = field(default_factory=dict)

    def issue(self, action: str, params: dict[str, Any], summary: str) -> str:
        self._expire_old()
        token = secrets.token_urlsafe(16)
        self._pending[token] = PendingAction(action, dict(params), summary, self.clock() + self.ttl_seconds)
        return token

    def redeem(self, token: str) -> PendingAction:
        """Use a token once. The arguments come from the store, not the caller."""
        pending = self._pending.pop(token, None)  # single use: gone even if expired
        if pending is None:
            raise ConfirmationError("Unknown or already used confirmation token.")
        if self.clock() > pending.expires_at:
            raise ConfirmationError("Confirmation token expired. Ask for the action again.")
        return pending

    def peek(self, token: str) -> PendingAction | None:
        """Look at a live token without using it up."""
        pending = self._pending.get(token)
        return pending if pending is not None and self.clock() <= pending.expires_at else None

    def _expire_old(self) -> None:
        now = self.clock()
        for t in [t for t, p in self._pending.items() if now > p.expires_at]:
            del self._pending[t]


def audit(event: str, **fields: Any) -> None:
    record = {"ts": round(time.time(), 3), "event": event, **fields}
    line = json.dumps(record, default=str)
    print(line, file=sys.stderr, flush=True)
    path = os.environ.get("GUARD_AUDIT_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def audit_after(event: str, **fields: Any) -> str | None:
    """Log something that already happened. Returns a warning instead of raising if it can't be written."""
    try:
        audit(event, **fields)
    except OSError as exc:
        return f"This could not be written to the audit log ({type(exc).__name__})."
    return None
