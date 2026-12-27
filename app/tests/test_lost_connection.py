"""The database connection breaks while a turn is prepared or its end is written: the turn is not lost."""

import pytest
from conftest import POSTGRES, idle, runs_of, wait_for
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from test_flow import assignments, chat, delegate, make_member, manager_of, runner
from test_search import embedder  # noqa: F401 (a fixture)

from plainboard.db import sessionmaker
from plainboard.models import Assignment, InboxItem, Message, Task, TaskTransition
from plainboard.orchestration import inbox, run_manager
from plainboard.services import mcp, timing


def rows(client, query) -> list:
    async def read():
        async with sessionmaker()() as s:
            return list((await s.scalars(query)).all())

    return client.portal.call(read)


def breaking(monkeypatch, module, name: str, times: int) -> dict:
    """``name(session, ...)`` works, then its session loses the connection and somebody hides that, this many times."""
    original, state = getattr(module, name), {"left": times, "broke": 0}

    async def broken(s, *args, **kwargs):
        result = await original(s, *args, **kwargs)
        if state["left"] > 0:
            state["left"] -= 1
            state["broke"] += 1
            if POSTGRES:
                try:
                    await s.execute(text("SELECT pg_terminate_backend(pg_backend_pid())"))
                except Exception:
                    pass
            else:
                await (await s.connection()).invalidate()
        return result

    monkeypatch.setattr(module, name, broken)
    return state


def order(client, pid: int) -> tuple[dict, dict]:
    """A member with an unread update and an assignment for a ticket in To Do. It starts with ``go``."""
    dev = make_member(client, pid)
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Fix it"}).json()

    async def push() -> None:
        async with sessionmaker()() as s:
            await inbox.push(s, dev["id"], "the update it has not read")

    client.portal.call(push)
    assert client.patch(f"/api/projects/{pid}", json={"parallel_agents": 0}).status_code == 200
    chat(client, manager_of(client, pid)["id"], delegate("dev", "Fix it", "SAY fixed", ticket_number=task["number"], finish_on_landing=True))
    wait_for(lambda: [r["status"] for r in runs_of(client, pid)].count("succeeded") == 1)
    return dev, task


def go(client, pid: int) -> None:
    runs = client.app_ref.state.runs
    stream = runs._stream

    async def look(spec, ctx):
        if ctx.task_id:
            async with sessionmaker()() as s:
                assignment, task = await s.get(Assignment, ctx.assignment_id), await s.get(Task, ctx.task_id)
                runs.marks_landing = assignment.finish_on_landing_at == task.updated_at
        return await stream(spec, ctx)

    runs._stream = look
    assert client.patch(f"/api/projects/{pid}", json={"parallel_agents": 2}).status_code == 200


def unread(client, dev: dict) -> list[str]:
    return rows(client, select(InboxItem.text).where(InboxItem.agent_id == dev["id"], InboxItem.consumed_at.is_(None)))


def at_rest(client, pid: int) -> bool:
    """No turn is queued or runs, and the last one is over: its end is in the database a moment before that. Asked
    twice, as the end of a turn may start another one (the manager's, for the report)."""
    runs = client.app_ref.state.runs
    return not runs._running and idle(client, pid) and not runs._running


def ran_once(client, pid: int, dev: dict, task: dict) -> None:
    wait_for(lambda: assignments(client, pid)[0]["status"] in ("done", "failed") and at_rest(client, pid))
    (assignment,) = assignments(client, pid)
    assert (assignment["status"], assignment["result"]) == ("done", "fixed")
    (run,) = runs_of(client, pid, agent_id=dev["id"])
    assert run["status"] == "succeeded"
    (spec,) = [s for s in runner(client).specs if s.run_id == str(run["id"])]
    assert spec.prompt.count("the update it has not read") == 1
    (message,) = rows(client, select(Message).where(Message.run_id == run["id"], Message.role == "user"))
    assert message.meta["inbox"] == ["the update it has not read"] and unread(client, dev) == []
    assert len(rows(client, select(TaskTransition).where(TaskTransition.task_number == task["number"], TaskTransition.status == "in_progress"))) == 1
    assert client.app_ref.state.runs.marks_landing  # its own move to In Progress does not keep the ticket from closing with the branch
    assert not client.app_ref.state.runs._tokens


# After the first commits, in the middle, and as the last thing before the runner gets the turn.
# The fork takes the updates with consume_items: it keeps the items to give them back (kept_back).
STEPS = pytest.mark.parametrize("module, name", [(inbox, "consume_items"), (timing, "cached_overview"), (mcp, "specs_for_agent")])


