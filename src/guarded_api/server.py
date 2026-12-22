"""The MCP server: agent-facing tools for the service desk API, with guard rails.

Tools, from harmless to dangerous:

  list_tickets, get_ticket, list_projects   read only, run straight away
  create_ticket                             adds a record, runs straight away
  delete_ticket, delete_project             destructive: never run on the first call.
                                            They return a summary and a one-time token,
                                            or a refusal if policy forbids the action.
  confirm_action                            runs a destructive action from its token

Every argument has a type and limits in the tool's input schema, so the agent
sees the rules up front and a bad call is rejected before it reaches the API.

Run over stdio (what MCP hosts such as Claude Desktop or MCP Inspector launch):
    MOCK_API_URL=http://127.0.0.1:8080 python -m guarded_api.server
"""

# No `from __future__ import annotations`: the confirm tool's `Resolve(...)` marker
# names a function local to build_server, so annotations must be evaluated eagerly.
import os
from typing import Annotated, Any

import anyio
from mcp.server.elicitation import AcceptedElicitation, ElicitationResult
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp_types import ToolAnnotations
from pydantic import Field

from .api_client import ApiClient, ApiError, NotFound, RateLimited, Unreachable
from .guard import ConfirmationError, ConfirmationStore, DeletionBudget, PendingAction, Policy, audit, audit_after
from .models import (
    ConfirmationRequired,
    Denied,
    Done,
    Priority,
    Project,
    ProjectId,
    Status,
    Ticket,
    TicketId,
    TicketList,
    Title,
    UserApproval,
)

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
ADDITIVE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
ASKS_FIRST = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False
)  # only issues a token; changes nothing
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)

INSTRUCTIONS = """Tools for a service desk API (tickets grouped into projects).
Reads and ticket creation run immediately. Deletions never run on the first call:
they return a summary and a confirmation token. Show the summary to the user and
only call confirm_action after the user agrees. Some deletions are refused by
policy no matter what; do not try to work around a refusal."""


class NotProcessed(ToolError):
    """The API answered that it did not carry out the request."""


class StrictMCPServer(MCPServer):
    """Refuses arguments a tool doesn't declare, instead of silently dropping them.

    An agent that passes {"ticket_id": ..., "force": true} should learn that
    "force" means nothing here, not believe it was honored.
    """

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        known = {t.name: set(t.input_schema.get("properties", {})) for t in await self.list_tools()}
        if name in known and (extra := sorted(set(arguments) - known[name])):
            audit("rejected", tool=name, reason="unknown arguments", arguments=extra)
            raise ToolError(f"Unknown argument(s) for {name}: {', '.join(extra)}")
        return await super().call_tool(name, arguments, context)


