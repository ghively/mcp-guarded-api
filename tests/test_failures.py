"""What the server does when the API, the audit log or the data fails it halfway."""

import json
import socket
import time

import anyio
import mcp_types as types
import pytest
from mcp import Client

from guarded_api import demo, server
from guarded_api.api_client import ApiClient
from guarded_api.guard import Policy
from guarded_api.server import build_server

pytestmark = pytest.mark.anyio

SANDBOX_RECORDS = 7  # 6 tickets and the project itself


async def approve(context, params):
    return types.ElicitResult(action="accept", content={"approve": True})


async def call(client, tool, args):
    r = await client.call_tool(tool, args)
    if r.is_error:
        return False, r.content[0].text
    data = r.structured_content
    if isinstance(data, dict) and set(data) == {"result"}:
        data = data["result"]
    return True, data


async def ask(client, tool, **args):
    ok, data = await call(client, tool, args)
    assert ok and data["outcome"] == "confirmation_required", data
    return {"confirmation_token": data["confirmation_token"]}


async def delete_ticket(client, ticket_id):
    return await call(client, "confirm_action", await ask(client, "delete_ticket", ticket_id=ticket_id))


@pytest.fixture
def api(mock):
    return ApiClient(mock.url)


@pytest.fixture
async def client(api):
    async with Client(build_server(api), elicitation_callback=approve) as c:
        yield c


@pytest.fixture
def log(tmp_path, monkeypatch):
    """The audit log file. Calling the fixture value returns the events written so far."""
    path = tmp_path / "audit.jsonl"
    monkeypatch.setenv("GUARD_AUDIT_LOG", str(path))
    return lambda: [json.loads(line) for line in path.read_text().splitlines()]


@pytest.fixture
def break_log(tmp_path, monkeypatch):
    return lambda: monkeypatch.setenv("GUARD_AUDIT_LOG", str(tmp_path / "missing" / "audit.jsonl"))


def reply_to_deletes(mock, monkeypatch, status, act=True):
    """Make the mock answer every DELETE with this status, after doing the delete (act) or without doing it."""
    handler = mock.httpd.RequestHandlerClass
    send, do_delete = handler._send, handler.do_DELETE
    if act:

        def changed(self, code, body, headers=None):
            send(self, status if self.command == "DELETE" else code, body, headers)

        monkeypatch.setattr(handler, "_send", changed)
    else:
        monkeypatch.setattr(handler, "do_DELETE", lambda self: send(self, status, {"error": "refused"}))
    return lambda: monkeypatch.setattr(handler, "do_DELETE", do_delete)


# ---- the hourly limit counts attempts, not only clean replies --------------
async def test_deletes_with_a_failed_reply_count_against_the_limit(client, api, mock, monkeypatch):
    reply_to_deletes(mock, monkeypatch, 500)
    web = [t["id"] for t in api.list_tickets(None, "PRJ-WEB", 50)["items"]]
    for ticket_id in web[:8]:
        ok, text = await delete_ticket(client, ticket_id)
        assert not ok and "may or may not have happened" in text
    ok, data = await call(client, "delete_ticket", {"ticket_id": web[8]})
    assert ok and data["outcome"] == "denied" and "per hour" in data["reason"]
    assert api.get_project("PRJ-WEB")["ticket_count"] == 1


async def test_project_delete_with_a_failed_reply_counts_every_record(client, api, mock, monkeypatch):
    reply_to_deletes(mock, monkeypatch, 500)
    ok, _ = await call(client, "confirm_action", await ask(client, "delete_project", project_id="PRJ-SANDBOX"))
    assert not ok
    assert not (await delete_ticket(client, "TCK-1001"))[0]  # record number 8
    ok, data = await call(client, "delete_ticket", {"ticket_id": "TCK-1004"})
    assert ok and data["outcome"] == "denied" and "per hour" in data["reason"]


@pytest.mark.parametrize("status", [404, 429])
async def test_a_delete_the_api_did_not_process_is_not_counted(mock, monkeypatch, status):
    api = ApiClient(mock.url, sleep=lambda s: None)
    restore = reply_to_deletes(mock, monkeypatch, status, act=False)
    async with Client(build_server(api, Policy(max_deletes_per_hour=1)), elicitation_callback=approve) as c:
        ok, text = await delete_ticket(c, "TCK-1001")
        assert not ok and "may or may not" not in text
        restore()
        ok, data = await delete_ticket(c, "TCK-1001")
    assert ok and data["outcome"] == "done"


