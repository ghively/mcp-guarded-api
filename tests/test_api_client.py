import time
from email.utils import formatdate

import pytest

from guarded_api.api_client import ApiClient, ApiError, NotFound, RateLimited, Unreachable
from guarded_api.mock_service import MockService


def test_reads_and_writes(mock):
    api = ApiClient(mock.url)
    assert api.list_tickets(status=None, project="PRJ-WEB", limit=50)["total"] == 9
    created = api.create_ticket("New ticket", "PRJ-WEB", "high")
    assert api.get_ticket(created["id"])["priority"] == "high"


def test_missing_ticket_raises_not_found(mock):
    with pytest.raises(NotFound):
        ApiClient(mock.url).get_ticket("TCK-9999")


def test_waits_and_retries_on_429():
    waits = []
    with MockService(rate_limit=2) as svc:
        api = ApiClient(svc.url, sleep=lambda s: (waits.append(s), svc.state.reset()))
        for _ in range(5):
            api.get_ticket("TCK-1001")
    assert api.retries_used >= 1
    assert all(w == 1.0 for w in waits)  # whole seconds from Retry-After


def test_gives_up_after_max_attempts():
    with MockService(rate_limit=0) as svc:
        api = ApiClient(svc.url, max_attempts=3, sleep=lambda s: None)
        with pytest.raises(RateLimited) as info:
            api.get_ticket("TCK-1001")
    assert info.value.attempts == 3
    assert api.retries_used == 2


def test_retry_after_is_capped():
    api = ApiClient("http://unused", max_wait_seconds=5)
    assert api._retry_after("3600") == 5
    assert api._retry_after("garbage") == 1.0
    assert api._retry_after(None) == 1.0
    assert api._retry_after("nan") == 1.0
    assert api._retry_after("inf") == 5
    assert api._retry_after("-3") == 0


def test_retry_after_can_be_a_date():
    api = ApiClient("http://unused", max_wait_seconds=60)
    assert 25 < api._retry_after(formatdate(time.time() + 30, usegmt=True)) <= 30
    assert api._retry_after(formatdate(time.time() - 30, usegmt=True)) == 0


@pytest.mark.parametrize("body", [b"<html>not json</html>", b"\xff\xfe", b""])
def test_an_unusable_reply_is_unreachable_not_a_crash(mock, monkeypatch, body):
    def reply(self):
        self.send_response(200)
        self.send_header("Content-Length", "100" if not body else str(len(body)))  # empty body: cut off early
        self.end_headers()
        self.wfile.write(body)

    monkeypatch.setattr(mock.httpd.RequestHandlerClass, "do_GET", reply)
    with pytest.raises(Unreachable) as info:
        ApiClient(mock.url).get_ticket("TCK-1001")
    assert info.value.status == 0


def test_an_error_whose_text_is_cut_off_keeps_its_status(mock, monkeypatch):
    def reply(self):
        self.send_response(503)
        self.send_header("Content-Length", "100")
        self.end_headers()

    monkeypatch.setattr(mock.httpd.RequestHandlerClass, "do_GET", reply)
    with pytest.raises(ApiError) as info:
        ApiClient(mock.url).get_ticket("TCK-1001")
    assert info.value.status == 503


def test_a_reply_that_never_comes_is_unreachable(mock, monkeypatch):
    monkeypatch.setattr(mock.httpd.RequestHandlerClass, "do_GET", lambda self: time.sleep(1))
    with pytest.raises(Unreachable):
        ApiClient(mock.url, timeout_seconds=0.1).get_ticket("TCK-1001")


def test_only_http_urls_are_accepted():
    with pytest.raises(ValueError):
        ApiClient("file:///etc/passwd")
