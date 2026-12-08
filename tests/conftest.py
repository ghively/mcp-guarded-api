import pytest

from guarded_api.mock_service import MockService


@pytest.fixture
def mock():
    """A fresh mock API with a rate limit high enough not to get in the way."""
    with MockService(rate_limit=1000) as svc:
        yield svc
