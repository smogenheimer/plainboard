import json
from datetime import datetime

from conftest import agents_by_slug, idle, wait_for
from plainboard.orchestration.limits_watcher import LimitsWatcher
from plainboard_protocol import LimitWindow
from test_orchestration import chat, make_dev, runner


def accounts(client) -> dict[str, dict]:
    return {a["label"]: a for a in client.get("/api/accounts").json()}


def limits_of(client, account_id: int) -> dict:
    return next(a for a in client.get("/api/limits").json()["accounts"] if a["account_id"] == account_id)


def turn(client, pid: int, agent_id: int, text: str = "SAY hi"):
    chat(client, agent_id, text)
    wait_for(lambda: idle(client, pid))
    return runner(client).specs[-1].credentials


def test_existing_sign_ins_become_accounts(client):
    found = accounts(client)
    assert (found["Claude"]["provider"], found["Claude"]["auth_mode"]) == ("claude_code", "runner_login")
    assert (found["Codex"]["provider"], found["Codex"]["auth_mode"]) == ("codex", "chatgpt")
    assert client.post("/api/accounts", json={"provider": "claude_code", "auth_mode": "chatgpt"}).status_code == 400
    added = client.post("/api/accounts", json={"provider": "claude_code", "auth_mode": "api_key", "secret": "sk-x"}).json()
    assert added["label"] == "Claude 2" and added["secret_set"] and "sk-x" not in client.get("/api/accounts").text


def test_runs_report_plan_limits_per_account(client, project):
    pid = project["id"]
    claude = accounts(client)["Claude"]
    client.patch(f"/api/accounts/{claude['id']}", json={"auth_mode": "oauth_token", "secret": "tok-a"})
    dev = make_dev(client, pid)
    assert limits_of(client, claude["id"])["windows"] == []
    creds = turn(client, pid, dev["id"], "LIMITS five_hour 0.9 3600\nLIMITS seven_day_opus 0.4 3600\nLIMITS seven_day 0.7 -10")
    assert (creds.claude_auth_mode, creds.claude_oauth_token) == ("oauth_token", "tok-a")
    body = limits_of(client, claude["id"])
    # The weekly window has reset.
    assert {w["name"]: w["utilization"] for w in body["windows"]} == {"five_hour": 0.9, "seven_day_opus": 0.4, "seven_day": 0.0} and body["updated_at"]
    # A report that lists all windows forgets the ones it leaves out: a plan that dropped a limit.
    turn(client, pid, dev["id"], "LIMITS seven_day 0.1 3600 ALL")
    assert [w["name"] for w in limits_of(client, claude["id"])["windows"]] == ["seven_day"]
    client.patch(f"/api/accounts/{claude['id']}", json={"auth_mode": "api_key"})
    body = limits_of(client, claude["id"])
    assert body["windows"] == [] and body["available"] is False


def test_limits_are_read_for_every_subscription(client, project):
    found = accounts(client)
    client.patch(f"/api/accounts/{found['Claude']['id']}", json={"auth_mode": "oauth_token"})
    key_account = client.post("/api/accounts", json={"provider": "codex", "auth_mode": "api_key", "secret": "sk-o"}).json()
    runner(client).limit_windows = [LimitWindow(name="seven_day", utilization=0.2), LimitWindow(name="codex_seven_day", utilization=0.5)]
    wait_for(lambda: limits_of(client, found["Codex"]["id"])["windows"])
    assert [w["name"] for w in limits_of(client, found["Claude"]["id"])["windows"]] == ["seven_day"]
    assert [w["name"] for w in limits_of(client, found["Codex"]["id"])["windows"]] == ["codex_seven_day"]
    assert all(creds.codex_account == "default" for provider, creds in runner(client).limit_calls if provider == "codex")  # the API key has no plan
    assert limits_of(client, key_account["id"])["available"] is False


def test_limits_are_read_without_anyone_looking(client, project):
    """A subscription that no agent uses, with the UI closed: the watcher reads its limits anyway."""
    claude = accounts(client)["Claude"]
    client.patch(f"/api/accounts/{claude['id']}", json={"auth_mode": "oauth_token"})
    runner(client).limit_windows = [LimitWindow(name="seven_day", utilization=0.3)]
    watcher = LimitsWatcher(client.app_ref.state.runs, 0.05)
    client.portal.call(watcher.start)
    try:
        wait_for(lambda: runner(client).limit_calls)  # no request for the limits, no turn
    finally:
        client.portal.call(watcher.stop)
    wait_for(lambda: limits_of(client, claude["id"])["windows"])
    assert limits_of(client, claude["id"])["windows"][0]["utilization"] == 0.3


def test_turns_go_to_the_subscription_with_room(client, project):
    pid = project["id"]
    first = accounts(client)["Claude"]
    client.patch(f"/api/accounts/{first['id']}", json={"auth_mode": "oauth_token", "secret": "tok-a"})
    second = client.post("/api/accounts", json={"provider": "claude_code", "label": "Second", "auth_mode": "oauth_token", "secret": "tok-b"}).json()
    dev = make_dev(client, pid)

    assert turn(client, pid, dev["id"], "LIMITS seven_day 0.97 3600").claude_oauth_token == "tok-a"
    assert turn(client, pid, dev["id"], "LIMITS seven_day 0.1 3600").claude_oauth_token == "tok-b"  # the first one is nearly full
    assert turn(client, pid, dev["id"]).claude_oauth_token == "tok-b"  # stays for the prompt cache

    paid = client.post("/api/accounts", json={"provider": "claude_code", "label": "Paid", "auth_mode": "api_key", "secret": "sk-paid"}).json()
    assert turn(client, pid, dev["id"]).claude_oauth_token == "tok-b"  # subscriptions come before API keys
    assert turn(client, pid, dev["id"], "LIMITS seven_day 1.0 3600").claude_oauth_token == "tok-b"
    # The first one has 3 % left: that rest is the supervisor's (#27), so the project goes on with the API key.
    creds = turn(client, pid, dev["id"])
    assert (creds.claude_auth_mode, creds.anthropic_api_key) == ("api_key", "sk-paid")

    client.patch(f"/api/accounts/{second['id']}", json={"enabled": True})
    client.patch(f"/api/agents/{dev['id']}", json={"account_id": paid["id"]})
    assert turn(client, pid, dev["id"]).anthropic_api_key == "sk-paid"  # pinned
    client.delete(f"/api/accounts/{paid['id']}")
    assert agents_by_slug(client, pid)["dev"]["account_id"] is None


def test_a_turn_turned_away_by_a_used_up_limit_runs_on_another_subscription(client, project):
    pid = project["id"]
    first = accounts(client)["Claude"]
    client.patch(f"/api/accounts/{first['id']}", json={"auth_mode": "oauth_token", "secret": "tok-a"})
    client.post("/api/accounts", json={"provider": "claude_code", "label": "Second", "auth_mode": "oauth_token", "secret": "tok-b"})
    dev = make_dev(client, pid)
    assert turn(client, pid, dev["id"]).claude_oauth_token == "tok-a"

    # The first one hits its 5-hour limit: the same turn runs again on the second one, and succeeds.
    specs = len(runner(client).specs)
    assert turn(client, pid, dev["id"], "REJECT tok-a five_hour 3600\nSAY done").claude_oauth_token == "tok-b"
    assert [s.credentials.claude_oauth_token for s in runner(client).specs[specs:]] == ["tok-a", "tok-b"]
    last = client.get(f"/api/projects/{pid}/runs?limit=1").json()[0]
    assert last["status"] == "succeeded" and "done" in last["result_text"]
    assert next(w for w in limits_of(client, first["id"])["windows"] if w["name"] == "five_hour")["status"] == "rejected"
    # The following turns stay off it until the reset.
    assert turn(client, pid, dev["id"]).claude_oauth_token == "tok-b"

    # Both used up: the turn fails with the provider's message, as before.
    specs = len(runner(client).specs)
    turn(client, pid, dev["id"], "REJECT tok-b five_hour 3600")
    assert len(runner(client).specs) == specs + 1
    assert client.get(f"/api/projects/{pid}/runs?limit=1").json()[0]["status"] == "failed"


