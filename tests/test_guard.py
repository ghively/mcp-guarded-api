import pytest

from guarded_api.guard import ConfirmationError, ConfirmationStore, DeletionBudget, Policy


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_protected_project_is_always_refused():
    policy = Policy(protected_projects=frozenset({"PRJ-BILLING"}), max_blast_radius=100)
    assert "protected" in policy.check_delete_project("PRJ-BILLING", ticket_count=0)


def test_blast_radius_counts_the_project_and_its_tickets():
    policy = Policy(protected_projects=frozenset(), max_blast_radius=8)
    assert policy.check_delete_project("PRJ-SANDBOX", ticket_count=7) is None  # 8 records: at the limit
    assert "over the limit" in policy.check_delete_project("PRJ-SANDBOX", ticket_count=8)


def test_ticket_in_protected_project_is_refused():
    policy = Policy()
    assert policy.check_delete_ticket({"id": "TCK-1008", "project": "PRJ-BILLING"})
    assert policy.check_delete_ticket({"id": "TCK-1001", "project": "PRJ-WEB"}) is None


def test_policy_reads_environment(monkeypatch):
    monkeypatch.setenv("GUARD_PROTECTED_PROJECTS", "PRJ-WEB, PRJ-MOBILE")
    monkeypatch.setenv("GUARD_MAX_BLAST_RADIUS", "3")
    policy = Policy.from_env()
    # Added to the default protected project, never replacing it.
    assert policy.protected_projects == {"PRJ-BILLING", "PRJ-WEB", "PRJ-MOBILE"}
    assert policy.max_blast_radius == 3
    assert policy.hourly_budget == 3  # follows the per-action limit unless set
    monkeypatch.setenv("GUARD_MAX_DELETES_PER_HOUR", "20")
    assert Policy.from_env().hourly_budget == 20


def test_deletion_budget_frees_up_after_an_hour():
    clock = FakeClock()
    budget = DeletionBudget(limit=8, clock=clock)
    budget.spend(5)
    clock.now = 1800
    budget.spend(3)
    assert "per hour" in budget.check(1)
    clock.now = 3601  # the first five are over an hour old, the other three are not
    assert budget.check(5) is None
    assert budget.check(6)


def test_defaults_protect_billing_and_require_the_user(monkeypatch):
    for name in ("GUARD_PROTECTED_PROJECTS", "GUARD_REQUIRE_USER_CONFIRMATION"):
        monkeypatch.delenv(name, raising=False)
    policy = Policy.from_env()
    assert policy.protected_projects == {"PRJ-BILLING"}
    assert policy.require_user_confirmation is True
    assert Policy().require_user_confirmation is True


def test_token_works_once_and_carries_its_own_arguments():
    store = ConfirmationStore()
    token = store.issue("delete_ticket", {"ticket_id": "TCK-1001"}, "summary")
    pending = store.redeem(token)
    assert pending.params == {"ticket_id": "TCK-1001"}
    with pytest.raises(ConfirmationError):
        store.redeem(token)


def test_token_expires():
    clock = FakeClock()
    store = ConfirmationStore(ttl_seconds=60, clock=clock)
    token = store.issue("delete_ticket", {"ticket_id": "TCK-1001"}, "summary")
    clock.now = 61
    with pytest.raises(ConfirmationError, match="expired"):
        store.redeem(token)


def test_unknown_token_is_rejected():
    with pytest.raises(ConfirmationError):
        ConfirmationStore().redeem("not-a-real-token")


def test_tokens_are_unique():
    store = ConfirmationStore()
    tokens = {store.issue("delete_ticket", {"ticket_id": "TCK-1001"}, "s") for _ in range(100)}
    assert len(tokens) == 100