@STEPS
def test_a_connection_lost_while_a_turn_is_prepared_is_made_good(client, project, monkeypatch, module, name):
    monkeypatch.setattr(run_manager, "START_PAUSES", (0.01, 0.01))
    dev, task = order(client, project["id"])
    state = breaking(monkeypatch, module, name, 1)
    go(client, project["id"])
    ran_once(client, project["id"], dev, task)
    assert state["broke"] == 1


@STEPS
def test_while_the_connection_keeps_breaking_the_assignment_waits_in_the_queue(client, project, monkeypatch, module, name):
    monkeypatch.setattr(run_manager, "START_PAUSES", (0.01, 0.01))
    monkeypatch.setattr(run_manager, "START_HOLD_SECONDS", 60.0)  # it does not start again while the test looks
    pid, runs = project["id"], client.app_ref.state.runs
    dev, task = order(client, pid)
    state = breaking(monkeypatch, module, name, 1000)
    go(client, pid)
    wait_for(lambda: runs._start_holds and not runs._running)
    (run,) = runs_of(client, pid, agent_id=dev["id"])
    assert (run["status"], run["started_at"], assignments(client, pid)[0]["status"]) == ("queued", None, "queued")
    assert unread(client, dev) == ["the update it has not read"] and not runs._tokens
    assert rows(client, select(Message).where(Message.run_id == run["id"])) == []
    assert state["broke"] == 3  # not again and again
    monkeypatch.setattr(run_manager, "START_HOLD_SECONDS", 0.2)
    state["left"] = 3

    async def hold_over() -> None:
        runs._start_holds.clear()
        runs._wake.set()

    client.portal.call(hold_over)
    ran_once(client, pid, dev, task)  # after another hold, which ends by itself
    assert state["broke"] == 6


def test_a_connection_lost_as_the_last_step_of_preparing_leaves_no_token(client, project, monkeypatch):
    """The session breaks when it closes: all is prepared, but nobody gets it."""
    monkeypatch.setattr(run_manager, "START_PAUSES", (0.01, 0.01))
    runs, broke = client.app_ref.state.runs, []
    prepare = runs._prepare

    async def broken(run_id, before):
        prepared = await prepare(run_id, before)
        if not broke:
            broke.append(run_id)
            raise DBAPIError("ROLLBACK", None, Exception("gone"), connection_invalidated=True)
        return prepared

    dev, task = order(client, project["id"])
    monkeypatch.setattr(runs, "_prepare", broken)
    go(client, project["id"])
    ran_once(client, project["id"], dev, task)
    assert broke


def test_any_other_error_while_a_turn_is_prepared_still_fails_it(client, project, monkeypatch):
    dev, _ = order(client, project["id"])

    async def wrong(s, *args, **kwargs):
        await s.execute(text("SELECT nothing FROM nowhere"))

    monkeypatch.setattr(mcp, "specs_for_agent", wrong)
    go(client, project["id"])
    wait_for(lambda: assignments(client, project["id"])[0]["status"] == "failed")
    (run,) = runs_of(client, project["id"], agent_id=dev["id"])
    assert run["status"] == "failed" and "nowhere" in run["error"]


def test_a_connection_lost_while_a_turns_end_is_written_does_not_fail_its_work(client, project, monkeypatch):
    monkeypatch.setattr(run_manager, "END_PAUSES", (0.01,))
    runs, broke = client.app_ref.state.runs, []
    finish = runs._finish

    async def broken(run_id, outcome):
        if not broke:
            broke.append(run_id)
            async with sessionmaker()() as s:
                await (await s.connection()).invalidate()
                await s.execute(text("SELECT 1"))
        await finish(run_id, outcome)

    monkeypatch.setattr(runs, "_finish", broken)
    chat(client, manager_of(client, project["id"])["id"], "SAY done")
    wait_for(lambda: idle(client, project["id"]))
    (run,) = runs_of(client, project["id"])
    assert broke and (run["status"], run["result_text"]) == ("succeeded", "done")


@pytest.mark.skipif(not POSTGRES, reason="semantic search needs PostgreSQL with pgvector")
def test_a_hint_that_takes_too_long_costs_the_turn_only_the_hint(client, project, embedder, monkeypatch):  # noqa: F811
    """Production: the time limit cut the search off in the turn's own session, whose connection was gone then."""
    from plainboard.services.search import store

    asked = []

    async def slow(s, *args, **kwargs):
        asked.append(1)
        await s.execute(text("SELECT pg_sleep(20)"))

    monkeypatch.setattr(store, "nearest", slow)
    monkeypatch.setattr(run_manager, "HINT_SECONDS", 2.0)  # long enough to get to the search on a busy machine
    dev, task = order(client, project["id"])
    go(client, project["id"])
    ran_once(client, project["id"], dev, task)
    assert asked == [1]
