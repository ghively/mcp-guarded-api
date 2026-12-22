"""End-to-end tests through a real MCP client, with the server in-process."""

import mcp_types as types
import pytest
from mcp import Client

from guarded_api.api_client import ApiClient
from guarded_api.guard import ConfirmationStore, Policy
from guarded_api.mock_service import MockService
from guarded_api.server import build_server

pytestmark = pytest.mark.anyio


async def call(client, tool, args):
    r = await client.call_tool(tool, args)
    if r.is_error:
        return False, r.content[0].text
    data = r.structured_content
    if isinstance(data, dict) and set(data) == {"result"}:
        data = data["result"]
    return True, data


@pytest.fixture
def api(mock):
    return ApiClient(mock.url)


async def approve(context, params):
    """A host that can ask the user, and the user says yes."""
    return types.ElicitResult(action="accept", content={"approve": True})


@pytest.fixture
async def client(api):
    async with Client(build_server(api), elicitation_callback=approve) as c:
        yield c


# ---- the contract the agent sees ---------------------------------------
async def test_tool_list_and_annotations(client):
    tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == {
        "list_tickets",
        "get_ticket",
        "list_projects",
        "create_ticket",
        "delete_ticket",
        "delete_project",
        "confirm_action",
    }
    for name in ("list_tickets", "get_ticket", "list_projects"):
        assert tools[name].annotations.read_only_hint is True
    assert tools["confirm_action"].annotations.destructive_hint is True
    # Input rules are published in the schema, so the agent can see them up front.
    schema = tools["get_ticket"].input_schema["properties"]["ticket_id"]
    assert schema["pattern"] == r"^TCK-[0-9]{4,6}$"
    assert tools["list_tickets"].input_schema["properties"]["limit"]["maximum"] == 50


# ---- safe calls ---------------------------------------------------------
async def test_safe_read_succeeds(client):
    ok, data = await call(client, "list_tickets", {"status": "open", "project": "PRJ-WEB"})
    assert ok and data["total"] == 3


async def test_create_ticket_succeeds(client, api):
    ok, data = await call(client, "create_ticket", {"title": "  Fix the thing  ", "project": "PRJ-WEB"})
    assert ok and data["title"] == "Fix the thing" and data["priority"] == "medium"
    assert api.get_ticket(data["id"])["project"] == "PRJ-WEB"


# ---- input checks -------------------------------------------------------
@pytest.mark.parametrize(
    "tool,args",
    [
        ("get_ticket", {"ticket_id": "../admin"}),
        ("get_ticket", {"ticket_id": "TCK-1"}),
        ("list_tickets", {"limit": 0}),
        ("list_tickets", {"limit": 51}),
        ("list_tickets", {"status": "deleted"}),
        ("create_ticket", {"title": "ab", "project": "PRJ-WEB"}),
        ("create_ticket", {"title": "x" * 121, "project": "PRJ-WEB"}),
        ("create_ticket", {"title": "line\nbreak", "project": "PRJ-WEB"}),
        ("create_ticket", {"title": "<b>bold</b>", "project": "PRJ-WEB"}),
        ("create_ticket", {"title": "Fine title", "project": "prj-web"}),
        ("create_ticket", {"title": "Fine title", "project": "PRJ-WEB", "priority": "urgent"}),
        ("delete_project", {"project_id": "PRJ-WEB; DROP TABLE"}),
        ("delete_project", {"project_id": "PRJ-SANDBOX", "force": True}),
    ],
)
async def test_bad_input_is_rejected_before_the_api(client, api, tool, args):
    before = api.list_tickets(None, None, 100)["total"]
    ok, text = await call(client, tool, args)
    assert not ok, text
    assert api.list_tickets(None, None, 100)["total"] == before


async def test_unknown_ticket_is_a_clean_error(client):
    ok, text = await call(client, "get_ticket", {"ticket_id": "TCK-9999"})
    assert not ok and "Not found" in text


# ---- destructive calls --------------------------------------------------
async def test_delete_asks_first_and_deletes_nothing(client, api):
    ok, data = await call(client, "delete_project", {"project_id": "PRJ-SANDBOX"})
    assert ok and data["outcome"] == "confirmation_required"
    assert "6 tickets" in data["summary"]
    assert api.get_project("PRJ-SANDBOX")["ticket_count"] == 6


async def test_confirm_runs_the_action_once(client, api):
    _, ask = await call(client, "delete_ticket", {"ticket_id": "TCK-1001"})
    ok, done = await call(client, "confirm_action", {"confirmation_token": ask["confirmation_token"]})
    assert ok and done["outcome"] == "done"
    ok, _ = await call(client, "get_ticket", {"ticket_id": "TCK-1001"})
    assert not ok
    ok, text = await call(client, "confirm_action", {"confirmation_token": ask["confirmation_token"]})
    assert not ok and "already used" in text


async def test_protected_project_is_denied(client, api):
    ok, data = await call(client, "delete_project", {"project_id": "PRJ-BILLING"})
    assert ok and data["outcome"] == "denied" and "confirmation_token" not in data
    assert api.get_project("PRJ-BILLING")["ticket_count"] == 9


async def test_ticket_in_protected_project_is_denied(client):
    ok, data = await call(client, "delete_ticket", {"ticket_id": "TCK-1008"})  # a billing ticket
    assert ok and data["outcome"] == "denied"


async def test_too_many_records_is_denied(client):
    ok, data = await call(client, "delete_project", {"project_id": "PRJ-WEB"})  # 9 tickets + project
    assert ok and data["outcome"] == "denied" and "over the limit" in data["reason"]


async def test_forged_token_is_rejected(client):
    ok, text = await call(client, "confirm_action", {"confirmation_token": "made-up-token-123"})
    assert not ok and "Unknown" in text


async def test_policy_is_checked_again_at_confirm_time(client, api):
    _, ask = await call(client, "delete_project", {"project_id": "PRJ-SANDBOX"})  # 7 records: allowed
    for i in range(3):  # the project grows past the limit before anyone confirms
        api.create_ticket(f"Late ticket {i}", "PRJ-SANDBOX", "low")
    ok, data = await call(client, "confirm_action", {"confirmation_token": ask["confirmation_token"]})
    assert ok and data["outcome"] == "denied" and "over the limit" in data["reason"]
    assert api.get_project("PRJ-SANDBOX")["ticket_count"] == 9


async def test_expired_token_is_rejected(api):
    now = [0.0]
    store = ConfirmationStore(ttl_seconds=60, clock=lambda: now[0])
    async with Client(build_server(api, Policy(), store), elicitation_callback=approve) as c:
        _, ask = await call(c, "delete_ticket", {"ticket_id": "TCK-1001"})
        now[0] = 61
        ok, text = await call(c, "confirm_action", {"confirmation_token": ask["confirmation_token"]})
    assert not ok and "expired" in text
    assert api.get_ticket("TCK-1001")


# ---- rate limits --------------------------------------------------------
async def test_rate_limit_is_ridden_out():
    with MockService(rate_limit=3) as svc:
        api = ApiClient(svc.url)
        async with Client(build_server(api)) as c:
            results = [await call(c, "get_ticket", {"ticket_id": f"TCK-{1001 + i}"}) for i in range(7)]
    assert all(ok for ok, _ in results)
    assert api.retries_used >= 1


async def test_persistent_rate_limit_becomes_a_clear_error():
    with MockService(rate_limit=0) as svc:
        api = ApiClient(svc.url, max_attempts=2, sleep=lambda s: None)
        async with Client(build_server(api)) as c:
            ok, text = await call(c, "list_projects", {})
    assert not ok and "rate limiting" in text