async def test_a_refused_delete_with_another_error_stays_counted(mock, api, monkeypatch):
    reply_to_deletes(mock, monkeypatch, 403, act=False)
    async with Client(build_server(api, Policy(max_deletes_per_hour=1)), elicitation_callback=approve) as c:
        ok, text = await delete_ticket(c, "TCK-1001")
        assert not ok and "(403)" in text
        ok, data = await call(c, "delete_ticket", {"ticket_id": "TCK-1001"})
    assert ok and data["outcome"] == "denied"


async def test_a_project_delete_uses_up_the_limit(client):
    ok, data = await call(client, "confirm_action", await ask(client, "delete_project", project_id="PRJ-SANDBOX"))
    assert ok and data["result"]["tickets_deleted"] + 1 == SANDBOX_RECORDS
    ok, data = await delete_ticket(client, "TCK-1001")  # record number 8
    assert ok and data["outcome"] == "done"
    ok, data = await call(client, "delete_ticket", {"ticket_id": "TCK-1004"})
    assert ok and data["outcome"] == "denied" and "per hour" in data["reason"]


async def test_a_project_is_refused_up_front_when_the_limit_is_used_up(client):
    for ticket_id in ("TCK-1001", "TCK-1004"):
        assert (await delete_ticket(client, ticket_id))[1]["outcome"] == "done"
    ok, data = await call(client, "delete_project", {"project_id": "PRJ-SANDBOX"})
    assert ok and data["outcome"] == "denied" and "per hour" in data["reason"]


async def test_a_project_is_refused_at_confirm_when_the_limit_was_used_up_since(client, api):
    token = await ask(client, "delete_project", project_id="PRJ-SANDBOX")
    for ticket_id in ("TCK-1001", "TCK-1004"):
        assert (await delete_ticket(client, ticket_id))[1]["outcome"] == "done"
    ok, data = await call(client, "confirm_action", token)
    assert ok and data["outcome"] == "denied" and "per hour" in data["reason"]
    assert api.get_project("PRJ-SANDBOX")["ticket_count"] == 6


async def test_records_the_api_deleted_beyond_the_list_are_counted_too(client, api, monkeypatch):
    real = api.delete_project
    monkeypatch.setattr(api, "delete_project", lambda pid: {**real(pid), "tickets_deleted": 7})
    ok, _ = await call(client, "confirm_action", await ask(client, "delete_project", project_id="PRJ-SANDBOX"))
    assert ok
    ok, data = await call(client, "delete_ticket", {"ticket_id": "TCK-1001"})
    assert ok and data["outcome"] == "denied" and "per hour" in data["reason"]


# ---- the checks at confirm time, one by one --------------------------------
async def test_ticket_moved_into_a_protected_project_is_refused_at_confirm(client, mock):
    token = await ask(client, "delete_ticket", ticket_id="TCK-1001")
    mock.state.tickets["TCK-1001"]["project"] = "PRJ-BILLING"
    ok, data = await call(client, "confirm_action", token)
    assert ok and data["outcome"] == "denied" and "protected project" in data["reason"]
    assert "TCK-1001" in mock.state.tickets


async def test_ticket_swapped_for_another_is_refused_even_with_the_same_count(client, api, mock):
    token = await ask(client, "delete_project", project_id="PRJ-SANDBOX")
    mine = next(t for t in mock.state.tickets.values() if t["project"] == "PRJ-SANDBOX")
    other = next(t for t in mock.state.tickets.values() if t["project"] == "PRJ-WEB")
    mine["project"], other["project"] = other["project"], mine["project"]
    ok, data = await call(client, "confirm_action", token)
    assert ok and data["outcome"] == "denied" and "changed since" in data["reason"]
    assert api.get_project("PRJ-SANDBOX")["ticket_count"] == 6


async def test_project_with_more_tickets_than_can_be_listed_is_refused(api):
    for i in range(50):
        api.create_ticket(f"Ticket {i}", "PRJ-SANDBOX", "low")
    async with Client(build_server(api, Policy(max_blast_radius=500)), elicitation_callback=approve) as c:
        ok, data = await call(c, "delete_project", {"project_id": "PRJ-SANDBOX"})
    assert ok and data["outcome"] == "denied" and "too many tickets to list" in data["reason"]