def test_turns_go_to_the_most_usage_left_and_stay_while_the_cache_is_warm(client, project):
    """Percentages of plans of different sizes don't compare: half of a Max 20x is more than 90 % of a
    Max 5x. Moving costs the prompt cache, so a conversation only moves when that is cold anyway."""
    from datetime import timedelta

    from plainboard.db import sessionmaker
    from plainboard.models import Account, Conversation, Run, utcnow
    from plainboard.services import limits as limits_service
    from sqlalchemy import select, update

    pid = project["id"]
    big = accounts(client)["Claude"]
    client.patch(f"/api/accounts/{big['id']}", json={"auth_mode": "oauth_token", "secret": "tok-big"})
    small = client.post("/api/accounts", json={"provider": "claude_code", "label": "Small", "auth_mode": "oauth_token", "secret": "tok-small"}).json()
    runs = client.app_ref.state.runs
    # The provider names the first one's plan; the user gives the second one's size.
    runner(client).limit_plans = {"tok-big": ("Max 20x", 20.0)}
    wait_for(lambda: not (runs._limits_task and not runs._limits_task.done()))
    client.portal.call(runs._refresh_limits)
    assert (limits_of(client, big["id"])["plan"], limits_of(client, big["id"])["plan_size"]) == ("Max 20x", 20.0)
    assert client.patch(f"/api/accounts/{small['id']}", json={"plan_size": 5}).json()["plan_size"] == 5
    dev = make_dev(client, pid)

    async def report(**used: float) -> None:
        async with sessionmaker()() as s:
            for label, value in used.items():
                key = await s.scalar(select(Account.key).where(Account.label == {"big": "Claude", "small": "Small"}[label]))
                await limits_service.record(s, key, [LimitWindow(name="seven_day", utilization=value)])

    async def cool() -> None:  # the agent's last turn was two hours ago
        async with sessionmaker()() as s:
            await s.execute(update(Run).where(Run.agent_id == dev["id"]).values(finished_at=utcnow() - timedelta(hours=2)))
            await s.commit()

    async def new_session() -> None:  # its context was reset
        async with sessionmaker()() as s:
            await s.execute(update(Conversation).where(Conversation.agent_id == dev["id"]).values(provider_session_id=None))
            await s.commit()

    client.portal.call(lambda: report(big=0.5, small=0.1))
    assert turn(client, pid, dev["id"]).claude_oauth_token == "tok-big"  # 10 left against 4.5
    client.portal.call(lambda: report(big=0.85, small=0.1))
    assert turn(client, pid, dev["id"]).claude_oauth_token == "tok-big"  # 3 against 4.5: it stays for the cache
    client.portal.call(cool)
    assert turn(client, pid, dev["id"]).claude_oauth_token == "tok-small"  # the cache is cold anyway
    client.portal.call(lambda: report(big=0.8, small=0.9))
    assert turn(client, pid, dev["id"]).claude_oauth_token == "tok-small"  # 0.5 against 4, but warm
    client.portal.call(new_session)
    assert turn(client, pid, dev["id"]).claude_oauth_token == "tok-big"  # a fresh context has no cache to keep
    # Back to what the provider says (none for this one): as large as the others.
    assert client.patch(f"/api/accounts/{small['id']}", json={"plan_size": 0}).json()["plan_size"] is None


def test_usage_that_would_expire_is_used_first(client, project):
    """What is left of a subscription is lost when its window resets: room per hour until then
    decides. A conversation keeps its account while its cache is warm, and without one moves only
    for clearly more."""
    import time
    from datetime import timedelta

    from plainboard.db import sessionmaker
    from plainboard.models import Account, Conversation, Run, utcnow
    from plainboard.services import limits as limits_service
    from sqlalchemy import select, update

    pid = project["id"]
    big = accounts(client)["Claude"]
    client.patch(f"/api/accounts/{big['id']}", json={"auth_mode": "oauth_token", "secret": "tok-big", "plan_size": 20})
    client.post("/api/accounts", json={"provider": "claude_code", "label": "Small", "auth_mode": "oauth_token", "secret": "tok-small", "plan_size": 5})
    dev = make_dev(client, pid)

    async def report(label: str, value: float, hours: float | None) -> None:
        async with sessionmaker()() as s:
            key = await s.scalar(select(Account.key).where(Account.label == label))
            resets_at = int(time.time() + hours * 3600) if hours else None
            await limits_service.record(s, key, [LimitWindow(name="seven_day", utilization=value, resets_at=resets_at)])

    async def cool() -> None:
        async with sessionmaker()() as s:
            await s.execute(update(Run).where(Run.agent_id == dev["id"]).values(finished_at=utcnow() - timedelta(hours=2)))
            await s.commit()

    async def new_session() -> None:
        async with sessionmaker()() as s:
            await s.execute(update(Conversation).where(Conversation.agent_id == dev["id"]).values(provider_session_id=None))
            await s.commit()

    # 5 left for 2 hours against 10 for 5 days: the small one's would be lost.
    client.portal.call(report, "Claude", 0.5, 120)
    client.portal.call(report, "Small", 0.0, 2)
    assert turn(client, pid, dev["id"]).claude_oauth_token == "tok-small"
    # It has reset: a whole week ahead for 5, against 10 for 5 days.
    client.portal.call(report, "Small", 0.0, None)
    client.portal.call(cool)
    assert turn(client, pid, dev["id"]).claude_oauth_token == "tok-big"
    # 5 for 55 hours is a little more per hour than 10 for 120, not clearly: it stays.
    client.portal.call(report, "Small", 0.0, 55)
    client.portal.call(cool)
    assert turn(client, pid, dev["id"]).claude_oauth_token == "tok-big"
    # 5 for 30 hours is clearly more: a new session moves.
    client.portal.call(report, "Small", 0.0, 30)
    client.portal.call(new_session)
    assert turn(client, pid, dev["id"]).claude_oauth_token == "tok-small"
    # While the cache is warm it stays, however much better the other one gets, until its own is nearly full.
    client.portal.call(report, "Claude", 0.5, 2)
    assert turn(client, pid, dev["id"]).claude_oauth_token == "tok-small"
    client.portal.call(report, "Small", 0.96, 30)
    assert turn(client, pid, dev["id"]).claude_oauth_token == "tok-big"


def test_codex_accounts_have_their_own_sign_in(client, project):
    pid = project["id"]
    claude = accounts(client)["Claude"]
    other = client.post("/api/accounts", json={"provider": "codex", "label": "Team", "auth_mode": "chatgpt"}).json()
    dev = make_dev(client, pid, provider="codex")
    assert turn(client, pid, dev["id"]).codex_account == "default"
    assert client.patch(f"/api/agents/{dev['id']}", json={"account_id": claude["id"]}).status_code == 400
    client.patch(f"/api/agents/{dev['id']}", json={"account_id": other["id"]})
    assert turn(client, pid, dev["id"]).codex_account == "default"  # not signed in yet: never chosen (#84)
    client.post(f"/api/accounts/{other['id']}/signin")  # a new one is signed in in a private folder and kept here
    client.post(f"/api/accounts/{other['id']}/signin/code", json={"code": "good#code"})
    creds = turn(client, pid, dev["id"])
    assert creds.codex_account not in ("default", "") and creds.codex_auth_mode == "own_login" and creds.login_account == creds.codex_account and creds.login_files
    moved = client.patch(f"/api/agents/{dev['id']}", json={"provider": "claude_code"}).json()
    assert moved["account_id"] is None  # the pin belonged to Codex