def build_server(api: ApiClient, policy: Policy | None = None, store: ConfirmationStore | None = None) -> MCPServer:
    policy = policy or Policy()
    store = store or ConfirmationStore()
    budget = DeletionBudget(policy.hourly_budget)
    # One write at a time in this server: a create can't slip in between confirm's
    # final check and the delete, and two confirms can't both spend the same budget.
    write_lock = anyio.Lock()
    mcp = StrictMCPServer(name="guarded-service-desk", instructions=INSTRUCTIONS)

    async def call(fn, *args, write: bool = False):
        """Run a blocking API call off the event loop and turn API errors into tool errors."""
        request = getattr(fn, "__name__", "?")
        try:
            return await anyio.to_thread.run_sync(fn, *args)
        except RateLimited as exc:
            audit_after("rate_limited", detail=exc.detail)
            raise NotProcessed(f"The service is rate limiting us ({exc.detail}). Try again shortly.") from None
        except NotFound:
            audit_after("not_found", request=request, args=args)
            raise NotProcessed("Not found.") from None
        except ApiError as exc:
            unreachable = isinstance(exc, Unreachable)
            detail = {"detail": exc.detail} if unreachable else {}
            audit_after("api_error", request=request, args=args, status=exc.status, **detail)
            text = "The service can't be reached." if unreachable else f"The service returned an error ({exc.status})."
            if write and (unreachable or exc.status >= 500):
                text += " The change may or may not have happened: check before trying again."
            raise ToolError(text) from None

    def log_first(**fields: Any) -> None:
        """Log a write before it is sent. If that fails, nothing is sent."""
        if audit_after("executing", **fields):
            raise ToolError("The audit log can't be written, so nothing was changed.")

    async def delete(fn, target: str, records: int, **fields: Any) -> dict[str, Any]:
        """Log the delete, count it, then send it. The count stays unless the API said it did not process it."""
        log_first(**fields)
        spent = budget.spend(records)
        try:
            result = await call(fn, target, write=True)
        except NotProcessed:
            budget.refund(spent)
            raise
        return result if isinstance(result, dict) else {}

    async def project_tickets(project_id: str) -> list[str] | None:
        """The IDs of every ticket in a project, sorted; None if there are too many to list."""
        data = await call(api.list_tickets, None, project_id, 50)
        ids = sorted(t["id"] for t in data["items"])
        return ids if len(ids) == data["total"] else None

    NO_ELICITATION = "host cannot ask the user"

    async def user_answer(confirmation_token: str, ctx: Context) -> Elicit[UserApproval] | str:
        """Ask the user directly through the host (MCP elicitation) before a delete, if the host can.

        This runs before confirm_action's body, on every protocol version: older ones
        send elicitation/create mid-call, newer ones return input_required and resume.
        It only peeks at the token; the body still checks and uses it.
        """
        pending = store.peek(confirmation_token)
        caps = ctx.client_capabilities
        if pending is None or caps is None or caps.elicitation is None:
            return NO_ELICITATION
        return Elicit(f"{pending.summary} Approve?", UserApproval)

    def who_confirmed(answer: ElicitationResult[UserApproval], pending: PendingAction) -> str | Denied:
        data = answer.data if isinstance(answer, AcceptedElicitation) else None
        if isinstance(data, UserApproval) and data.approve:
            return "user"
        if data == NO_ELICITATION:
            if policy.require_user_confirmation:
                audit("denied", tool="confirm_action", action=pending.action, reason=NO_ELICITATION)
                return Denied(
                    action=pending.action,
                    reason="This host cannot ask the user directly (no MCP elicitation) and the server requires it "
                    "(GUARD_REQUIRE_USER_CONFIRMATION). Nothing was deleted.",
                )
            audit("confirmed_without_user", action=pending.action, params=pending.params)
            return "agent_token_only"
        audit("user_declined", action=pending.action, params=pending.params)
        return Denied(action=pending.action, reason="The user did not approve it. Nothing was deleted.")

    # ---- read-only ---------------------------------------------------
    @mcp.tool(annotations=READ_ONLY)
    async def list_tickets(
        status: Status | None = None,
        project: ProjectId | None = None,
        limit: Annotated[int, Field(ge=1, le=50)] = 10,
    ) -> TicketList:
        """List tickets, optionally filtered by status and project (at most 50)."""
        data = await call(api.list_tickets, status.value if status else None, project, limit)
        audit("ok", tool="list_tickets", count=len(data["items"]))
        return TicketList.model_validate(data)

    @mcp.tool(annotations=READ_ONLY)
    async def get_ticket(ticket_id: TicketId) -> Ticket:
        """Get one ticket by its ID, for example TCK-1001."""
        data = await call(api.get_ticket, ticket_id)
        audit("ok", tool="get_ticket", ticket_id=ticket_id)
        return Ticket.model_validate(data)

    @mcp.tool(annotations=READ_ONLY)
    async def list_projects() -> list[Project]:
        """List projects with how many tickets each holds."""
        data = await call(api.list_projects)
        audit("ok", tool="list_projects")
        return [Project.model_validate(p) for p in data["items"]]

    # ---- additive write ----------------------------------------------
    @mcp.tool(annotations=ADDITIVE)
    async def create_ticket(title: Title, project: ProjectId, priority: Priority = Priority.medium) -> Ticket:
        """Create a ticket in a project. Title: 3 to 120 plain characters."""
        async with write_lock:
            log_first(tool="create_ticket", project=project)
            data = await call(api.create_ticket, title, project, priority.value, write=True)
        audit_after("ok", tool="create_ticket", ticket_id=data["id"], project=project)
        return Ticket.model_validate(data)

    # ---- destructive: ask first ---------------------------------------
    @mcp.tool(annotations=ASKS_FIRST)
    async def delete_ticket(ticket_id: TicketId) -> ConfirmationRequired | Denied:
        """Ask to delete a ticket. Returns a confirmation token; nothing is deleted yet."""
        ticket = await call(api.get_ticket, ticket_id)
        if reason := policy.check_delete_ticket(ticket):
            audit("denied", tool="delete_ticket", ticket_id=ticket_id, reason=reason)
            return Denied(action=f"delete_ticket {ticket_id}", reason=reason)
        if reason := budget.check(1):
            audit("denied", tool="delete_ticket", ticket_id=ticket_id, reason=reason)
            return Denied(action=f"delete_ticket {ticket_id}", reason=reason)
        summary = f"Delete ticket {ticket_id} ('{ticket['title']}') from {ticket['project']}. This cannot be undone."
        token = store.issue("delete_ticket", {"ticket_id": ticket_id}, summary)
        audit("confirmation_required", tool="delete_ticket", ticket_id=ticket_id)
        return _ask(f"delete_ticket {ticket_id}", summary, token, store.ttl_seconds)

    @mcp.tool(annotations=ASKS_FIRST)
    async def delete_project(project_id: ProjectId) -> ConfirmationRequired | Denied:
        """Ask to delete a project and all its tickets. Returns a confirmation token or a refusal."""
        project = await call(api.get_project, project_id)
        reason = policy.check_delete_project(project_id, project["ticket_count"])
        ids = None if reason else await project_tickets(project_id)
        if not reason and ids is None:
            reason = f"{project_id} has too many tickets to list and check, so it can't be deleted here."
        reason = reason or budget.check(len(ids) + 1)
        if reason:
            audit("denied", tool="delete_project", project_id=project_id, reason=reason)
            return Denied(action=f"delete_project {project_id}", reason=reason)
        summary = (
            f"Delete project {project_id} ('{project['name']}') and its {len(ids)} tickets. This cannot be undone."
        )
        # The token carries the exact tickets the user was told about. If that set
        # changes before confirm, the delete is refused rather than taking more.
        token = store.issue("delete_project", {"project_id": project_id, "ticket_ids": ids}, summary)
        audit("confirmation_required", tool="delete_project", project_id=project_id)
        return _ask(f"delete_project {project_id}", summary, token, store.ttl_seconds)

    @mcp.tool(annotations=DESTRUCTIVE)
    async def confirm_action(
        confirmation_token: Annotated[str, Field(min_length=10, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")],
        answer: Annotated[ElicitationResult[UserApproval], Resolve(user_answer)],
    ) -> Done | Denied:
        """Carry out a destructive action the user has approved, using its confirmation token."""
        try:
            pending = store.redeem(confirmation_token)
        except ConfirmationError as exc:
            audit("confirm_rejected", reason=str(exc))
            raise ToolError(str(exc)) from None

        confirmed_by = who_confirmed(answer, pending)
        if isinstance(confirmed_by, Denied):
            return confirmed_by

        def deny(target: str, reason: str) -> Denied:
            audit("denied", tool="confirm_action", action=pending.action, reason=reason)
            return Denied(action=f"{pending.action} {target}", reason=reason)

        fields = {
            "tool": "confirm_action",
            "action": pending.action,
            "params": pending.params,
            "confirmed_by": confirmed_by,
        }
        # Check again: the world may have changed since the token was issued.
        async with write_lock:
            if pending.action == "delete_ticket":
                tid = pending.params["ticket_id"]
                if reason := policy.check_delete_ticket(await call(api.get_ticket, tid)) or budget.check(1):
                    return deny(tid, reason)
                result = await delete(api.delete_ticket, tid, 1, **fields)
            elif pending.action == "delete_project":
                pid = pending.params["project_id"]
                project = await call(api.get_project, pid)
                if reason := policy.check_delete_project(pid, project["ticket_count"]):
                    return deny(pid, reason)
                ids = await project_tickets(pid)
                if ids != pending.params["ticket_ids"]:
                    shown, now = len(pending.params["ticket_ids"]), project["ticket_count"]
                    return deny(
                        pid,
                        f"{pid} changed since it was approved: the user was told {shown} tickets, it now has "
                        f"{now} (or different ones). Nothing was deleted; ask again to see the new summary.",
                    )
                if reason := budget.check(len(ids) + 1):
                    return deny(pid, reason)
                result = await delete(api.delete_project, pid, len(ids) + 1, **fields)
                more = result.get("tickets_deleted", 0)
                if isinstance(more, int) and more > len(ids):  # another API client added tickets just before
                    budget.spend(more - len(ids))
            else:  # pragma: no cover - the store only ever holds the two actions above
                raise ToolError("Unknown action.")
        warning = audit_after("done", **fields)
        return Done(action=pending.action, result=result, confirmed_by=confirmed_by, warning=warning)

    return mcp


def _ask(action: str, summary: str, token: str, ttl: int) -> ConfirmationRequired:
    return ConfirmationRequired(
        action=action,
        summary=summary,
        confirmation_token=token,
        expires_in_seconds=ttl,
        how_to_proceed="Show this summary to the user. If they approve, call confirm_action with the token.",
    )


def main() -> None:
    try:
        api = ApiClient(
            os.environ.get("MOCK_API_URL", "http://127.0.0.1:8080"),
            on_retry=lambda method, path, wait, attempt: audit_after(
                "rate_limit_retry", request=f"{method} {path}", wait_seconds=wait, attempt=attempt
            ),
        )
        policy = Policy.from_env()
        audit(
            "policy_loaded",
            protected_projects=sorted(policy.protected_projects),
            max_blast_radius=policy.max_blast_radius,
            max_deletes_per_hour=policy.hourly_budget,
            require_user_confirmation=policy.require_user_confirmation,
        )
    except (ValueError, OSError) as exc:
        audit_after("startup_refused", reason=str(exc))
        raise SystemExit(f"guarded-api: refusing to start: {exc}") from None
    build_server(api, policy).run("stdio")


if __name__ == "__main__":
    main()
