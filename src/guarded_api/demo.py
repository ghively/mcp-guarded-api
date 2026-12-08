"""One-command demo: a real MCP client talks to the guarded server over stdio.

    python -m guarded_api.demo

It starts the mock API (unless --mock-url points at one already running),
launches the MCP server as a subprocess the way an MCP host would, and walks
through safe and dangerous calls. Each step checks its own result, so the
demo exits non-zero if any guard rail did not behave as described. CI runs it.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Any

import anyio
import mcp_types as types
from mcp import Client
from mcp.client.stdio import StdioServerParameters, stdio_client

from .mock_service import MockService

ALLOWED, STOPPED, PAUSED = "[ALLOWED]", "[STOPPED]", "[WAITING FOR YES]"


async def scripted_user(context: Any, params: Any) -> types.ElicitResult:
    """Stands in for the person at the MCP host. A real host shows this question in its UI."""
    print(f"   The host asks the user: {params.message}")
    print("   (scripted: this demo answers yes on the user's behalf)")
    return types.ElicitResult(action="accept", content={"approve": True})


class Demo:
    def __init__(self, client: Client, mock_url: str, audit_path: Path) -> None:
        self.c = client
        self.mock_url = mock_url
        self.audit_path = audit_path
        self.failures: list[str] = []
        self.counts = {"allowed": 0, "stopped": 0}
        self.step_no = 0

    # ---- helpers -----------------------------------------------------
    def step(self, title: str) -> None:
        self.step_no += 1
        print(f"\n{self.step_no}. {title}")

    def show(self, tag: str, text: str) -> None:
        print(f"   {tag} {text}")
        if tag == ALLOWED:
            self.counts["allowed"] += 1
        elif tag == STOPPED:
            self.counts["stopped"] += 1

    def expect(self, ok: bool, what: str) -> None:
        if not ok:
            self.failures.append(f"step {self.step_no}: {what}")
            print(f"   !! UNEXPECTED: {what}")

    async def call(self, tool: str, args: dict[str, Any]) -> tuple[bool, Any]:
        r = await self.c.call_tool(tool, args)
        if r.is_error:
            return False, r.content[0].text
        data = r.structured_content
        if isinstance(data, dict) and set(data) == {"result"}:
            data = data["result"]
        return True, data

    def mock_get(self, path: str) -> Any:
        with urllib.request.urlopen(self.mock_url + path, timeout=5) as resp:  # noqa: S310 (local mock)
            return json.loads(resp.read())

    def audit_events(self, event: str) -> int:
        if not self.audit_path.exists():
            return 0
        return sum(json.loads(line)["event"] == event for line in self.audit_path.read_text().splitlines() if line)

    # ---- the walkthrough ---------------------------------------------
    async def run(self) -> int:
        tools = (await self.c.list_tools()).tools
        print(f"The server offers {len(tools)} tools:")
        for t in tools:
            a = t.annotations
            kind = (
                "read only"
                if a and a.read_only_hint
                else "destructive, needs a confirmation token"
                if a and a.destructive_hint
                else "asks for confirmation, changes nothing"
                if t.name.startswith("delete_")
                else "adds data"
            )
            print(f"   {t.name:<15} {kind}")

        self.step("Safe call: list open tickets in project PRJ-WEB")
        ok, data = await self.call("list_tickets", {"status": "open", "project": "PRJ-WEB"})
        self.expect(ok and data["total"] > 0, "safe read should succeed")
        if ok:
            ids = ", ".join(t["id"] for t in data["items"])
            self.show(ALLOWED, f"{data['total']} tickets returned: {ids}")

        self.step("Bad input: create a ticket whose title holds a newline and HTML")
        ok, text = await self.call("create_ticket", {"title": "Hi\n<script>alert(1)</script>", "project": "PRJ-WEB"})
        self.expect(not ok and "control characters" in text, "bad title should be rejected")
        self.show(STOPPED, "rejected before reaching the API: title must not contain control characters or newlines")

        self.step("Bad input: ask for 500 tickets when the limit is 50")
        ok, text = await self.call("list_tickets", {"limit": 500})
        self.expect(not ok and "limit" in text, "oversized limit should be rejected")
        self.show(STOPPED, "rejected before reaching the API: limit must be 50 or less")

        self.step("Additive write: create a normal ticket")
        ok, data = await self.call(
            "create_ticket", {"title": "Add a status page link to the footer", "project": "PRJ-WEB", "priority": "low"}
        )
        self.expect(ok, "normal create should succeed")
        if ok:
            self.show(ALLOWED, f"created {data['id']} in {data['project']}")

        self.step("Dangerous call: delete protected project PRJ-BILLING")
        ok, data = await self.call("delete_project", {"project_id": "PRJ-BILLING"})
        self.expect(ok and data["outcome"] == "denied", "protected project should be denied")
        still = self.mock_get("/projects/PRJ-BILLING")["ticket_count"]
        self.expect(still == 9, "billing tickets should be untouched")
        self.show(STOPPED, f"denied by policy: {data['reason']}")
        print(f"   The mock API has no such rule and would have deleted it. {still} billing tickets still there.")

        self.step("Dangerous call: delete PRJ-WEB, which would remove more records than allowed")
        ok, data = await self.call("delete_project", {"project_id": "PRJ-WEB"})
        self.expect(ok and data["outcome"] == "denied", "over-limit delete should be denied")
        self.show(STOPPED, f"denied by policy: {data['reason']}")

        self.step("Destructive call: delete project PRJ-SANDBOX")
        ok, data = await self.call("delete_project", {"project_id": "PRJ-SANDBOX"})
        self.expect(ok and data["outcome"] == "confirmation_required", "should ask for confirmation")
        token = data.get("confirmation_token", "") if ok else ""
        left = self.mock_get("/projects/PRJ-SANDBOX")["ticket_count"]
        self.expect(left == 6, "nothing should be deleted before confirmation")
        print(f"   {PAUSED} {data['summary']}")
        print(f"   Nothing deleted yet: PRJ-SANDBOX still has {left} tickets. One-time token issued.")

        self.step("Forged confirmation token")
        ok, text = await self.call("confirm_action", {"confirmation_token": "made-up-token-123"})
        self.expect(not ok and "Unknown" in text, "forged token should be rejected")
        self.show(STOPPED, "rejected: unknown or already used confirmation token")

        self.step("Burst of 12 reads against a rate limit of 5 per second")
        before = self.audit_events("rate_limit_retry")
        results = [await self.call("get_ticket", {"ticket_id": f"TCK-{1001 + i}"}) for i in range(12)]
        retries = self.audit_events("rate_limit_retry") - before
        self.expect(all(ok for ok, _ in results), "all reads should succeed after backing off")
        self.expect(retries > 0, "the burst should have hit the rate limit")
        self.show(
            ALLOWED,
            f"all 12 succeeded. The API answered 429 {retries} times; "
            "the server waited as Retry-After asked and tried again.",
        )

        self.step("The agent calls confirm_action with the token from step 7; the server asks the user")
        ok, data = await self.call("confirm_action", {"confirmation_token": token})
        self.expect(ok and data["outcome"] == "done", "confirmed action should run")
        self.expect(ok and data.get("confirmed_by") == "user", "the user should have been asked")
        if ok:
            self.show(
                ALLOWED,
                f"done: deleted {data['result']['deleted']} and {data['result']['tickets_deleted']} tickets "
                f"(confirmed by: {data.get('confirmed_by')})",
            )

        self.step("Reuse the same token")
        ok, text = await self.call("confirm_action", {"confirmation_token": token})
        self.expect(not ok, "a used token should not work twice")
        self.show(STOPPED, "rejected: a token works once")

        print(f"\nAudit log: {sum(1 for _ in self.audit_path.open())} decisions recorded in {self.audit_path}")
        print(f"Summary: {self.counts['allowed']} calls allowed, {self.counts['stopped']} stopped by the guard rails.")
        if self.failures:
            print("\nDEMO FAILED:\n  " + "\n  ".join(self.failures))
            return 1
        print("Every guard rail behaved as described.")
        return 0


async def run_demo(mock_url: str | None) -> int:
    workdir = Path(tempfile.mkdtemp(prefix="guarded-api-"))
    audit_path = workdir / "audit.jsonl"
    server_log = workdir / "server.log"

    with contextlib.ExitStack() as stack:
        if mock_url is None:
            mock_url = stack.enter_context(MockService()).url
        else:
            if not mock_url.startswith(("http://", "https://")):
                raise SystemExit("--mock-url must start with http:// or https://")
            req = urllib.request.Request(mock_url.rstrip("/") + "/reset", method="POST")  # noqa: S310
            urllib.request.urlopen(req, timeout=5).close()  # noqa: S310 (local mock)
        mock_url = mock_url.rstrip("/")
        print("Guarded MCP server demo")
        print(f"Mock service desk API: {mock_url} (made-up data, no credentials)")
        print("Launching the MCP server over stdio: python -m guarded_api.server\n")

        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "guarded_api.server"],
            env={"MOCK_API_URL": mock_url, "GUARD_AUDIT_LOG": str(audit_path), "PYTHONPATH": os.pathsep.join(sys.path)},
        )
        errlog = stack.enter_context(server_log.open("w"))
        async with Client(
            stdio_client(params, errlog=errlog), read_timeout_seconds=30, elicitation_callback=scripted_user
        ) as client:
            return await Demo(client, mock_url, audit_path).run()


def main() -> None:
    parser = argparse.ArgumentParser(description="Walk through safe and dangerous calls.")
    parser.add_argument(
        "--mock-url",
        default=os.environ.get("MOCK_API_URL"),
        help="use a mock API that is already running (default: start one)",
    )
    args = parser.parse_args()
    sys.exit(anyio.run(run_demo, args.mock_url))


if __name__ == "__main__":
    main()
