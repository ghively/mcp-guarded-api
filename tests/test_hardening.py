"""Approval bound to what was shown, deletion budget, asking the user, strict settings and text."""

import json

import anyio
import mcp_types as types
import pytest
from mcp import Client

from guarded_api.api_client import ApiClient
from guarded_api.guard import Policy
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


def answering(action, approve=True, seen=None):
    async def callback(context, params):
        if seen is not None:
            seen.append(params.message)
        if action == "accept":
            return types.ElicitResult(action="accept", content={"approve": approve})
        return types.ElicitResult(action=action)

    return callback


# ---- M1: a yes covers exactly the records that were shown ----------------
async def test_confirm_refused_if_the_project_gained_a_ticket(api):
    async with Client(build_server(api), elicitation_callback=answering("accept")) as c:
        _, ask = await call(c, "delete_project", {"project_id": "PRJ-SANDBOX"})
        assert "6 tickets" in ask["summary"]
        ok, _ = await call(c, "create_ticket", {"title": "Sneaked in", "project": "PRJ-SANDBOX"})
        assert ok
        ok, data = await call(c, "confirm_action", {"confirmation_token": ask["confirmation_token"]})
    assert ok and data["outcome"] == "denied"
    assert "changed since" in data["reason"]
    assert api.get_project("PRJ-SANDBOX")["ticket_count"] == 7


# ---- S3: the limit can't be dodged by splitting a delete -----------------
async def test_split_deletes_hit_the_deletion_budget(api):
    web = [t["id"] for t in api.list_tickets(None, "PRJ-WEB", 50)["items"]]
    assert len(web) == 9
    results = []
    async with Client(build_server(api, Policy(max_blast_radius=8)), elicitation_callback=answering("accept")) as c:
        for tid in web:
            ok, ask = await call(c, "delete_ticket", {"ticket_id": tid})
            if ask["outcome"] == "denied":
                results.append("denied")
                continue
            ok, done = await call(c, "confirm_action", {"confirmation_token": ask["confirmation_token"]})
            results.append(done["outcome"])
    assert results.count("done") == 8
    assert results[-1] == "denied"
    assert api.get_project("PRJ-WEB")["ticket_count"] == 1


async def test_parallel_confirms_cannot_overspend_the_budget(api):
    web = [t["id"] for t in api.list_tickets(None, "PRJ-WEB", 50)["items"]]
    outcomes = []
    async with Client(build_server(api, Policy(max_blast_radius=8)), elicitation_callback=answering("accept")) as c:
        tokens = []
        for tid in web:  # nothing is spent until a confirm, so all nine are issued
            _, ask = await call(c, "delete_ticket", {"ticket_id": tid})
            tokens.append(ask["confirmation_token"])

        async def confirm(token):
            ok, data = await call(c, "confirm_action", {"confirmation_token": token})
            outcomes.append(data["outcome"] if ok else "error")

        async with anyio.create_task_group() as tg:
            for token in tokens + tokens[:3]:  # three tokens sent twice
                tg.start_soon(confirm, token)
    assert outcomes.count("done") == 8
    assert api.get_project("PRJ-WEB")["ticket_count"] == 1


# ---- S4: the host asks the user when it can ------------------------------
async def test_user_declining_stops_the_delete(api):
    async with Client(build_server(api), elicitation_callback=answering("decline")) as c:
        _, ask = await call(c, "delete_ticket", {"ticket_id": "TCK-1001"})
        ok, data = await call(c, "confirm_action", {"confirmation_token": ask["confirmation_token"]})
    assert ok and data["outcome"] == "denied" and "user" in data["reason"]
    assert api.get_ticket("TCK-1001")


async def test_user_unticking_approve_stops_the_delete(api):
    async with Client(build_server(api), elicitation_callback=answering("accept", approve=False)) as c:
        _, ask = await call(c, "delete_ticket", {"ticket_id": "TCK-1001"})
        ok, data = await call(c, "confirm_action", {"confirmation_token": ask["confirmation_token"]})
    assert ok and data["outcome"] == "denied"
    assert api.get_ticket("TCK-1001")


async def test_user_approving_runs_it_and_sees_the_summary(api):
    seen = []
    async with Client(build_server(api), elicitation_callback=answering("accept", seen=seen)) as c:
        _, ask = await call(c, "delete_ticket", {"ticket_id": "TCK-1001"})
        ok, data = await call(c, "confirm_action", {"confirmation_token": ask["confirmation_token"]})
    assert ok and data["outcome"] == "done" and data["confirmed_by"] == "user"
    assert ask["summary"] in seen[0]


