"""Typed inputs and outputs for every operation.

Each tool argument is checked here before anything reaches the API: IDs must
match the service's format, free text has length limits and no control
characters, and enums only accept known values. A bad call never leaves the
MCP server.
"""

from __future__ import annotations

import unicodedata
from enum import Enum
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, StringConstraints

TicketId = Annotated[str, StringConstraints(pattern=r"^TCK-[0-9]{4,6}$")]
ProjectId = Annotated[str, StringConstraints(pattern=r"^PRJ-[A-Z]{2,12}$")]


def _clean_text(value: str) -> str:
    # Cc: control characters, DEL, U+0085. Cf: invisible format characters such as
    # zero-width spaces and the bidi override U+202E. Zl, Zp: line and paragraph separators.
    if any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") for c in value):
        raise ValueError("must not contain control characters, newlines or invisible formatting characters")
    if "<" in value or ">" in value:
        raise ValueError("must not contain angle brackets")
    return value


Title = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=3, max_length=120),
    AfterValidator(_clean_text),
]


class Status(str, Enum):
    open = "open"
    in_progress = "in_progress"
    closed = "closed"


class Priority(str, Enum):
    low = "low"
    medium = "medium"
    high = "high"


class Ticket(BaseModel):
    id: str
    title: str
    project: str
    status: str
    priority: str


class TicketList(BaseModel):
    items: list[Ticket]
    total: int


class Project(BaseModel):
    id: str
    name: str
    owner: str
    ticket_count: int


class ConfirmationRequired(BaseModel):
    """Returned instead of doing a destructive action."""

    outcome: Literal["confirmation_required"] = "confirmation_required"
    action: str
    summary: str
    confirmation_token: str
    expires_in_seconds: int
    how_to_proceed: str


class Denied(BaseModel):
    """Returned when policy forbids an action, confirmed or not."""

    outcome: Literal["denied"] = "denied"
    action: str
    reason: str


class Done(BaseModel):
    outcome: Literal["done"] = "done"
    action: str
    result: dict
    # "user": the host asked the user directly and they said yes (MCP elicitation).
    # "agent_token_only": the host can't ask the user, so only the agent's own call confirmed it.
    confirmed_by: Literal["user", "agent_token_only"]
    warning: str | None = None  # set if the delete ran but the audit log could not be written afterwards


class UserApproval(BaseModel):
    """The form the host shows the user before a delete runs."""

    approve: bool = False