async def test_a_create_waits_for_a_delete_that_is_running(client, api, monkeypatch):
    order = []
    real_delete, real_create = api.delete_project, api.create_ticket

    def slow_delete(project_id):
        order.append("delete starts")
        time.sleep(0.3)
        order.append("delete ends")
        return real_delete(project_id)

    monkeypatch.setattr(api, "delete_project", slow_delete)
    monkeypatch.setattr(api, "create_ticket", lambda *a: (order.append("create"), real_create(*a))[1])
    token = await ask(client, "delete_project", project_id="PRJ-SANDBOX")
    async with anyio.create_task_group() as tg:
        tg.start_soon(call, client, "confirm_action", token)
        while not order:
            await anyio.sleep(0.01)
        await call(client, "create_ticket", {"title": "Meanwhile", "project": "PRJ-WEB"})
    assert order == ["delete starts", "delete ends", "create"]


# ---- the audit log can't be written ----------------------------------------
async def test_a_delete_is_logged_before_it_is_sent(client, api, log, monkeypatch):
    seen = []
    real = api.delete_ticket
    monkeypatch.setattr(api, "delete_ticket", lambda tid: (seen.append(log()[-1]["event"]), real(tid))[1])
    ok, data = await delete_ticket(client, "TCK-1001")
    assert ok and data["warning"] is None
    assert seen == ["executing"]
    assert [e["event"] for e in log()] == ["confirmation_required", "executing", "done"]


async def test_nothing_is_changed_if_the_log_cannot_be_written(client, api, break_log):
    token = await ask(client, "delete_project", project_id="PRJ-SANDBOX")
    break_log()
    ok, text = await call(client, "confirm_action", token)
    assert not ok and "nothing was changed" in text
    assert api.get_project("PRJ-SANDBOX")["ticket_count"] == 6
    ok, text = await call(client, "create_ticket", {"title": "Not logged", "project": "PRJ-WEB"})
    assert not ok and "nothing was changed" in text
    assert api.get_project("PRJ-WEB")["ticket_count"] == 9


async def test_a_log_that_fails_after_the_change_does_not_turn_it_into_a_failure(client, api, break_log, monkeypatch):
    real_delete, real_create = api.delete_ticket, api.create_ticket
    monkeypatch.setattr(api, "delete_ticket", lambda *a: (real_delete(*a), break_log())[0])
    token = await ask(client, "delete_ticket", ticket_id="TCK-1001")
    ok, data = await call(client, "confirm_action", token)
    assert ok and data["outcome"] == "done" and "audit log" in data["warning"]

    monkeypatch.delenv("GUARD_AUDIT_LOG")
    monkeypatch.setattr(api, "create_ticket", lambda *a: (real_create(*a), break_log())[0])
    ok, data = await call(client, "create_ticket", {"title": "Logged late", "project": "PRJ-WEB"})
    assert ok and data["title"] == "Logged late"


# ---- the API can't be reached ----------------------------------------------
async def test_unreachable_api_is_a_clear_error_and_is_logged(log):
    with socket.socket() as s:  # a port nothing listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    async with Client(build_server(ApiClient(f"http://127.0.0.1:{port}"))) as c:
        ok, text = await call(c, "list_projects", {})
        assert not ok and "can't be reached" in text and "may or may not" not in text
        ok, text = await call(c, "create_ticket", {"title": "Lost", "project": "PRJ-WEB"})
        assert not ok and "can't be reached" in text and "may or may not have happened" in text
    errors = [e for e in log() if e["event"] == "api_error"]
    assert [e["request"] for e in errors] == ["list_projects", "create_ticket"]
    assert all(e["status"] == 0 for e in errors)


# ---- starting up -----------------------------------------------------------
@pytest.mark.parametrize(
    "name,value", [("GUARD_AUDIT_LOG", "/no/such/folder/audit.jsonl"), ("MOCK_API_URL", "ftp://example.test")]
)
def test_a_bad_log_path_or_url_refuses_to_start(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    monkeypatch.setattr(server, "build_server", lambda *a: pytest.fail("the server started"))
    with pytest.raises(SystemExit, match="refusing to start"):
        server.main()


@pytest.mark.parametrize("args,expected", [([], None), (["--mock-url", "http://other"], "http://other")])
def test_demo_resets_another_mock_only_when_told_to(monkeypatch, args, expected):
    used = []

    async def run_demo(mock_url):
        used.append(mock_url)
        return 0

    monkeypatch.setattr(demo, "run_demo", run_demo)
    monkeypatch.setenv("MOCK_API_URL", "http://in-use")
    monkeypatch.setattr("sys.argv", ["guarded-api-demo", *args])
    with pytest.raises(SystemExit) as info:
        demo.main()
    assert info.value.code == 0 and used == [expected]
