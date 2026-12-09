# mcp-guarded-api

[![CI](https://github.com/ghively/mcp-guarded-api/actions/workflows/ci.yml/badge.svg)](https://github.com/ghively/mcp-guarded-api/actions/workflows/ci.yml)

An MCP server that lets an AI agent use an enterprise-style REST API **safely**:
typed tools, input checks, rate-limit handling, and confirmation before anything destructive.

The focus here is the MCP protocol layer: tool schemas and annotations, a confirmation token
bound to what the user was shown, and asking the user directly through the host (MCP
elicitation). Its sibling, [safe-agent-ops](https://github.com/ghively/safe-agent-ops), covers
the policy side: roles, risk tiers, a human approval queue and a tamper-evident audit trail.

It runs against a bundled mock "service desk" API, so anyone can clone it and see it work in
one command. All data is made up. No accounts, credentials or API keys.

## Run it

You need Python 3.10+ **or** Docker.

```bash
git clone https://github.com/ghively/mcp-guarded-api && cd mcp-guarded-api

# Option A: Python
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e .
guarded-api-demo

# Option B: Docker
docker compose run --rm demo
docker compose down        # run --rm removes the demo container; this stops the mock one and the network
```

The Docker demo publishes no port on your machine: the demo reaches the mock API over the compose
network. To use the mock from an MCP host on your machine, run `guarded-api-mock` (see below).

The demo starts the mock API, launches the MCP server as a subprocess over stdio (the same way
Claude Desktop or any MCP host would), connects a real MCP client to it, and walks through safe
and dangerous calls. It takes about six seconds.

## What you'll see

```text
1. Safe call: list open tickets in project PRJ-WEB
   [ALLOWED] 3 tickets returned: TCK-1001, TCK-1013, TCK-1022

2. Bad input: create a ticket whose title holds a newline and HTML
   [STOPPED] rejected before reaching the API: title must not contain control characters or newlines

5. Dangerous call: delete protected project PRJ-BILLING
   [STOPPED] denied by policy: PRJ-BILLING is a protected project and cannot be deleted through this server.
   The mock API has no such rule and would have deleted it. 9 billing tickets still there.

7. Destructive call: delete project PRJ-SANDBOX
   [WAITING FOR YES] Delete project PRJ-SANDBOX ('Scratch space for experiments') and its 6 tickets. This cannot be undone.
   Nothing deleted yet: PRJ-SANDBOX still has 6 tickets. One-time token issued.

9. Burst of 12 reads against a rate limit of 5 per second
   [ALLOWED] all 12 succeeded. The API answered 429 2 times; the server waited as Retry-After asked and tried again.

10. The agent calls confirm_action with the token from step 7; the server asks the user
   The host asks the user: Delete project PRJ-SANDBOX ('Scratch space for experiments') and its 6 tickets. This cannot be undone. Approve?
   (scripted: this demo answers yes on the user's behalf)
   [ALLOWED] done: deleted PRJ-SANDBOX and 6 tickets (confirmed by: user)

Summary: 4 calls allowed, 6 stopped by the guard rails.
Every guard rail behaved as described.
```

(Shortened. The full run has 11 steps, including a forged token, an over-limit delete and a reused token.)
Each step checks its own result, and the demo exits non-zero if any guard rail misbehaves, so CI runs it too.

## The guard rails

The mock API has **no** safety rules of its own: it will delete anything you ask. Everything below
lives in the MCP server, which is the layer an agent actually talks to.

| Guard rail | What it does | Where |
|---|---|---|
| Typed operations | Seven tools with typed arguments and typed results. MCP tool annotations mark reads as read-only. `confirm_action`, the one tool that actually deletes, is marked destructive; `delete_ticket` and `delete_project` only issue a token, so they are not. | `server.py`, `models.py` |
| Input checks | IDs must match the service's format (`TCK-1234`, `PRJ-WEB`), titles are 3 to 120 plain characters with no newlines or HTML, enums only take known values, `limit` is 1 to 50, unknown arguments are refused. The rules are published in each tool's JSON schema, so the agent sees them before it calls. A bad call never reaches the API. | `models.py` |
| Rate limits | When the API answers `429`, the client waits as long as `Retry-After` says (capped at 5 s), tries up to 4 times, then returns a clear "service is busy" error instead of hammering the API. Only 429 is retried: a failed write might have happened, and a blind retry could do it twice. | `api_client.py` |
| Confirmation | `delete_ticket` and `delete_project` never delete on the first call. They return a plain summary and a one-time token. Only `confirm_action` with that token does the work. Tokens expire after 2 minutes, work once, and carry their own arguments, so a token for one ticket can't be pointed at another. | `guard.py`, `server.py` |
| Policy | Some actions are refused outright, confirmed or not: deleting a protected project (or a ticket in one), and any single action that would remove more than 8 records. Policy is checked again at confirm time, because the data may have changed since the token was issued. | `guard.py` |
| Audit log | Every decision the server itself makes (allowed, unknown arguments rejected, waiting for confirmation, denied, rate-limit retry) is written as a JSON line to stderr, and to a file if `GUARD_AUDIT_LOG` is set. A call with a badly formatted argument is refused by the MCP library's schema check before the server's code runs, so it is not in the log. | `guard.py` |

### How confirmation works

```text
agent  -> delete_project(PRJ-SANDBOX)
server -> {outcome: confirmation_required, summary: "Delete PRJ-SANDBOX and its 6 tickets...", token}
          (nothing deleted; the token remembers exactly which 6 tickets)
agent  -> confirm_action(token)
server -> asks the user through the host (MCP elicitation): "Delete PRJ-SANDBOX and its 6 tickets... Approve?"
user   -> approves in the host's own UI (the agent can't answer this)
server -> re-checks policy, the deletion budget and that the tickets are the same 6, deletes,
          {outcome: done, confirmed_by: user}
```

- **The yes covers what was shown.** If the project gains or loses a ticket between the summary
  and the confirm, the delete is refused and nothing is removed; the agent has to ask again and
  the user sees the new summary.
- **The limit can't be split.** Besides the per-action limit, the server deletes at most
  `GUARD_MAX_DELETES_PER_HOUR` records per hour (default: the same 8), so a refused project
  delete can't be done one ticket at a time.
- **One write at a time.** Confirms and creates run one at a time inside the server, so two
  confirms can't both spend the same budget and a create can't slip in between the final check
  and the delete.
- **When the host can't ask the user.** Not every host supports elicitation. By default
  (`GUARD_REQUIRE_USER_CONFIRMATION=true`) the server then refuses the delete: nothing is deleted,
  the result says why, and the audit log records `denied`. Set
  `GUARD_REQUIRE_USER_CONFIRMATION=false` to allow the old fallback: the token alone confirms,
  the result says `confirmed_by: agent_token_only`, and the log records `confirmed_without_user`.
  In that mode the server can't tell whether a person or the agent made the confirm call; the
  host's prompt for `destructiveHint: true` tools (`confirm_action` is the only one) is the only
  human check, and whoever holds the token can delete.

## Tools

| Tool | Kind | Notes |
|---|---|---|
| `list_tickets` | read only | filter by `status`, `project`; `limit` 1 to 50 |
| `get_ticket` | read only | `ticket_id` like `TCK-1001` |
| `list_projects` | read only | includes each project's ticket count |
| `create_ticket` | adds data | `title`, `project`, `priority` (low, medium, high) |
| `delete_ticket` | asks first | returns a token or a refusal; changes nothing |
| `delete_project` | asks first | deletes the project and all its tickets once confirmed |
| `confirm_action` | destructive | runs the action a token stands for |

## Use it from an MCP host

Start the mock API in one terminal:

```bash
guarded-api-mock            # http://127.0.0.1:8080, rate limit 5 requests/second
```

Then point any MCP host at the server. For Claude Desktop, add this to `claude_desktop_config.json`
(use the full path to the Python in your virtual environment):

```json
{
  "mcpServers": {
    "guarded-service-desk": {
      "command": "/path/to/mcp-guarded-api/.venv/bin/python",
      "args": ["-m", "guarded_api.server"],
      "env": { "MOCK_API_URL": "http://127.0.0.1:8080" }
    }
  }
}
```

Or poke at it in the MCP Inspector:

```bash
npx @modelcontextprotocol/inspector .venv/bin/python -m guarded_api.server
```

Try asking the agent to "delete the billing project" and watch it get refused.

## Configuration

All optional. Defaults work out of the box.

| Variable | Default | Meaning |
|---|---|---|
| `MOCK_API_URL` | `http://127.0.0.1:8080` | where the server finds the API |
| `GUARD_PROTECTED_PROJECTS` | `PRJ-BILLING` | comma-separated projects to protect **in addition to** `PRJ-BILLING`, which is always protected and cannot be removed by this setting |
| `GUARD_MAX_BLAST_RADIUS` | `8` | most records one action may delete |
| `GUARD_MAX_DELETES_PER_HOUR` | same as `GUARD_MAX_BLAST_RADIUS` | most records the server deletes per hour, across all calls |
| `GUARD_REQUIRE_USER_CONFIRMATION` | `true` | refuse deletes when the host can't ask the user; `false` lets the token alone confirm (logged as `confirmed_without_user`) |
| `GUARD_AUDIT_LOG` | not set | also append the audit log to this file |
| `MOCK_RATE_LIMIT` | `5` | mock API requests per second before it answers 429 |

At startup the server writes a `policy_loaded` line to the audit log (stderr) with the protected
projects and limits it is actually running with, so you can see the result of the merge.

A setting the server can't read (a lowercase or misspelled project ID, a `;` separator, an
empty list, a limit of 0) stops the server at startup instead of quietly dropping a protection.

## Layout

```text
src/guarded_api/
  mock_service.py   made-up service desk API (stdlib only), with a 429 rate limit
  api_client.py     HTTP client: typed operations, Retry-After handling
  models.py         typed inputs and outputs, input rules
  guard.py          policy, one-time confirmation tokens, audit log
  server.py         the MCP server and its seven tools
  demo.py           the one-command walkthrough
tests/              71 tests: policy, tokens, client retries, every tool end to end, the demo
```

## Tests

```bash
pip install -e ".[dev]"
pytest -q          # 71 tests, about 30 seconds
ruff check .
```

CI runs lint, the tests and the demo on Python 3.10, 3.12 and 3.13, plus the Docker demo.

## Not in scope

This is a demonstration, not a product. There is no real authentication (in a real deployment the
API token would come from the environment or a secrets manager, never from the agent), tokens live
in memory and are lost on restart, and the mock keeps its data in memory too.

Limits of the guard rails themselves:

- **Elicitation trusts the host.** The user's answer comes back through the MCP host. A host that
  auto-approves elicitation, or a client written to answer it, defeats the check.
- **Titles in the question are written by the agent.** The summary the user is asked about
  quotes the ticket title, and the agent chose that title when it created the ticket. Control
  and invisible characters are refused, but plain words that try to mislead are not.
- **The deletion budget is per server process.** Restarting the server resets it, and two server
  processes each have their own.
- **Other API clients can still race.** The server serializes its own writes, but someone else
  using the API directly could add a ticket between the final check and the delete. Closing that
  needs a conditional delete in the API itself (for example, delete only if the project's
  ticket set still matches), which the mock doesn't offer.

## License

[MIT](LICENSE), copyright (c) 2026 Gene Hively.
