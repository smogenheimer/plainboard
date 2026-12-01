"""Plain Budget (#24): a share of each usage window PlainBoard may use, per subscription, lowered per project."""

from conftest import agents_by_slug, wait_for
from test_accounts import accounts
from test_limit_pause import record, tick, two_subscriptions
from test_orchestration import make_dev


def budget(client, label: str, **shares) -> dict:
    response = client.patch(f"/api/accounts/{accounts(client)[label]['id']}", json={"budgets": shares})
    assert response.status_code == 200, response.text
    return response.json()


def call(client, pid: int, slug: str, what):
    """Run ``what(session, agent)`` against the service layer for the project's agent ``slug``."""
    from plainboard.db import sessionmaker
    from plainboard.models import Agent

    agent_id = agents_by_slug(client, pid)[slug]["id"]

    async def go():
        async with sessionmaker()() as s:
            return await what(s, await s.get(Agent, agent_id))

    return client.portal.call(go)


def picked(client, pid: int) -> str:
    from plainboard.services import accounts as service

    async def what(s, agent):
        return (await service.pick(s, "claude_code", agent, fresh=True)).label

    return call(client, pid, "dev", what)


def test_account_choice_switches_at_the_budget_line(client, project):
    pid = project["id"]
    two_subscriptions(client)
    make_dev(client, pid)
    record(client, Claude=0.55, Second=0.8)
    assert picked(client, pid) == "Claude"  # more room, no budget yet
    budget(client, "Claude", five_hour=0.5)
    assert picked(client, pid) == "Second"  # Claude is over its 5-hour budget
    budget(client, "Claude", five_hour=0.6)
    assert picked(client, pid) == "Second"  # below the line, but less room left under it than Second has
    budget(client, "Claude", five_hour=0.9)
    assert picked(client, pid) == "Claude"


def test_the_project_pauses_once_every_subscription_is_over_budget_and_goes_on_after_the_reset(client, project):
    pid = project["id"]
    two_subscriptions(client)
    make_dev(client, pid)
    budget(client, "Claude", five_hour=0.5)
    budget(client, "Second", five_hour=0.7)
    record(client, Claude=0.6, Second=0.65)
    assert tick(client) == (0, 0)  # Second still has room under its budget
    record(client, resets_in=2, Claude=0.6, Second=0.75)
    assert tick(client) == (1, 0)
    body = client.get(f"/api/projects/{pid}").json()
    assert body["limit_paused_at"] and body["limit_resumes_at"]
    assert body["limit_budget"]["window"] == "five_hour" and body["limit_budget"]["budget"] in (0.5, 0.7)
    # Its queued work shows the wait, with the budget, although no turn of it starts (#24).
    dev = agents_by_slug(client, pid)["dev"]["id"]

    async def queue():
        from plainboard.db import sessionmaker
        from plainboard.models import Assignment

        async with sessionmaker()() as s:
            s.add(Assignment(project_id=pid, agent_id=dev, title="Held", instructions="SAY done"))
            await s.commit()

    client.portal.call(queue)
    wait = next(a for a in client.get(f"/api/projects/{pid}/agents").json() if a["id"] == dev)["limit_wait"]
    assert wait["reason"] == "five_hour" and wait["budget"] in (0.5, 0.7) and wait["account"] in ("Claude", "Second") and wait["until"]
    wait_for(lambda: tick(client) == (0, 1), timeout=6)  # the windows reset: it goes on by itself
    body = client.get(f"/api/projects/{pid}").json()
    assert body["limit_paused_at"] is None and body["limit_budget"] is None