def test_gemini_accounts_sign_in_with_google_or_a_key(client, project):
    """Gemini CLI (#160): a Google sign-in made in the browser is kept here and goes with each run; an API key too."""
    pid = project["id"]
    google = client.post("/api/accounts", json={"provider": "gemini_cli", "auth_mode": "google"}).json()
    assert google["label"] == "Gemini"
    dev = make_dev(client, pid, provider="gemini_cli")
    client.post(f"/api/accounts/{google['id']}/signin")
    client.post(f"/api/accounts/{google['id']}/signin/code", json={"code": "good#code"})
    creds = turn(client, pid, dev["id"])
    assert creds.gemini_auth_mode == "own_login" and creds.login_account not in ("default", "") and creds.login_files and creds.gemini_api_key is None
    key = client.post("/api/accounts", json={"provider": "gemini_cli", "auth_mode": "api_key", "secret": "gem-key"}).json()
    client.patch(f"/api/agents/{dev['id']}", json={"account_id": key["id"]})
    creds = turn(client, pid, dev["id"])
    assert creds.gemini_auth_mode == "api_key" and creds.gemini_api_key == "gem-key" and not creds.login_files


def test_codex_subscriptions_list_the_models_they_may_use(client, project):
    """Each Codex subscription says with its read of the limits which models it may use (#92): what any of them
    may use can be chosen, and a turn goes to a subscription that has the agent's model."""
    from plainboard_protocol import ModelInfo

    pid = project["id"]
    team = client.post("/api/accounts", json={"provider": "codex", "label": "Team", "auth_mode": "chatgpt"}).json()
    client.post(f"/api/accounts/{team['id']}/signin")
    client.post(f"/api/accounts/{team['id']}/signin/code", json={"code": "good#code"})
    sol, daybreak = ModelInfo(id="gpt-6.1-sol", label="Sol"), ModelInfo(id="gpt-daybreak-blue-latest", label="Daybreak Blue")
    runs, fake = client.app_ref.state.runs, runner(client)
    fake.limit_models = {"chatgpt": [sol], "own_login": [sol, daybreak]}
    wait_for(lambda: not (runs._limits_task and not runs._limits_task.done()))
    client.portal.call(runs._refresh_limits)
    found = accounts(client)
    assert (found["Codex"]["models"], found["Team"]["models"]) == (["gpt-6.1-sol"], ["gpt-6.1-sol", "gpt-daybreak-blue-latest"])
    codex = next(p for p in client.get("/api/meta").json()["providers"] if p["name"] == "codex")
    assert [m["id"] for m in codex["models"]] == ["gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-luna", "gpt-daybreak-blue-latest"]

    # Pinned to the subscription that does not have the model: the one that has it runs the turn.
    dev = make_dev(client, pid, provider="codex")
    client.patch(f"/api/agents/{dev['id']}", json={"account_id": found["Codex"]["id"], "model": "gpt-daybreak-blue-latest"})
    assert turn(client, pid, dev["id"]).codex_auth_mode == "own_login"
    client.patch(f"/api/agents/{dev['id']}", json={"model": "gpt-6.1-sol"})
    assert turn(client, pid, dev["id"]).codex_account == "default"
    # A model no list names (typed by hand) is not held back: it may run anywhere.
    client.patch(f"/api/agents/{dev['id']}", json={"model": "gpt-9-new"})
    assert turn(client, pid, dev["id"]).codex_account == "default"
    # In use, its list is still asked for every hour: a new model shows up without anything else.
    import time

    from plainboard.db import sessionmaker
    from plainboard.models import Account
    from plainboard.services import limits as limits_service
    from sqlalchemy import select

    async def in_use(checked_ago: float) -> None:
        async with sessionmaker()() as s:
            key = await s.scalar(select(Account.key).where(Account.label == "Team"))
            await limits_service.record(s, key, [LimitWindow(name="codex_seven_day", utilization=0.1)])
            await limits_service.record_plan(s, key, None, None)
            row, plans = await limits_service._plans(s)
            plans[key]["checked_at"] = int(time.time() - checked_ago)
            row.value = json.dumps(plans)
            await s.commit()

    fake.limit_models["own_login"] = [sol, daybreak, ModelInfo(id="gpt-7-sol", label="GPT-7-Sol")]
    client.portal.call(in_use, 600)
    client.portal.call(runs._refresh_limits)
    assert "gpt-7-sol" not in accounts(client)["Team"]["models"]
    client.portal.call(in_use, 3700)
    client.portal.call(runs._refresh_limits)
    assert accounts(client)["Team"]["models"][-1] == "gpt-7-sol"
    # Another kind of sign-in may offer other models: its list is asked anew.
    assert client.patch(f"/api/accounts/{team['id']}", json={"auth_mode": "api_key", "secret": "sk-o"}).json()["models"] == []


def test_only_a_subscription_without_a_fresh_report_is_asked(client, project):
    """A subscription in use reports its limits with every turn. One that PlainBoard has stopped
    using (nearly full) reports nothing any more: that one has to be asked, or its numbers stay."""
    import time

    from plainboard.db import sessionmaker
    from plainboard.models import Account
    from plainboard.services import limits as limits_service
    from sqlalchemy import select

    client.patch(f"/api/accounts/{accounts(client)['Claude']['id']}", json={"auth_mode": "oauth_token", "secret": "tok-in-use"})
    idle_account = client.post("/api/accounts", json={"provider": "claude_code", "auth_mode": "oauth_token", "secret": "tok-idle", "label": "Idle"}).json()
    runs = client.app_ref.state.runs

    async def report(label: str, age: float) -> None:
        async with sessionmaker()() as s:
            key = await s.scalar(select(Account.key).where(Account.label == label))
            await limits_service.record(s, key, [LimitWindow(name="seven_day", utilization=0.9)])
            await limits_service.record_plan(s, key, None, None)  # its plan was asked for a moment ago
            row, stored = await limits_service._stored(s)
            stored[key]["updated_at"] = int(time.time() - age)
            row.value = __import__("json").dumps({"accounts": stored})
            await s.commit()

    client.portal.call(report, "Claude", 30)  # a turn reported it half a minute ago
    client.portal.call(report, "Idle", 36 * 3600)  # its last turn was a day and a half ago
    wait_for(lambda: not (runs._limits_task and not runs._limits_task.done()))
    runner(client).limit_calls.clear()
    runner(client).limit_windows = [LimitWindow(name="seven_day", utilization=0.6)]
    client.portal.call(runs._refresh_limits)
    asked = [creds.claude_oauth_token for provider, creds in runner(client).limit_calls if provider == "claude_code"]
    assert asked == ["tok-idle"]
    assert limits_of(client, idle_account["id"])["windows"][0]["utilization"] == 0.6


def test_a_window_that_is_no_longer_reported_stops_counting(client, project, monkeypatch):
    """A window some requests report and others don't (a limit for certain models), or a plan that
    was reset early: its last number would stay for ever, and an account avoided because of it
    would never get the request that corrects it."""
    from plainboard.db import sessionmaker
    from plainboard.models import Account
    from plainboard.services import limits as limits_service
    from sqlalchemy import select

    claude = accounts(client)["Claude"]
    client.patch(f"/api/accounts/{claude['id']}", json={"auth_mode": "oauth_token", "secret": "tok"})
    clock = [float(int(limits_service.time.time()))]  # from now on: the sign-in is checked against the same clock
    monkeypatch.setattr(limits_service.time, "time", lambda: clock[0])

    async def report(**used: float) -> dict[str, float]:
        async with sessionmaker()() as s:
            key = await s.scalar(select(Account.key).where(Account.id == claude["id"]))
            await limits_service.record(s, key, [LimitWindow(name=name, utilization=value, resets_at=int(clock[0]) + 5 * 86400) for name, value in used.items()])
            return {key: value for key, value in (await limits_service.usage(s)).items()}

    key = client.portal.call(lambda: report(seven_day=0.89, seven_day_extra=0.95))
    assert list(key.values()) == [0.95]
    # Later reports bring only one of the two windows (they come from requests that don't touch the other).
    clock[0] += 3600
    assert list(client.portal.call(lambda: report(seven_day=0.6)).values()) == [0.95]  # an hour is nothing
    clock[0] += 3 * 3600
    assert list(client.portal.call(lambda: report(seven_day=0.57)).values()) == [0.57]
    assert [w["name"] for w in limits_of(client, claude["id"])["windows"]] == ["seven_day"]
    # A request that touches it reports it again: it counts again, with its new number.
    clock[0] += 60
    assert list(client.portal.call(lambda: report(seven_day_extra=0.33)).values()) == [0.57]
    assert {w["name"]: w["utilization"] for w in limits_of(client, claude["id"])["windows"]} == {"seven_day": 0.57, "seven_day_extra": 0.33}