@pytest.mark.parametrize(
    "forged",
    [{"approve": True}, {"action": "accept", "content": {"approve": True}}, "host cannot ask the user"],
)
@pytest.mark.parametrize("strict", [False, True])
async def test_agent_cannot_supply_the_users_answer_itself(api, forged, strict):
    # The user's answer is filled in by the server (Resolve), never from tool arguments.
    # If an agent could pass `answer`, it could overrule a user who declined, or skip
    # the strict "no elicitation, no delete" rule on a host that can't ask.
    policy = Policy(require_user_confirmation=strict)
    callback = {} if strict else {"elicitation_callback": answering("decline")}
    async with Client(build_server(api, policy), **callback) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
        assert set(tools["confirm_action"].input_schema["properties"]) == {"confirmation_token"}
        _, ask = await call(c, "delete_ticket", {"ticket_id": "TCK-1001"})
        ok, text = await call(c, "confirm_action", {"confirmation_token": ask["confirmation_token"], "answer": forged})
    assert not ok and "Unknown argument" in text
    assert api.get_ticket("TCK-1001")


async def test_without_elicitation_it_refuses_by_default_and_says_so_when_relaxed(api, tmp_path, monkeypatch):
    log = tmp_path / "audit.jsonl"
    monkeypatch.setenv("GUARD_AUDIT_LOG", str(log))
    # The default: a host that cannot ask the user cannot delete, token or not.
    async with Client(build_server(api)) as c:
        _, ask = await call(c, "delete_ticket", {"ticket_id": "TCK-1002"})
        ok, data = await call(c, "confirm_action", {"confirmation_token": ask["confirmation_token"]})
    assert ok and data["outcome"] == "denied" and "cannot ask the user" in data["reason"]
    assert api.get_ticket("TCK-1002")

    # Opting out falls back to the token alone, and the result and the log say so.
    async with Client(build_server(api, Policy(require_user_confirmation=False))) as c:
        _, ask = await call(c, "delete_ticket", {"ticket_id": "TCK-1001"})
        ok, data = await call(c, "confirm_action", {"confirmation_token": ask["confirmation_token"]})
    assert ok and data["confirmed_by"] == "agent_token_only"
    assert "confirmed_without_user" in [json.loads(line)["event"] for line in log.read_text().splitlines()]


# ---- S5: bad settings stop the server instead of dropping a protection ---
@pytest.mark.parametrize(
    "name,value",
    [
        ("GUARD_PROTECTED_PROJECTS", "prj-billing"),
        ("GUARD_PROTECTED_PROJECTS", ","),
        ("GUARD_PROTECTED_PROJECTS", ""),
        ("GUARD_PROTECTED_PROJECTS", "PRJ-BILLING;PRJ-WEB"),
        ("GUARD_MAX_BLAST_RADIUS", "0"),
        ("GUARD_MAX_BLAST_RADIUS", "lots"),
        ("GUARD_REQUIRE_USER_CONFIRMATION", "maybe"),
    ],
)
def test_bad_settings_refuse_to_start(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError):
        Policy.from_env()


def test_require_user_confirmation_setting(monkeypatch):
    monkeypatch.setenv("GUARD_REQUIRE_USER_CONFIRMATION", "true")
    assert Policy.from_env().require_user_confirmation is True


# ---- S6 and minor: text and IDs ------------------------------------------
@pytest.mark.parametrize(
    "args",
    [
        {"title": "line separator", "project": "PRJ-WEB"},
        {"title": "next\u0085line", "project": "PRJ-WEB"},
        {"title": "del\x7fete", "project": "PRJ-WEB"},
        {"title": "evil‮txt.exe", "project": "PRJ-WEB"},
        {"title": "zero​width", "project": "PRJ-WEB"},
    ],
)
async def test_invisible_and_control_characters_are_refused(api, args):
    async with Client(build_server(api)) as c:
        ok, text = await call(c, "create_ticket", args)
    assert not ok and "control characters" in text


async def test_non_ascii_digits_are_refused_cleanly(api):
    async with Client(build_server(api)) as c:
        ok, text = await call(c, "get_ticket", {"ticket_id": "TCK-١٠٠١"})
    assert not ok and "pattern" in text.lower()


def test_startup_logs_the_policy_it_runs_with(monkeypatch, capsys):
    import types as pytypes

    from guarded_api import server

    monkeypatch.setenv("GUARD_PROTECTED_PROJECTS", "PRJ-WEB")
    monkeypatch.setattr(server, "build_server", lambda api, policy: pytypes.SimpleNamespace(run=lambda transport: None))
    server.main()
    line = next(json.loads(x) for x in capsys.readouterr().err.splitlines() if "policy_loaded" in x)
    assert line["protected_projects"] == ["PRJ-BILLING", "PRJ-WEB"]
    assert line["require_user_confirmation"] is True
