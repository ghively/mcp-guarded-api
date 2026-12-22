# mcp-guarded-api: scope, limits and what has not been tested

Moved out of the README so it can stay short. Nothing here is hidden: this is the full list.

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
- **An unclear answer is not resolved.** After a 5xx or a timeout the server reports that the write
  may or may not have happened and does not look for itself. The records stay counted against the
  hourly limit, even if the delete never ran.
- **Other API clients can still race.** The server serializes its own writes, but someone else
  using the API directly could add a ticket between the final check and the delete. Closing that
  needs a conditional delete in the API itself (for example, delete only if the project's
  ticket set still matches), which the mock doesn't offer.