def test_a_project_runs_on_the_subscription_it_names(client, project):
    """Two projects, two subscriptions: each uses up its own quota. An agent's own choice still wins."""
    pid = project["id"]
    first = accounts(client)["Claude"]
    client.patch(f"/api/accounts/{first['id']}", json={"auth_mode": "oauth_token", "secret": "tok-a"})
    second = client.post("/api/accounts", json={"provider": "claude_code", "label": "Second", "auth_mode": "oauth_token", "secret": "tok-b"}).json()
    dev = make_dev(client, pid)
    assert turn(client, pid, dev["id"]).claude_oauth_token == "tok-a"  # automatic

    assert client.patch(f"/api/projects/{pid}", json={"account_id": second["id"]}).json()["account_id"] == second["id"]
    assert turn(client, pid, dev["id"]).claude_oauth_token == "tok-b"
    client.patch(f"/api/agents/{dev['id']}", json={"account_id": first["id"]})
    assert turn(client, pid, dev["id"]).claude_oauth_token == "tok-a"  # the agent's own
    client.patch(f"/api/agents/{dev['id']}", json={"account_id": None})

    assert client.patch(f"/api/projects/{pid}", json={"account_id": 999}).status_code == 404
    client.delete(f"/api/accounts/{second['id']}")  # gone: the project is back on automatic
    assert client.get(f"/api/projects/{pid}").json()["account_id"] is None
    assert turn(client, pid, dev["id"]).claude_oauth_token == "tok-a"


def test_a_new_installation_is_not_set_up_until_its_admin_says_so(client):
    assert client.get("/api/settings").json()["values"]["setup_done"] is False
    client.put("/api/settings", json={"values": {"setup_done": True}})
    assert client.get("/api/settings").json()["values"]["setup_done"] is True


def test_a_model_server_of_one_s_own_is_an_account_with_its_address_and_models(client, project):
    """Providers that are an address (a model server, a model host): which ones exist is the runner's
    list. An agent can be given one once an account names a model, and a turn goes to the account
    that offers the agent's model."""
    pid = project["id"]
    meta = client.get("/api/meta").json()
    assert [p["name"] for p in meta["providers"]] == ["claude_code", "codex", "antigravity", "gemini_cli", "opencode_go"]
    assert [p["name"] for p in meta["endpoints"]] == ["ollama", "gemini"] and meta["endpoints"][0]["endpoint"]["key"] is False
    assert client.post("/api/accounts", json={"provider": "nowhere", "auth_mode": "api_key"}).status_code == 400
    assert client.post("/api/accounts", json={"provider": "ollama", "auth_mode": "chatgpt"}).status_code == 400

    home = client.post("/api/accounts", json={"provider": "ollama", "auth_mode": "api_key"}).json()
    assert (home["label"], home["endpoint_url"], home["models"], home["context_tokens"]) == ("Ollama", "", [], 0)
    # No model named yet: nothing an agent could run on.
    assert [p["name"] for p in client.get("/api/meta").json()["providers"]] == ["claude_code", "codex", "antigravity", "gemini_cli", "opencode_go"]
    assert client.post(f"/api/accounts/{home['id']}/models").json() == {"models": ["a-model", "b-model"]}
    assert runner(client).models_asked[0] == "ollama"

    changed = client.patch(f"/api/accounts/{home['id']}", json={"endpoint_url": " http://models.lan:11434 ", "models": ["coder", " coder ", "small-one"], "context_tokens": 64000}).json()
    assert (changed["endpoint_url"], changed["models"], changed["context_tokens"]) == ("http://models.lan:11434", ["coder", "small-one"], 64000)
    offered = {p["name"]: [m["id"] for m in p["models"]] for p in client.get("/api/meta").json()["providers"]}
    assert offered["ollama"] == ["coder", "small-one"] and "gemini" not in offered

    # An agent moves to it: without a model named for it, it gets one the provider has, for its summaries too.
    dev = make_dev(client, pid)
    moved = client.patch(f"/api/agents/{dev['id']}", json={"provider": "ollama"}).json()
    assert (moved["provider"], moved["model"], moved["summary_model"]) == ("ollama", "coder", "coder")
    creds = turn(client, pid, dev["id"])
    spec = runner(client).specs[-1]
    assert (spec.provider, spec.model) == ("ollama", "coder")
    assert (creds.endpoint_url, creds.endpoint_key, creds.endpoint_context) == ("http://models.lan:11434", None, 64000)

    # A second server of the same provider with other models: the turn goes where the agent's model is.
    client.post("/api/accounts", json={"provider": "ollama", "auth_mode": "api_key", "label": "Big box", "secret": "k-big", "endpoint_url": "http://big.lan:11434", "models": ["large-one"]})
    assert [p["models"] for p in client.get("/api/meta").json()["providers"] if p["name"] == "ollama"][0][2]["id"] == "large-one"
    client.patch(f"/api/agents/{dev['id']}", json={"model": "large-one"})
    creds = turn(client, pid, dev["id"])
    assert (creds.endpoint_url, creds.endpoint_key) == ("http://big.lan:11434", "k-big")
    client.patch(f"/api/agents/{dev['id']}", json={"model": "coder"})
    assert turn(client, pid, dev["id"]).endpoint_url == "http://models.lan:11434"  # not the account of its last turn

    # The manager's list of models names it, and not the providers nobody set up.
    manager = agents_by_slug(client, pid)["manager"]
    chat(client, manager["id"], "TOOL list_models {}")
    wait_for(lambda: idle(client, pid))
    messages = client.get(f"/api/agents/{manager['id']}/conversation").json()["messages"]
    listed = next(m["meta"]["result"] for m in messages if m["kind"] == "tool" and m["content"] == "list_models")
    assert "ollama: coder (medium), small-one (medium), large-one (medium)" in listed and "\ngemini:" not in listed


