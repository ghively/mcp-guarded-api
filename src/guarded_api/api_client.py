"""A small HTTP client for the service desk API, with rate-limit handling.

When the API answers 429, the request was not processed, so it is safe to
wait and send it again, even for a DELETE. The client waits as long as the
Retry-After header says (capped), tries a bounded number of times, and then
gives up with a clear error instead of hammering the service.
Other failures are not retried: a 5xx after a write might mean the write
happened, and a blind retry could do it twice.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


class ApiError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"API error {status}: {detail}")
        self.status = status
        self.detail = detail


class NotFound(ApiError):
    pass


class RateLimited(ApiError):
    def __init__(self, retry_after: float, attempts: int) -> None:
        super().__init__(429, f"still rate limited after {attempts} attempts; retry in {retry_after:.0f}s")
        self.retry_after = retry_after
        self.attempts = attempts


@dataclass
class ApiClient:
    base_url: str
    max_attempts: int = 4
    max_wait_seconds: float = 5.0
    timeout_seconds: float = 10.0
    sleep: Callable[[float], None] = time.sleep
    on_retry: Callable[[str, str, float, int], None] | None = None  # (method, path, wait, attempt)
    retries_used: int = field(default=0, init=False)  # running count, shown in the demo

    def __post_init__(self) -> None:
        if urllib.parse.urlparse(self.base_url).scheme not in ("http", "https"):
            raise ValueError("base_url must be an http:// or https:// URL")

    def _request(self, method: str, path: str, body: Any = None, query: dict[str, Any] | None = None) -> Any:
        url = self.base_url.rstrip("/") + path
        if query:
            clean = {k: v for k, v in query.items() if v is not None}
            if clean:
                url += "?" + urllib.parse.urlencode(clean)
        data = json.dumps(body).encode() if body is not None else None

        for attempt in range(1, self.max_attempts + 1):
            req = urllib.request.Request(url, data=data, method=method)  # noqa: S310 (scheme checked above)
            req.add_header("Accept", "application/json")
            if data is not None:
                req.add_header("Content-Type", "application/json")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:  # noqa: S310 (fixed base URL)
                    return json.loads(resp.read() or b"null")
            except urllib.error.HTTPError as err:
                detail = err.read().decode(errors="replace")
                if err.code == 429:
                    wait = self._retry_after(err.headers.get("Retry-After"))
                    if attempt == self.max_attempts:
                        raise RateLimited(wait, attempt) from None
                    self.retries_used += 1
                    if self.on_retry:
                        self.on_retry(method, path, wait, attempt)
                    self.sleep(wait)
                    continue
                if err.code == 404:
                    raise NotFound(404, detail) from None
                raise ApiError(err.code, detail) from None
        raise AssertionError("unreachable")

    def _retry_after(self, header: str | None) -> float:
        try:
            wait = float(header) if header else 1.0
        except ValueError:
            wait = 1.0
        return min(max(wait, 0.0), self.max_wait_seconds)

    # ---- typed operations -------------------------------------------
    def list_tickets(self, status: str | None, project: str | None, limit: int) -> dict:
        return self._request("GET", "/tickets", query={"status": status, "project": project, "limit": limit})

    def get_ticket(self, ticket_id: str) -> dict:
        return self._request("GET", f"/tickets/{ticket_id}")

    def create_ticket(self, title: str, project: str, priority: str) -> dict:
        return self._request("POST", "/tickets", body={"title": title, "project": project, "priority": priority})

    def delete_ticket(self, ticket_id: str) -> dict:
        return self._request("DELETE", f"/tickets/{ticket_id}")

    def get_project(self, project_id: str) -> dict:
        return self._request("GET", f"/projects/{project_id}")

    def list_projects(self) -> dict:
        return self._request("GET", "/projects")

    def delete_project(self, project_id: str) -> dict:
        return self._request("DELETE", f"/projects/{project_id}")
