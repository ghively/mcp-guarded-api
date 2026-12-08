"""A made-up "service desk" API that runs locally with no credentials.

It stands in for an enterprise REST API: tickets grouped into projects, plus a
rate limit that answers HTTP 429 with a Retry-After header, the way real APIs do.

On purpose, the mock itself has no safety rules. It will happily delete a
whole project. The guard rails live in the MCP server (see guard.py), which is
the point of the demo: the agent-facing layer stops what the API would allow.

Run it on its own with:  python -m guarded_api.mock_service --port 8080
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import os
import re
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

PROJECTS = [
    {"id": "PRJ-WEB", "name": "Website refresh", "owner": "team-web"},
    {"id": "PRJ-MOBILE", "name": "Mobile app", "owner": "team-apps"},
    {"id": "PRJ-SANDBOX", "name": "Scratch space for experiments", "owner": "team-platform"},
    {"id": "PRJ-BILLING", "name": "Billing platform", "owner": "team-billing"},
]

_TITLES = [
    "Login page times out on slow networks",
    "Update footer links",
    "Add dark mode toggle",
    "Crash when rotating the device",
    "Push notifications arrive twice",
    "Test ticket, safe to delete",
    "Try new build cache settings",
    "Invoice totals round the wrong way",
    "Retry failed card charges overnight",
    "Monthly statement email is blank",
]
_STATUSES = ["open", "in_progress", "closed"]
_PRIORITIES = ["low", "medium", "high"]


def seed_tickets() -> list[dict[str, Any]]:
    """Deterministic, made-up tickets spread across the projects."""
    tickets = []
    project_cycle = [
        "PRJ-WEB",
        "PRJ-WEB",
        "PRJ-WEB",
        "PRJ-MOBILE",
        "PRJ-MOBILE",
        "PRJ-SANDBOX",
        "PRJ-SANDBOX",
        "PRJ-BILLING",
        "PRJ-BILLING",
        "PRJ-BILLING",
    ]
    for i in range(30):
        tickets.append(
            {
                "id": f"TCK-{1001 + i}",
                "title": _TITLES[i % len(_TITLES)],
                "project": project_cycle[i % len(project_cycle)],
                "status": _STATUSES[i % len(_STATUSES)],
                "priority": _PRIORITIES[(i * 7) % len(_PRIORITIES)],
            }
        )
    return tickets


class ServiceState:
    """In-memory data plus a simple fixed-window rate limiter."""

    def __init__(self, rate_limit: int = 5, window_seconds: float = 1.0) -> None:
        self.lock = threading.Lock()
        self.rate_limit = rate_limit
        self.window_seconds = window_seconds
        self.reset()

    def reset(self) -> None:
        with self.lock:
            self.projects = {p["id"]: copy.deepcopy(p) for p in PROJECTS}
            self.tickets = {t["id"]: t for t in seed_tickets()}
            self.next_ticket = 1001 + len(self.tickets)
            self.window_start = time.monotonic()
            self.window_count = 0

    def take_token(self) -> float | None:
        """Count one request. Returns None if allowed, else seconds to wait."""
        with self.lock:
            now = time.monotonic()
            if now - self.window_start >= self.window_seconds:
                self.window_start = now
                self.window_count = 0
            if self.window_count < self.rate_limit:
                self.window_count += 1
                return None
            return max(self.window_seconds - (now - self.window_start), 0.05)


_TICKET_PATH = re.compile(r"^/tickets/([A-Za-z0-9-]+)$")
_PROJECT_PATH = re.compile(r"^/projects/([A-Za-z0-9-]+)$")


def make_handler(state: ServiceState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "MockServiceDesk/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:  # keep test output quiet
            if os.environ.get("MOCK_VERBOSE"):
                super().log_message(fmt, *args)

        # ---- helpers -------------------------------------------------
        def _send(self, status: int, body: Any, headers: dict[str, str] | None = None) -> None:
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(payload)

        def _rate_limited(self) -> bool:
            wait = state.take_token()
            if wait is None:
                return False
            self._send(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"error": "rate_limited", "detail": f"Too many requests, retry in {wait:.2f}s"},
                {"Retry-After": str(max(1, math.ceil(wait)))},  # whole seconds, per HTTP spec
            )
            return True

        def _read_json(self) -> Any:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 64_000:
                raise ValueError("body too large")
            return json.loads(self.rfile.read(length) or b"{}")

        def _not_found(self) -> None:
            self._send(HTTPStatus.NOT_FOUND, {"error": "not_found"})

        # ---- routes --------------------------------------------------
        def do_GET(self) -> None:
            url = urlparse(self.path)
            if url.path == "/health":
                return self._send(HTTPStatus.OK, {"status": "ok"})
            if self._rate_limited():
                return
            if url.path == "/tickets":
                q = {k: v[0] for k, v in parse_qs(url.query).items()}
                with state.lock:
                    items = list(state.tickets.values())
                if "status" in q:
                    items = [t for t in items if t["status"] == q["status"]]
                if "project" in q:
                    items = [t for t in items if t["project"] == q["project"]]
                limit = int(q.get("limit", 100))
                return self._send(HTTPStatus.OK, {"items": items[:limit], "total": len(items)})
            if m := _TICKET_PATH.match(url.path):
                with state.lock:
                    t = state.tickets.get(m.group(1))
                return self._send(HTTPStatus.OK, t) if t else self._not_found()
            if url.path == "/projects":
                with state.lock:
                    items = [
                        {**p, "ticket_count": sum(t["project"] == p["id"] for t in state.tickets.values())}
                        for p in state.projects.values()
                    ]
                return self._send(HTTPStatus.OK, {"items": items})
            if m := _PROJECT_PATH.match(url.path):
                with state.lock:
                    p = state.projects.get(m.group(1))
                    count = sum(t["project"] == m.group(1) for t in state.tickets.values())
                return self._send(HTTPStatus.OK, {**p, "ticket_count": count}) if p else self._not_found()
            return self._not_found()

        def do_POST(self) -> None:
            url = urlparse(self.path)
            if url.path == "/reset":
                state.reset()
                return self._send(HTTPStatus.OK, {"status": "reset"})
            if self._rate_limited():
                return
            if url.path == "/tickets":
                try:
                    body = self._read_json()
                except (ValueError, json.JSONDecodeError):
                    return self._send(HTTPStatus.BAD_REQUEST, {"error": "bad_json"})
                with state.lock:
                    if body.get("project") not in state.projects:
                        return self._send(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": "unknown_project"})
                    ticket = {
                        "id": f"TCK-{state.next_ticket}",
                        "title": str(body.get("title", "")),
                        "project": body["project"],
                        "status": "open",
                        "priority": str(body.get("priority", "medium")),
                    }
                    state.next_ticket += 1
                    state.tickets[ticket["id"]] = ticket
                return self._send(HTTPStatus.CREATED, ticket)
            return self._not_found()

        def do_DELETE(self) -> None:
            url = urlparse(self.path)
            if self._rate_limited():
                return
            if m := _TICKET_PATH.match(url.path):
                with state.lock:
                    t = state.tickets.pop(m.group(1), None)
                return self._send(HTTPStatus.OK, {"deleted": t["id"]}) if t else self._not_found()
            if m := _PROJECT_PATH.match(url.path):
                pid = m.group(1)
                with state.lock:
                    if pid not in state.projects:
                        return self._not_found()
                    del state.projects[pid]
                    doomed = [tid for tid, t in state.tickets.items() if t["project"] == pid]
                    for tid in doomed:
                        del state.tickets[tid]
                return self._send(HTTPStatus.OK, {"deleted": pid, "tickets_deleted": len(doomed)})
            return self._not_found()

    return Handler


class MockService:
    """Start the mock in a background thread (used by the demo and the tests)."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0, rate_limit: int = 5) -> None:
        self.state = ServiceState(rate_limit=rate_limit)
        self.httpd = ThreadingHTTPServer((host, port), make_handler(self.state))
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> MockService:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the mock service desk API.")
    parser.add_argument("--host", default=os.environ.get("MOCK_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("MOCK_PORT", "8080")))
    parser.add_argument(
        "--rate-limit",
        type=int,
        default=int(os.environ.get("MOCK_RATE_LIMIT", "5")),
        help="requests allowed per second before answering 429",
    )
    args = parser.parse_args()
    state = ServiceState(rate_limit=args.rate_limit)
    httpd = ThreadingHTTPServer((args.host, args.port), make_handler(state))
    print(
        f"Mock service desk API on http://{args.host}:{args.port} "
        f"(rate limit {args.rate_limit}/s, no credentials needed)",
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