def test_a_project_can_be_limited_to_some_subscriptions(client, project):
    """A project shared with others must not draw on a subscription that is meant for something else:
    an admin names the ones it may use, and no choice inside the project gets around that."""
    from test_users import as_admin, new_user, sign_in

    pid = project["id"]
    own = accounts(client)["Claude"]
    client.patch(f"/api/accounts/{own['id']}", json={"auth_mode": "oauth_token", "secret": "tok-own"})
    shared = client.post("/api/accounts", json={"provider": "claude_code", "label": "Shared", "auth_mode": "oauth_token", "secret": "tok-shared"}).json()
    dev = make_dev(client, pid)
    assert client.get(f"/api/projects/{pid}").json()["account_ids"] == []  # any, as before
    assert turn(client, pid, dev["id"]).claude_oauth_token == "tok-own"

    # Limited to the shared one. An agent that was pinned to the other one is automatic again.
    client.patch(f"/api/agents/{dev['id']}", json={"account_id": own["id"]})
    assert client.put(f"/api/projects/{pid}/accounts", json={"account_ids": [shared["id"]]}).json()["account_ids"] == [shared["id"]]
    assert agents_by_slug(client, pid)["dev"]["account_id"] is None
    assert turn(client, pid, dev["id"]).claude_oauth_token == "tok-shared"
    # Used up or not: the other subscription does not step in.
    turn(client, pid, dev["id"], "LIMITS seven_day 1.0 3600")
    assert turn(client, pid, dev["id"]).claude_oauth_token == "tok-shared"
    # Nobody chooses another one, for an agent or for the project.
    assert client.patch(f"/api/agents/{dev['id']}", json={"account_id": own["id"]}).status_code == 400
    assert client.patch(f"/api/projects/{pid}", json={"account_id": own["id"]}).status_code == 400
    assert client.patch(f"/api/projects/{pid}", json={"account_id": shared["id"]}).status_code == 200
    assert client.put(f"/api/projects/{pid}/accounts", json={"account_ids": [999]}).status_code == 404

    # A provider the project has no subscription for: the turn fails and says why, instead of using another one.
    client.patch(f"/api/agents/{dev['id']}", json={"provider": "codex"})
    chat(client, dev["id"], "SAY hi")
    wait_for(lambda: idle(client, pid))
    failed = client.get(f"/api/projects/{pid}/runs?limit=1").json()[0]
    assert failed["status"] == "failed" and "may only use some of the installation's subscriptions, and none of them is for codex" in failed["error"]
    # Another project is not touched by any of this.
    other = client.post("/api/projects", json={"name": "Mine"}).json()["id"]
    mine = make_dev(client, other)
    assert turn(client, other, mine["id"]).claude_oauth_token == "tok-own"

    # It is the admin's call: the project's owner cannot lift it.
    friend = new_user(client, "frieda")
    assert client.put(f"/api/projects/{pid}/members/{friend['id']}", json={"role": "owner"}).status_code in (200, 201, 204)
    sign_in(client, "frieda", "frieda-password")
    assert client.put(f"/api/projects/{pid}/accounts", json={"account_ids": []}).status_code == 403
    assert client.patch(f"/api/projects/{pid}", json={"account_id": own["id"]}).status_code == 400
    assert client.get(f"/api/projects/{pid}").json()["account_ids"] == [shared["id"]]
    as_admin(client)
    assert client.put(f"/api/projects/{pid}/accounts", json={"account_ids": []}).json()["account_ids"] == []


def test_the_plan_size_the_user_gave_is_shown_with_the_limits(client):
    first = accounts(client)["Claude"]
    client.patch(f"/api/accounts/{first['id']}", json={"auth_mode": "oauth_token", "secret": "tok-a", "plan_size": 20})
    assert limits_of(client, first["id"])["plan_size"] == 20


def report_limits(client, **windows: tuple[float, str | None]) -> None:
    """Record a five_hour window per account label: (used, status)."""
    import time

    from plainboard.db import sessionmaker
    from plainboard.models import Account
    from plainboard.services import limits as limits_service
    from sqlalchemy import select

    async def record() -> None:
        async with sessionmaker()() as s:
            for label, (used, status) in windows.items():
                key = await s.scalar(select(Account.key).where(Account.label == label))
                await limits_service.record(s, key, [LimitWindow(name="five_hour", utilization=used, resets_at=int(time.time()) + 3600, status=status)])

    client.portal.call(record)


def test_turns_wait_while_every_subscription_is_used_up(client, project):
    """Production, 2026-11-21: the second subscription had hit its weekly limit until 14:00, the first
    then hit its 5-hour limit. There was no account to switch to, and every report and wake-up that
    followed started a turn that failed at once with the limit message."""
    pid = project["id"]
    first = accounts(client)["Claude"]
    client.patch(f"/api/accounts/{first['id']}", json={"auth_mode": "oauth_token", "secret": "tok-a"})
    client.post("/api/accounts", json={"provider": "claude_code", "label": "Second", "auth_mode": "oauth_token", "secret": "tok-b"})
    make_dev(client, pid)
    manager = agents_by_slug(client, pid)["manager"]
    report_limits(client, Claude=(1.0, "rejected"), Second=(1.0, "rejected"))

    # Someone who waits for an answer still gets one (here: the manager's chat), and is told the truth.
    specs = len(runner(client).specs)
    args = {"agent": "dev", "title": "Implement endpoints", "instructions": "SAY API done"}
    chat(client, manager["id"], "TOOL delegate " + json.dumps(args))
    wait_for(lambda: len(runner(client).specs) > specs and all(r["status"] != "running" for r in client.get(f"/api/projects/{pid}/runs").json()))
    assert "All subscriptions are used up until" in runner(client).specs[specs].prompt
    # The assignment waits instead of failing.
    (assignment,) = client.get(f"/api/projects/{pid}/assignments").json()
    assert next(r for r in client.get(f"/api/projects/{pid}/runs").json() if r["assignment_id"] == assignment["id"])["status"] == "queued"

    # The chat says why: which subscription is free first, the window that holds it, and when (#5).
    waiting = next(r for r in client.get(f"/api/projects/{pid}/runs").json() if r["assignment_id"] == assignment["id"])
    assert waiting["limit_wait"]["account"] in ("Claude", "Second") and waiting["limit_wait"]["until"]

    # One is free again: the assignment runs there.
    report_limits(client, Second=(0.1, "allowed"))
    runs = client.app_ref.state.runs
    client.portal.call(runs._wake.set)
    wait_for(lambda: client.get(f"/api/projects/{pid}/assignments").json()[0]["status"] == "done")
    assert next(s for s in runner(client).specs if "SAY API done" in s.prompt and "TOOL delegate" not in s.prompt).credentials.claude_oauth_token == "tok-b"


def test_after_a_limit_the_agent_is_told_the_subscriptions_are_available_again(client, project):
    from plainboard.orchestration.prompts import SUMMARY_SYSTEM

    pid = project["id"]
    first = accounts(client)["Claude"]
    client.patch(f"/api/accounts/{first['id']}", json={"auth_mode": "oauth_token", "secret": "tok-a"})
    client.post("/api/accounts", json={"provider": "claude_code", "label": "Second", "auth_mode": "oauth_token", "secret": "tok-b"})
    dev = make_dev(client, pid)
    turn(client, pid, dev["id"], "REJECT tok-a five_hour 3600\nREJECT tok-b five_hour 3600")
    messages = client.get(f"/api/agents/{dev['id']}/conversation").json()["messages"]
    assert [(m["role"], m["kind"], m["meta"]) for m in messages[-1:]] == [("system", "error", {"limit": True})]
    assert not any(m["role"] == "assistant" and "limit" in m["content"] for m in messages)

    report_limits(client, Second=(0.1, "allowed"))
    turn(client, pid, dev["id"])
    assert "Subscriptions: available again (the earlier limit message no longer applies)." in runner(client).specs[-1].prompt
    turn(client, pid, dev["id"])  # the agent has answered since: nothing more to say
    assert "Subscriptions" not in runner(client).specs[-1].prompt
    assert "never keep them" in SUMMARY_SYSTEM


def test_a_turn_without_a_single_step_is_not_a_finished_assignment(client, project):
    pid = project["id"]
    make_dev(client, pid)
    manager = agents_by_slug(client, pid)["manager"]

    # Once: it runs again and the assignment is done with its report.
    chat(client, manager["id"], "TOOL delegate " + json.dumps({"agent": "dev", "title": "First", "instructions": "EMPTY_ONCE\nSAY API done"}))
    wait_for(lambda: idle(client, pid) and client.get(f"/api/projects/{pid}/assignments").json()[0]["status"] != "running")
    (first,) = client.get(f"/api/projects/{pid}/assignments").json()
    assert (first["status"], first["result"]) == ("done", "API done")

    # Again on the second try: the assignment failed, and the manager is told so.
    chat(client, manager["id"], "TOOL delegate " + json.dumps({"agent": "dev", "title": "Second", "instructions": "EMPTY"}))
    wait_for(lambda: idle(client, pid) and len(client.get(f"/api/projects/{pid}/assignments").json()) == 2)
    second = next(a for a in client.get(f"/api/projects/{pid}/assignments").json() if a["title"] == "Second")
    assert second["status"] == "failed"
    run = next(r for r in client.get(f"/api/projects/{pid}/runs").json() if r["assignment_id"] == second["id"])
    assert run["status"] == "failed" and "without a single step" in run["error"]