def test_a_queued_turn_says_which_budget_holds_it(client, project):
    from plainboard.orchestration import prompts
    from plainboard.services import accounts as service

    pid = project["id"]
    two_subscriptions(client)
    make_dev(client, pid)
    client.patch(f"/api/projects/{pid}", json={"limit_pause": False})
    budget(client, "Claude", five_hour=0.5)
    budget(client, "Second", five_hour=0.5)
    record(client, Claude=0.6, Second=0.7)
    wait = call(client, pid, "dev", service.limit_wait)
    assert wait["window"] == "five_hour" and wait["budget"] == 0.5 and wait["until"]
    held = call(client, pid, "dev", lambda s, agent: service.cut_off_wait(s, agent, None, False, None))[0]
    assert "Plain Budget 50 % reached" in prompts.limit_notice(held | {"tries": 1, "of": 3}, 7, "UTC")
    # The real limit near its end is no budget's doing.
    record(client, Claude=0.97, Second=0.98)
    assert "budget" not in call(client, pid, "dev", service.limit_wait)
    # The supervisor is not bound by a budget.
    record(client, Claude=0.6, Second=0.7)

    async def as_supervisor(s, agent):
        agent.supervisor = True
        try:
            return await service.used_up_until(s, agent)
        finally:
            await s.rollback()

    assert call(client, pid, "dev", as_supervisor) is None

    # PlainBoard's own background work (a summary, a cleanup) is held by the budget too; the raw reserve is not reached.
    async def background(s, agent):
        account = await service.pick(s, "claude_code", agent, fresh=True)
        return await service.held_back(s, account, agent), service.kept_back(account, await service.limits_service.windows(s), agent)

    assert call(client, pid, "dev", background) == (True, False)


def test_a_projects_own_budget_lowers_the_subscriptions_never_raises_it(client, project):
    from plainboard.services import accounts as service

    pid = project["id"]
    other = client.post("/api/projects", json={"name": "Other"}).json()["id"]
    two_subscriptions(client)
    make_dev(client, pid)
    make_dev(client, other)
    record(client, Claude=0.6, Second=0.6)
    assert client.patch(f"/api/projects/{pid}", json={"budgets": {"five_hour": 0.5}}).json()["budgets"] == {"five_hour": 0.5}
    assert tick(client) == (1, 0)  # this project only
    assert client.get(f"/api/projects/{other}").json()["limit_paused_at"] is None
    assert client.get(f"/api/projects/{pid}").json()["limit_budget"] == {"account": "Claude", "window": "five_hour", "budget": 0.5}

    # A higher share than the subscription's does not raise it.
    budget(client, "Claude", five_hour=0.4)
    budget(client, "Second", five_hour=0.4)
    client.patch(f"/api/projects/{pid}", json={"budgets": {"five_hour": 0.9}})
    assert tick(client) == (1, 0)  # the other project is over the subscriptions' budget now; this one stays paused
    async def summary_of(s, agent):
        from plainboard.models import Project

        return await service.budget_summary(s, await s.get(Project, agent.project_id))

    assert call(client, pid, "dev", summary_of) == "Claude: five_hour 40%; Second: five_hour 40%; this project's own (lowers them): five_hour 90%"


def test_budgets_are_validated(client, project):
    pid = project["id"]
    account = accounts(client)["Claude"]["id"]
    for bad in ({"five_hour": 1.5}, {"five_hour": 0}, {"five_hour": -0.2}, {"": 0.5}):
        assert client.patch(f"/api/accounts/{account}", json={"budgets": bad}).status_code == 422, bad
        assert client.patch(f"/api/projects/{pid}", json={"budgets": bad}).status_code == 422, bad
    # 1 or nothing: no budget.
    assert budget(client, "Claude", five_hour=1, seven_day=0.7, seven_day_opus=None)["budgets"] == {"seven_day": 0.7}
    assert client.patch(f"/api/projects/{pid}", json={"budgets": {"five_hour": 1.0, "seven_day": 0.25}}).json()["budgets"] == {"seven_day": 0.25}
    assert client.patch(f"/api/projects/{pid}", json={"budgets": {}}).json()["budgets"] is None
    assert budget(client, "Claude")["budgets"] is None