def test_antigravity_accounts_signin_credentials_and_cleanup(client, project):
    from plainboard.orchestration.run_manager import _session_lost

    pid = project["id"]
    google = client.post("/api/accounts", json={"provider": "antigravity", "label": "Google Work", "auth_mode": "google"}).json()
    assert google["provider"] == "antigravity" and google["auth_mode"] == "google"
    assert client.post("/api/accounts", json={"provider": "antigravity", "auth_mode": "chatgpt"}).status_code == 400

    # Headless Google OAuth flow: start returns login_url + needs_code, submitting code signs in,
    # invalidates cached models, and immediately reads Antigravity plan limits without waiting for the cooldown.
    runner(client).limit_windows = [
        LimitWindow(name="antigravity_gemini_five_hour", utilization=0.25, resets_at=1_900_000_000),
        LimitWindow(name="antigravity_gemini_seven_day", utilization=0.1, resets_at=1_900_500_000),
    ]
    client.app_ref.state.runs._limits_asked = 1e12  # simulate active 5-minute global cooldown
    started = client.post(f"/api/accounts/{google['id']}/signin").json()
    assert started["needs_code"] is True and started["login_url"].startswith("https://accounts.google.com/")
    finished = client.post(f"/api/accounts/{google['id']}/signin/code", json={"code": "4/0A-code"}).json()
    assert finished["signed_in"] is True  # kept by PlainBoard (#84): its files, not the runner's home
    assert getattr(runner(client), "providers_forgotten", 0) >= 1
    agy_limits = limits_of(client, google["id"])
    assert [w["name"] for w in agy_limits["windows"]] == ["antigravity_gemini_five_hour", "antigravity_gemini_seven_day"]
    assert agy_limits["windows"][0]["utilization"] == 0.25

    # Signing out clears stored limits for the account.
    assert client.delete(f"/api/accounts/{google['id']}/signin").json()["signed_in"] is False
    assert limits_of(client, google["id"])["windows"] == []
    assert client.post(f"/api/accounts/{google['id']}/signin").json()["needs_code"] is True
    assert client.post(f"/api/accounts/{google['id']}/signin/code", json={"code": "4/0A-code"}).json()["signed_in"] is True

    # Agent on Antigravity receives isolated account key and equivalent models.
    dev = make_dev(client, pid, provider="antigravity")
    assert (dev["provider"], dev["model"], dev["summary_model"]) == ("antigravity", "gemini-4-argon", "gemini-3.8-flash")
    creds = turn(client, pid, dev["id"])
    assert creds.antigravity_auth_mode == "own_login" and creds.antigravity_account != "" and creds.login_files

    # API key mode sends gemini_api_key without runner sign-in.
    key_acc = client.post("/api/accounts", json={"provider": "antigravity", "label": "AI Studio", "auth_mode": "api_key", "secret": "AIza-secret"}).json()
    client.patch(f"/api/agents/{dev['id']}", json={"account_id": key_acc["id"]})
    api_creds = turn(client, pid, dev["id"])
    assert (api_creds.antigravity_auth_mode, api_creds.gemini_api_key) == ("api_key", "AIza-secret")

    # Deleting a Google account logs it out on the runner.
    assert client.delete(f"/api/accounts/{google['id']}").status_code == 204
    assert any(p == "antigravity" and act == "logout" for p, _k, act, _c in runner(client).account_actions)

    # Broken thinking signature error clears provider_session_id via _session_lost.
    assert _session_lost("Antigravity session can no longer be resumed (invalid thinking signature).")
    # Its stored conversation files are gone (#34): the next turn starts a fresh session instead of failing for ever.
    assert _session_lost("RuntimeError: Failed to read session 7f3c; retry, or load it with session/load")
    assert _session_lost("Antigravity session not found: 7f3c")


def test_opencode_go_accounts_limits_rotation_and_env_fallback(client, project, monkeypatch):
    from plainboard.orchestration.run_manager import _session_lost

    pid = project["id"]
    # Installation account falls back to OPENCODE_API_KEY env var when no secret is stored in DB.
    monkeypatch.setenv("OPENCODE_API_KEY", "oc-env-key")
    first = client.post("/api/accounts", json={"provider": "opencode_go", "label": "Go Primary", "auth_mode": "go_key"}).json()
    assert first["provider"] == "opencode_go" and first["auth_mode"] == "go_key" and first["secret_from_env"] is True
    assert client.post("/api/accounts", json={"provider": "opencode_go", "auth_mode": "api_key"}).status_code == 400

    # Agent on OpenCode Go picks equivalent medium / small models and receives opencode_api_key.
    dev = make_dev(client, pid, provider="opencode_go")
    assert (dev["provider"], dev["model"], dev["summary_model"]) == ("opencode_go", "minimax-m3", "deepseek-v4.1-flash")
    creds = turn(client, pid, dev["id"])
    assert creds.opencode_auth_mode == "go_key" and creds.opencode_api_key == "oc-env-key" and creds.login_files is None

    # Stored secret overrides env var, and Go plan limits (5h / 7d / monthly) are tracked on the subscription.
    runner(client).limit_windows = [
        LimitWindow(name="opencode_go_five_hour", utilization=0.3, resets_at=1_900_000_000),
        LimitWindow(name="opencode_go_seven_day", utilization=0.4, resets_at=1_900_500_000),
        LimitWindow(name="opencode_go_monthly", utilization=0.5, resets_at=1_902_000_000),
    ]
    client.patch(f"/api/accounts/{first['id']}", json={"secret": "oc-key-1"})
    creds_stored = turn(client, pid, dev["id"])
    assert creds_stored.opencode_api_key == "oc-key-1"

    runs = client.app_ref.state.runs
    wait_for(lambda: not (runs._limits_task and not runs._limits_task.done()))
    client.portal.call(runs._refresh_limits)
    go_limits = limits_of(client, first["id"])
    assert [w["name"] for w in go_limits["windows"]] == ["opencode_go_five_hour", "opencode_go_seven_day", "opencode_go_monthly"]
    assert go_limits["available"] is True

    # OpenCode session-not-found errors trigger a fresh session via _session_lost.
    assert _session_lost("OpenCode session not found: ses_missing")


def test_a_window_the_provider_no_longer_reports_is_gone_at_once(client):
    """Production, 2026-11-24 (#149): a subscription moved from Max to Ultra, which has no 5-hour
    window. Every report after that named only the weekly window, and the 5-hour window of the old
    plan (99 %) stayed for hours: the subscription counted as nearly used up."""
    import time

    from plainboard.db import sessionmaker
    from plainboard.models import Account
    from plainboard.services import limits as limits_service
    from sqlalchemy import select

    first = accounts(client)["Claude"]
    later = int(time.time()) + 3600

    def names() -> dict[str, float]:
        return {w["name"]: w["utilization"] for w in limits_of(client, first["id"])["windows"]}

    async def report(windows: list[tuple[str, float]], covers: list[str] | None = None, plan: tuple | None = None) -> None:
        async with sessionmaker()() as s:
            key = await s.scalar(select(Account.key).where(Account.label == "Claude"))
            if plan:
                await limits_service.record_plan(s, key, *plan)
            if windows:
                await limits_service.record(s, key, [LimitWindow(name=n, utilization=u, resets_at=later) for n, u in windows], covers=covers)

    client.portal.call(report, [("five_hour", 0.99), ("seven_day", 0.5), ("seven_day_opus", 0.3)], None, ("Max", 5.0))
    # A report of the changed window only keeps the others.
    client.portal.call(report, [("seven_day", 0.6)])
    assert names() == {"five_hour": 0.99, "seven_day": 0.6, "seven_day_opus": 0.3}
    # A report that speaks for the header windows drops the 5-hour one it leaves out, not the Opus one.
    client.portal.call(report, [("seven_day", 0.6)], ["five_hour", "seven_day", "seven_day_overage_included", "overage"])
    assert names() == {"seven_day": 0.6, "seven_day_opus": 0.3}
    # A window it still reports stays.
    client.portal.call(report, [("five_hour", 0.2), ("seven_day", 0.6)], ["five_hour", "seven_day"])
    assert names() == {"five_hour": 0.2, "seven_day": 0.6, "seven_day_opus": 0.3}
    # The same plan again changes nothing; a new plan forgets the old plan's limits.
    client.portal.call(report, [], None, ("Max", None))
    assert names() == {"five_hour": 0.2, "seven_day": 0.6, "seven_day_opus": 0.3}
    client.portal.call(report, [], None, ("Ultra", 10.0))
    assert names() == {} and limits_of(client, first["id"])["plan"] == "Ultra"


def test_a_deleted_subscription_leaves_no_mention_and_never_blocks_saving(client, project):
    """#162: a deleted subscription stayed in the project's list, and saving the project's settings failed
    with "Account not found". Deleting it removes it everywhere; one that is still stored is dropped on saving."""
    from test_permissions import friend
    from test_mcp_server import db
    from plainboard.models import Project

    pid = project["id"]
    gone = client.post("/api/accounts", json={"provider": "claude_code", "label": "Gone", "auth_mode": "oauth_token", "secret": "tok-gone"}).json()
    stays = client.post("/api/accounts", json={"provider": "claude_code", "label": "Stays", "auth_mode": "oauth_token", "secret": "tok-stays"}).json()
    dev = make_dev(client, pid)
    assert client.put(f"/api/projects/{pid}/accounts", json={"account_ids": [gone["id"], stays["id"]]}).status_code == 200
    assert client.patch(f"/api/projects/{pid}", json={"account_id": gone["id"]}).status_code == 200
    assert client.patch(f"/api/agents/{dev['id']}", json={"account_id": gone["id"]}).status_code == 200
    person = friend(client, account_ids=[gone["id"], stays["id"]])

    assert client.delete(f"/api/accounts/{gone['id']}").status_code == 204
    shown = client.get(f"/api/projects/{pid}").json()
    assert shown["account_ids"] == [stays["id"]] and shown["account_id"] is None
    assert agents_by_slug(client, pid)["dev"]["account_id"] is None  # chooses automatically again
    assert next(u for u in client.get("/api/users").json() if u["id"] == person["id"])["account_ids"] == [stays["id"]]
    assert turn(client, pid, dev["id"]).claude_oauth_token == "tok-stays"

    # A gone one still stored from before the fix: saving with it is no error, it is dropped; a new unknown one is refused.
    async def stale(s):
        project_row = await s.get(Project, pid)
        project_row.account_ids = [gone["id"], stays["id"]]
        await s.commit()

    db(stale)
    assert client.put(f"/api/projects/{pid}/accounts", json={"account_ids": [gone["id"], stays["id"]]}).json()["account_ids"] == [stays["id"]]
    assert client.put(f"/api/projects/{pid}/accounts", json={"account_ids": [gone["id"], stays["id"]]}).status_code == 404
    assert client.patch(f"/api/users/{person['id']}", json={"account_ids": [gone["id"]]}).status_code == 404


def test_an_assignment_cut_off_by_a_limit_goes_on_after_the_reset(client, project):
    """Issue #5: a turn that a used-up limit ended mid-work failed its assignment, and someone had to type
    "continue". Now the assignment stays open, and the same assignment goes on when the limit resets."""
    pid = project["id"]
    first = accounts(client)["Claude"]
    client.patch(f"/api/accounts/{first['id']}", json={"auth_mode": "oauth_token", "secret": "tok-a"})
    make_dev(client, pid)
    manager = agents_by_slug(client, pid)["manager"]

    args = {"agent": "dev", "title": "Implement endpoints", "instructions": "REJECT tok-a five_hour 3600"}
    chat(client, manager["id"], "TOOL delegate " + json.dumps(args))
    wait_for(lambda: any(r["status"] == "failed" and r["assignment_id"] for r in client.get(f"/api/projects/{pid}/runs").json()))
    (assignment,) = client.get(f"/api/projects/{pid}/assignments").json()
    wait_for(lambda: any(r["status"] == "queued" and r["agent_id"] == assignment["agent_id"] for r in client.get(f"/api/projects/{pid}/runs").json()))
    assert client.get(f"/api/projects/{pid}/assignments").json()[0]["status"] not in ("failed", "cancelled", "done")

    # The limit resets: the held turn goes on with the same assignment and finishes it.
    report_limits(client, Claude=(0.1, "allowed"))
    client.portal.call(client.app_ref.state.runs._wake.set)
    wait_for(lambda: client.get(f"/api/projects/{pid}/assignments").json()[0]["status"] == "done")
    resumed = runner(client).specs[-1]
    assert f"Go on with assignment #{assignment['id']}" in resumed.prompt and "usage limit" in resumed.prompt
    # The cut-off turn waited, it did not fail the work: statistics count it apart.
    days = client.get(f"/api/projects/{pid}/stats?days=7").json()["days"]
    assert sum(d["limited_runs"] for d in days) == 1 and sum(d["failed_runs"] for d in days) == 0


def test_an_assignment_cut_off_by_limits_too_often_fails(client, project):
    """The retries are a setting (limit_retries, 3 by default): used up, the assignment fails with the reason
    "limit retries exhausted", and the manager's report says so."""
    pid = project["id"]
    assert client.put("/api/settings", json={"values": {"limit_retries": 0}}).status_code == 200
    first = accounts(client)["Claude"]
    client.patch(f"/api/accounts/{first['id']}", json={"auth_mode": "oauth_token", "secret": "tok-a"})
    make_dev(client, pid)
    manager = agents_by_slug(client, pid)["manager"]
    args = {"agent": "dev", "title": "Implement endpoints", "instructions": "REJECT tok-a five_hour 3600"}
    chat(client, manager["id"], "TOOL delegate " + json.dumps(args))
    wait_for(lambda: [a["status"] for a in client.get(f"/api/projects/{pid}/assignments").json()] == ["failed"])
    (assignment,) = client.get(f"/api/projects/{pid}/assignments").json()
    assert assignment["result"].startswith("limit retries exhausted") and assignment["limit_wait"] is None
    from plainboard.models import InboxItem
    from sqlalchemy import select
    from test_mcp_server import db

    async def told(s):
        return list(await s.scalars(select(InboxItem.text).where(InboxItem.agent_id == manager["id"])))

    assert any(f"Assignment #{assignment['id']}" in text and "limit retries exhausted" in text for text in db(told))


def test_an_overload_waits_longer_each_time_with_one_notice(client, project, monkeypatch):
    """Issue #5: an overload retried at once, and all retries were gone within a second; every cut-off turn
    posted its own error and note. Now the same assignment goes on after a growing backoff, the chat has one
    notice for the whole streak, and the ticket shows the wait (reason, account, until) while it lasts."""
    from plainboard.services import accounts as account_service

    monkeypatch.setattr(account_service, "OVERLOAD_BACKOFF", (1, 2))
    pid = project["id"]
    first = accounts(client)["Claude"]
    client.patch(f"/api/accounts/{first['id']}", json={"auth_mode": "oauth_token", "secret": "tok-a"})
    dev = make_dev(client, pid)
    manager = agents_by_slug(client, pid)["manager"]
    args = {"agent": "dev", "title": "Implement endpoints", "instructions": "OVERLOAD 3"}
    chat(client, manager["id"], "TOOL delegate " + json.dumps(args))

    # While it waits, the assignment says why, on which subscription and until when.
    wait_for(lambda: ((client.get(f"/api/projects/{pid}/assignments").json() or [{}])[0].get("limit_wait") or {}).get("reason") == "overload")
    shown = client.get(f"/api/projects/{pid}/assignments").json()[0]["limit_wait"]
    assert shown["account"] == "Claude" and shown["until"] and not shown.get("resumed")

    wait_for(lambda: client.get(f"/api/projects/{pid}/assignments").json()[0]["status"] == "done", timeout=20)
    (assignment,) = client.get(f"/api/projects/{pid}/assignments").json()
    assert assignment["limit_wait"] is None
    turns = sorted((r for r in client.get(f"/api/projects/{pid}/runs").json() if r["assignment_id"] == assignment["id"]), key=lambda r: r["id"])
    assert [r["status"] for r in turns] == ["failed", "failed", "failed", "succeeded"]

    def gap(a, b) -> float:
        return (datetime.fromisoformat(b["started_at"].rstrip("Z")) - datetime.fromisoformat(a["finished_at"].rstrip("Z"))).total_seconds()

    assert gap(turns[0], turns[1]) >= 0.9 and gap(turns[1], turns[2]) >= 1.9 and gap(turns[2], turns[3]) >= 1.9

    messages = client.get(f"/api/agents/{dev['id']}/conversation").json()["messages"]
    (notice,) = [m for m in messages if m["kind"] == "limit"]
    assert not [m for m in messages if m["kind"] == "error"]
    assert notice["meta"]["reason"] == "overload" and notice["meta"]["tries"] == 3 and "retrying at" in notice["content"]
    assert sum("cut off by a used-up usage limit" in s.prompt for s in runner(client).specs) == 1
    days = client.get(f"/api/projects/{pid}/stats?days=7").json()["days"]
    assert sum(d["limited_runs"] for d in days) == 3 and sum(d["failed_runs"] for d in days) == 0


def test_only_an_overloaded_provider_counts_as_overload():
    from plainboard.orchestration.run_manager import _overloaded

    assert _overloaded('API Error: 529 {"type":"error","error":{"type":"overloaded_error"}}')
    assert _overloaded("503 Service Unavailable") and _overloaded("The model is overloaded, try again later")
    assert not _overloaded("Traceback, line 5291: KeyError") and not _overloaded("You've hit your limit") and not _overloaded(None)


async def test_limit_wait_uses_one_snapshot_and_ignores_a_reset_that_has_passed(monkeypatch):
    import time

    from plainboard.models import Account, Agent
    from plainboard.services import accounts as service

    account = Account(key="subscription", label="Test plan", auth_mode="runner_login")
    agent = Agent(provider="claude_code", model="claude-sonnet")
    reset = int(time.time()) + 120
    snapshots = []

    async def candidates(*args):
        return [account]

    async def windows(_session):
        return {account.key: snapshots.pop(0)}

    monkeypatch.setattr(service, "_candidates", candidates)
    monkeypatch.setattr(service.limits_service, "windows", windows)
    full = LimitWindow(name="five_hour", utilization=0.97, resets_at=reset)
    room = full.model_copy(update={"utilization": 0.5})
    expired = full.model_copy(update={"resets_at": reset - 240})
    snapshots.extend([[full], [room], [expired]])

    assert await service.limit_wait(None, agent) == {"account": "Test plan", "window": "five_hour", "until": reset}
    assert await service.limit_wait(None, agent) is None
    assert await service.limit_wait(None, agent) is None


def test_reusing_limit_notice_records_a_cutoff_after_a_new_reply(client, project):
    from plainboard.db import sessionmaker
    from plainboard.models import Agent, Assignment, Message, Run, RunTrigger
    from plainboard.orchestration.run_manager import _limit_since_answer
    from plainboard.services.agents import conversation_for

    pid = project["id"]
    agent_id = agents_by_slug(client, pid)["manager"]["id"]
    manager = client.app_ref.state.runs

    async def run():
        async with sessionmaker()() as s:
            agent = await s.get(Agent, agent_id)
            conv = await conversation_for(s, agent_id)
            a = Assignment(project_id=pid, agent_id=agent_id, title="Retry", instructions="")
            s.add(a)
            await s.flush()
            cut = Run(project_id=pid, agent_id=agent_id, assignment_id=a.id, trigger=RunTrigger.ASSIGNMENT, error="503 Service Unavailable")
            s.add(cut)
            await s.flush()
            await manager._limit_wait(s, cut, a, agent, 1, 3)
            notice = a.limit_wait["message_id"]
            assert await _limit_since_answer(s, conv.id)
            s.add(Message(conversation_id=conv.id, role="assistant", kind="text", content="Still working"))
            await s.commit()
            assert not await _limit_since_answer(s, conv.id)
            await manager._limit_wait(s, cut, a, agent, 2, 3)
            assert a.limit_wait["message_id"] == notice
            assert await _limit_since_answer(s, conv.id)
            s.add(Message(conversation_id=conv.id, role="assistant", kind="text", content="Finished"))
            await s.commit()
            assert not await _limit_since_answer(s, conv.id)

    client.portal.call(run)


def test_update_usage_limits_reports_a_failed_or_frozen_reading(client, monkeypatch):
    """#27: the person's button answers with an error, not stale values after a long wait, and still reads at most once a minute."""
    import time

    from plainboard.api import system

    fake, runs = runner(client), client.app_ref.state.runs
    wait_for(lambda: not (runs._limits_task and not runs._limits_task.done()))
    assert client.post("/api/limits/refresh").status_code == 200
    calls = len(fake.limit_calls)
    assert calls and client.post("/api/limits/refresh").status_code == 200 and len(fake.limit_calls) == calls  # once a minute

    # A background refresh skips the accounts that just reported: it does not count as the person's reading.
    runs._limits_read = 0.0

    async def background():
        runs.refresh_limits(force=True)

    client.portal.call(background)
    wait_for(lambda: runs._limits_task.done())
    calls = len(fake.limit_calls)
    assert client.post("/api/limits/refresh").status_code == 200 and len(fake.limit_calls) > calls

    runs._limits_read = 0.0
    fake.limits_fail = True
    failed = client.post("/api/limits/refresh")
    assert failed.status_code == 502 and "Could not read the usage limits now" in failed.text
    assert client.post("/api/limits/refresh").status_code == 502  # again within the minute: the error, not the old values

    fake.limits_fail, fake.limits_hang = False, 1.0
    runs._limits_read = 0.0
    monkeypatch.setattr(system, "READ_LIMITS_TIMEOUT", 0.2)
    started = time.monotonic()
    assert client.post("/api/limits/refresh").status_code == 502
    assert time.monotonic() - started < 0.9
    wait_for(lambda: runs._limits_task.done())
    # The reading went on and succeeded: within the minute it is the answer, not the timeout.
    fake.limits_hang, calls = 0.0, len(fake.limit_calls)
    assert client.post("/api/limits/refresh").status_code == 200 and len(fake.limit_calls) == calls

    # A reading without a timeout (the limit pause's) hides a failure: the button does not take it for its own.
    runs._limits_read, fake.limits_fail = 0.0, True

    async def unseen():
        await runs.read_limits_now()

    client.portal.call(unseen)
    assert client.post("/api/limits/refresh").status_code == 502


def test_update_usage_limits_waits_once_across_a_reading_already_going_on(client, monkeypatch):
    """The button's waiting limit covers the reading it waits for first and its own: not each of them in turn."""
    import asyncio

    from plainboard.api import system

    fake, runs = runner(client), client.app_ref.state.runs
    wait_for(lambda: not (runs._limits_task and not runs._limits_task.done()))
    monkeypatch.setattr(system, "READ_LIMITS_TIMEOUT", 1.0)
    runs._limits_read, fake.limits_hang = 0.0, 0.6

    async def going_on():  # a background reading that ends within the limit
        runs._limits_task = asyncio.create_task(asyncio.sleep(0.6))

    client.portal.call(going_on)
    assert client.post("/api/limits/refresh").status_code == 502  # 0.6 + 0.6: past the one limit
    wait_for(lambda: runs._limits_task.done())
