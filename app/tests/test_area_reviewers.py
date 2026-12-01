"""Area reviewers (#29): a risky branch waits for the review of its area's reviewer before it lands; others land as before."""

import json

import pytest
from conftest import agents_by_slug, idle, wait_for
from plainboard_protocol import JobState
from test_own_accounts import inbox
from test_flow import assignments, chat, delegate, finish_check, job_tick, land_tick, make_member, manager_of, runner, tool_results

from plainboard.services import reviews as review_service
from sqlalchemy import select

MIGRATION = "app/plainboard/migrations/versions/fork_0099_x.py"


@pytest.fixture(autouse=True)
def _fresh_locks(monkeypatch):
    """Each test has its own event loop: a branch's review lock (reviews.lock) from an earlier one is bound to that loop."""
    monkeypatch.setattr(review_service, "_locks", {})


def setup(client, pid: int, *, risky: list[str] | None = None, area: list[str] | None = None, github: bool = False) -> tuple[dict, dict]:
    """A repository checked by its command (``github``: by its pull request's checks), an author and a reviewer of the given area."""
    if github:
        assert client.patch(f"/api/projects/{pid}", json={"github_token": "ghp_secret"}).status_code == 200
    repo = {"url": "https://github.com/acme/api.git", "check_command": ""} if github else {"url": "https://gitlab.com/acme/api.git", "check_command": "./ci.sh"}
    assert client.post(f"/api/projects/{pid}/repositories", json=repo).status_code == 201
    client.post(f"/api/projects/{pid}/tasks", json={"title": "Login rework", "status": "todo"})
    dev, rev = make_member(client, pid, "Dev"), make_member(client, pid, "Rev")
    resp = client.patch(f"/api/agents/{rev['id']}", json={"reviews": area or [], "reviews_risky": risky if risky is not None else ["**/migrations/**"]})
    assert resp.status_code == 200, resp.text
    runner(client).branches["feat-a"] = "abc1234def"
    return dev, rev


def merge(branch: str = "feat-a") -> str:
    return "TOOL merge_when_green " + json.dumps({"repository": "api", "branch": branch})


def hand_over(client, pid: int, send, changed: list[str] | None) -> None:
    """``send`` starts the hand-over; ``changed``: what the diff job finds (None: no such job is expected)."""
    fake = runner(client)
    jobs = len(fake.job_specs)
    send()
    if changed is not None:
        wait_for(lambda: len(fake.job_specs) > jobs and client.app_ref.state.runs._job_waiters)
        (job,) = fake.job_specs[jobs:]
        assert job.command.startswith("cd api || exit 97") and review_service.CHANGED_MARK in job.command
        fake.jobs[job.id] = JobState(running=False, exit_code=0, log_path="/jobs/diff.log", tail="\n".join([*(review_service.CHANGED_LINE + f for f in changed), review_service.CHANGED_MARK]))
        job_tick(client)
    wait_for(lambda: idle(client, pid))
    assert len(fake.job_specs) == jobs + (changed is not None)


def flow_branch(client, pid: int) -> dict:
    (branch,) = [b for b in client.get(f"/api/projects/{pid}/flow").json()["branches"] if b["status"] != "merged"]
    return branch


def reviews_of(client, pid: int, rev: dict) -> list[dict]:
    return [a for a in assignments(client, pid) if a["agent_id"] == rev["id"] and a["title"].startswith("Review feat-a")]


def verdict(client, pid: int, rev: dict, **args) -> str:
    chat(client, rev["id"], "TOOL review_verdict " + json.dumps({"repository": "api", "branch": "feat-a", **args}))
    wait_for(lambda: idle(client, pid))
    return tool_results(client, rev["id"])[-1]


def test_globs_cover_folders_and_paths():
    match = lambda glob, path: bool(review_service.matches([glob], [path]))  # noqa: E731
    assert match("**/migrations/**", MIGRATION) and match("**/migrations/**", "migrations/x.sql")
    assert match("app/plainboard/auth/**", "app/plainboard/auth/login.py") and not match("app/plainboard/auth/**", "app/plainboard/authz.py")
    assert match("app/plainboard/auth", "app/plainboard/auth/x/y.py") and match("*.sql", "drop.sql") and not match("*.sql", "db/drop.sql")
    assert match("**/*.sql", "db/drop.sql") and match("app/*/x.py", "app/a/x.py") and not match("app/*/x.py", "app/a/b/x.py")


def test_paths_are_limited_per_glob_so_that_every_reviewer_keeps_its_evidence():
    import os
    import subprocess
    from types import SimpleNamespace

    script = review_service.diff_script("api", "feat-a", "abc1234def", "main", ["a/**", "z/**"])
    matched = "\n".join(script.splitlines()[-4:])  # what reads the matching paths out of $files, then the closing mark
    files = "\n".join([*(f"a/long/folder/name/{i}.py" for i in range(150)), "z/one.py"])
    output = subprocess.run(["sh", "-c", matched], env={**os.environ, "files": files}, capture_output=True, text=True, check=True).stdout
    out = review_service.read_changed(output)
    assert "z/one.py" in out and len([f for f in out if f.startswith("a/")]) == review_service.CHANGED_LIMIT
    # The runner hands back only the last 1000 characters of the output (runner jobs.TAIL_CHARS): each glob's first match is in them.
    tail = review_service.read_changed(output.strip()[-1000:])
    assert "z/one.py" in tail and "a/long/folder/name/0.py" in tail
    a, z = SimpleNamespace(reviews=[], reviews_risky=["a/**"]), SimpleNamespace(reviews=[], reviews_risky=["z/**"])
    assert [(agent, files) for agent, files, _ in review_service.chosen([a, z], out, False)][1] == (z, ["z/one.py"])


def test_paths_are_read_as_they_are_not_as_git_quotes_them(tmp_path):
    import os
    import subprocess

    # A git that, like the real one, C-quotes a name with a quote or a backslash in --name-only, unless -z.
    names = ['db/migrations/a"b.sql', "db/migrations/c\\d.sql", "readme.md"]
    fake = tmp_path / "bin" / "git"
    fake.parent.mkdir()
    fake.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  *merge-base*) echo base0 ;;\n'
        '  *" diff "*|diff*) [ -n "$FAIL" ] && exit 1\n'
        '    case "$*" in *-z*) printf \'%s\\0\' ' + " ".join(f"'{n}'" for n in names) + " ;;\n"
        "    *) printf '%s\\n' '\"db/migrations/a\\\"b.sql\"' '\"db/migrations/c\\\\d.sql\"' readme.md ;; esac ;;\n"
        "esac\n"
    )
    fake.chmod(0o755)
    (tmp_path / "api").mkdir()
    script = review_service.diff_script("api", "feat-a", "abc1234def", "main", ["db/migrations/**"])
    env = {**os.environ, "PATH": f"{fake.parent}:{os.environ['PATH']}"}
    run = lambda **extra: subprocess.run(["sh", "-c", script], cwd=tmp_path, env={**env, **extra}, capture_output=True, text=True)  # noqa: E731
    assert sorted(review_service.read_changed(run().stdout)) == names[:2]
    assert run(FAIL="1").returncode == 97  # the commits could not be read: not "no path matches"


def test_without_a_risky_path_or_reviewer_nothing_changes(client, project):
    pid = project["id"]
    dev, rev = setup(client, pid, area=["app/**"])
    fake = runner(client)
    # Its diff touches no risky path of the reviewer: it lands as any other branch.
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [])
    assert "is with PlainBoard now" in tool_results(client, dev["id"])[-1] and flow_branch(client, pid)["held"] is None
    land_tick(client)
    assert [t.members for t in fake.train_specs] == [["feat-a"]] and reviews_of(client, pid, rev) == []
    # No reviewer with risky paths and not delegated as risky: not even the diff is read.
    assert client.patch(f"/api/agents/{rev['id']}", json={"reviews_risky": []}).status_code == 200
    fake.branches["feat-b"] = "bcd2345ef0"
    hand_over(client, pid, lambda: chat(client, dev["id"], merge("feat-b")), None)


def test_a_risky_path_waits_for_the_reviewer_and_lands_when_approved(client, project):
    pid = project["id"]
    dev, rev = setup(client, pid)
    fake = runner(client)
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), ["app/x.py", MIGRATION])
    assert "it waits for the review of Rev before it lands" in tool_results(client, dev["id"])[-1]
    branch = flow_branch(client, pid)
    assert branch["held"] == "review" and branch["held_reason"] == "waits for review by Rev"
    (review,) = reviews_of(client, pid, rev)
    prompt = next(s.prompt for s in fake.specs if f"Assignment #{review['id']} " in s.prompt)
    assert "commit abc1234def" in prompt and "git diff origin/HEAD...abc1234def" in prompt and MIGRATION in prompt and "review_verdict" in prompt and "app/x.py" not in prompt
    land_tick(client)
    assert fake.train_specs == []  # held: no train
    # The author's hand-over again (e.g. a fix) changes nothing about the wait.
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), None)
    assert "does not wait for your review" in verdict(client, pid, dev, approve=True)  # nobody else gives its verdict
    assert "Approved" in verdict(client, pid, rev, approve=True)
    assert flow_branch(client, pid)["held"] is None
    land_tick(client)
    assert [t.members for t in fake.train_specs] == [["feat-a"]]
    finish_check(client, fake)
    assert len(fake.land_specs) == 1


def test_risky_by_flag_waits_for_the_reviewer_of_the_area_it_touches(client, project):
    pid = project["id"]
    dev, rev = setup(client, pid, risky=[], area=["app/plainboard/auth/**"])
    manager = manager_of(client, pid)
    hand_over(client, pid, lambda: chat(client, manager["id"], delegate("dev", "Auth fix", merge(), ticket_number=1, risky=True)), ["app/plainboard/auth/login.py"])
    assert "Risky: its branch waits" in tool_results(client, manager["id"])[-1]
    assert flow_branch(client, pid)["held"] == "review" and len(reviews_of(client, pid, rev)) == 1
    lines = client.get(f"/api/projects/{pid}/flow").json()
    assert lines["branches"][0]["held_reason"] == "waits for review by Rev"


def test_findings_go_to_the_author_as_one_repair_then_it_lands_without_a_second_round(client, project):
    pid = project["id"]
    dev, rev = setup(client, pid)
    fake = runner(client)
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION])
    assert "Without approval" in verdict(client, pid, rev, approve=False)
    # The repair's turn hands the branch over again (its instructions carry the findings): no second review, no diff job.
    jobs = len(fake.job_specs)
    fake.branches["feat-a"] = "fed9876cba"  # the repair's commit
    result = verdict(client, pid, rev, approve=False, findings="The downgrade drops the wrong column.\n" + merge())
    assert "went to Dev as one repair" in result and "lands after that without another review" in result
    wait_for(lambda: idle(client, pid))
    (repair,) = [a for a in assignments(client, pid) if a["agent_id"] == dev["id"] and a["title"] == "Repair feat-a after its review"]
    prompt = next(s.prompt for s in fake.specs if f"Assignment #{repair['id']} " in s.prompt)
    assert "From Rev:\nThe downgrade drops the wrong column." in prompt
    assert len(fake.job_specs) == jobs and len(reviews_of(client, pid, rev)) == 1
    land_tick(client)
    assert [t.members for t in fake.train_specs] == [["feat-a"]]
    finish_check(client, fake)
    assert len(fake.land_specs) == 1


def test_after_findings_the_reviewed_commit_does_not_land_until_a_repair_is_handed_over(client, project):
    pid = project["id"]
    dev, rev = setup(client, pid)
    fake = runner(client)
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION])
    # The repair's turn ends without a new commit handed over: the reviewed commit must not land.
    assert "went to Dev as one repair" in verdict(client, pid, rev, approve=False, findings="The downgrade drops the wrong column.")
    land_tick(client)
    land_tick(client)
    assert fake.train_specs == [] and flow_branch(client, pid)["held"] == "review"
    assert flow_branch(client, pid)["held_reason"] == "waits for the repair by Dev"
    assert len([t for t in inbox(client, pid) if "its repair ended without a repaired commit" in t]) == 1
    # The same commit handed over again does not end the wait either.
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), None)
    assert "this is the commit its review had findings on" in tool_results(client, dev["id"])[-1]
    land_tick(client)
    assert fake.train_specs == []
    # The repaired commit: it lands after its checks, without a second review.
    fake.branches["feat-a"] = "fed9876cba"
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), None)
    assert flow_branch(client, pid)["held"] is None and len(reviews_of(client, pid, rev)) == 1
    land_tick(client)
    assert [t.members for t in fake.train_specs] == [["feat-a"]]
    finish_check(client, fake)
    assert len(fake.land_specs) == 1


def test_a_reviewer_who_asks_for_it_reviews_the_repair_once_more(client, project):
    pid = project["id"]
    dev, rev = setup(client, pid)
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION])
    verdict(client, pid, rev, approve=False, findings="Missing index.", review_again=True)
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), None)  # the commit with the findings: no second round yet
    assert "this is the commit its review had findings on" in tool_results(client, dev["id"])[-1]
    assert len(reviews_of(client, pid, rev)) == 1 and flow_branch(client, pid)["held"] == "review"
    runner(client).branches["feat-a"] = "fed9876cba"  # the repair's commit
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [])  # the repair touches no risky path: the same reviewer
    assert len(reviews_of(client, pid, rev)) == 2 and flow_branch(client, pid)["held"] == "review"
    assert "Approved" in verdict(client, pid, rev, approve=True)


def test_a_repair_reviewed_again_is_also_reviewed_by_whom_its_paths_call_for(client, project):
    pid = project["id"]
    dev, rev = setup(client, pid)
    sec = make_member(client, pid, "Sec")
    assert client.patch(f"/api/agents/{sec['id']}", json={"reviews_risky": ["app/plainboard/auth/**"]}).status_code == 200
    fake = runner(client)
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION])  # only Rev's area
    verdict(client, pid, rev, approve=False, findings="Missing index.", review_again=True)
    fake.branches["feat-a"] = "fed9876cba"  # the repair also touches Sec's area
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION, "app/plainboard/auth/login.py"])
    assert len(reviews_of(client, pid, rev)) == 2 and [a for a in assignments(client, pid) if a["agent_id"] == sec["id"]]
    assert flow_branch(client, pid)["held_reason"] == "waits for review by Rev, Sec"
    assert "It still waits for Sec" in verdict(client, pid, rev, approve=True)
    land_tick(client)
    assert fake.train_specs == []
    assert "Approved" in verdict(client, pid, sec, approve=True)
    land_tick(client)
    assert [t.members for t in fake.train_specs] == [["feat-a"]]


def test_the_author_is_never_its_own_reviewer(client, project):
    pid = project["id"]
    dev, rev = setup(client, pid)
    assert client.patch(f"/api/agents/{dev['id']}", json={"reviews_risky": ["**/migrations/**"]}).status_code == 200
    assert client.patch(f"/api/agents/{rev['id']}", json={"reviews_risky": []}).status_code == 200
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), None)  # the only reviewer is its author: no wait
    assert flow_branch(client, pid)["held"] is None
    land_tick(client)
    assert [t.members for t in runner(client).train_specs] == [["feat-a"]]
    assert agents_by_slug(client, pid)["dev"]["reviews_risky"] == ["**/migrations/**"]


def test_the_owner_lets_it_land_anyway_and_the_open_review_ends(client, project):
    pid = project["id"]
    dev, rev = setup(client, pid)
    fake = runner(client)
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION])
    branch = flow_branch(client, pid)
    assert client.post(f"/api/landings/{branch['id']}/land-anyway").status_code == 204
    assert client.post(f"/api/landings/{branch['id']}/land-anyway").status_code == 409
    assert flow_branch(client, pid)["held"] is None
    land_tick(client)
    assert [t.members for t in fake.train_specs] == [["feat-a"]]
    assert "let it land without it" in verdict(client, pid, rev, approve=True)


def test_on_land_first_a_risky_branch_never_lands_while_its_paths_are_read(client, project):
    pid = project["id"]
    dev, rev = setup(client, pid)
    (repo,) = client.get(f"/api/projects/{pid}/repositories").json()
    assert client.patch(f"/api/repositories/{repo['id']}", json={"land_first": True}).status_code == 200
    fake = runner(client)

    def send() -> None:
        chat(client, dev["id"], merge())
        wait_for(lambda: fake.job_specs and client.app_ref.state.runs._job_waiters)
        land_tick(client)  # the watcher looks while the hand-over reads the diff
        assert fake.train_specs == []

    hand_over(client, pid, send, [MIGRATION])
    land_tick(client)
    assert fake.train_specs == [] and flow_branch(client, pid)["held"] == "review"
    assert "Approved" in verdict(client, pid, rev, approve=True)
    land_tick(client)
    assert [t.members for t in fake.train_specs] == [["feat-a"]]


def test_findings_are_on_the_commit_the_round_reviewed_not_one_handed_over_meanwhile(client, project):
    pid = project["id"]
    dev, rev = setup(client, pid)
    fake = runner(client)
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION])  # abc1234def is reviewed
    fake.branches["feat-a"] = "bbb2222bbb"
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION])  # handed over while the review waits
    assert "went to Dev as one repair" in verdict(client, pid, rev, approve=False, findings="The downgrade drops the wrong column.")
    fake.branches["feat-a"] = "abc1234def"
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), None)  # the reviewed commit again: no repair
    assert flow_branch(client, pid)["held"] == "review"
    land_tick(client)
    assert fake.train_specs == []


def test_a_review_whose_assignment_was_never_made_reaches_the_manager(client, project):
    from datetime import timedelta

    from plainboard.db import sessionmaker
    from plainboard.models import Landing, utcnow

    pid = project["id"]
    dev, rev = setup(client, pid)
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION])

    async def restarted_before_the_assignment(held_at) -> None:  # the state a restart between the hold and the delegation leaves
        async with sessionmaker()() as s:
            landing = await s.scalar(select(Landing).where(Landing.branch == "feat-a"))
            landing.review = {**landing.review, "reviewers": [{k: v for k, v in r.items() if k != "assignment"} for r in landing.review["reviewers"]]}
            landing.held_at = held_at
            await s.commit()

    client.portal.call(restarted_before_the_assignment, utcnow())
    land_tick(client)
    assert not [t for t in inbox(client, pid) if "never made" in t]  # it may still be on its way
    client.portal.call(restarted_before_the_assignment, utcnow() - timedelta(hours=1))
    land_tick(client)
    land_tick(client)
    assert len([t for t in inbox(client, pid) if "Rev (its assignment was never made)" in t]) == 1


def test_verdicts_that_come_in_together_both_count(client, project):
    import asyncio

    from plainboard.db import sessionmaker
    from plainboard.models import Agent, Landing, Project, Repository
    from plainboard.orchestration import reviews as review_flow

    pid = project["id"]
    dev, rev = setup(client, pid)
    other = make_member(client, pid, "Rev2")
    assert client.patch(f"/api/agents/{other['id']}", json={"reviews_risky": ["**/migrations/**"]}).status_code == 200
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION])
    assert len(reviews_of(client, pid, rev)) == 1 and len(reviews_of(client, pid, other)) == 1

    async def together() -> list[str]:  # each reviewer's tool call in its own session, both read before either writes
        async with sessionmaker()() as a, sessionmaker()() as b:
            calls = []
            for s, agent_id in ((a, rev["id"]), (b, other["id"])):
                landing = await s.scalar(select(Landing).where(Landing.branch == "feat-a"))
                repo = await s.get(Repository, landing.repository_id)
                calls.append(review_flow.verdict(s, client.app_ref.state.runs, await s.get(Project, pid), repo, landing, await s.get(Agent, agent_id), True, "", False))
            return await asyncio.gather(*calls)

    results = client.portal.call(together)
    assert any("Approved" in r for r in results) and flow_branch(client, pid)["held"] is None


def test_a_diff_that_cannot_be_read_waits_for_each_reviewer_it_could_need(client, project):
    pid = project["id"]
    dev, rev = setup(client, pid)
    fake = runner(client)
    jobs = len(fake.job_specs)
    chat(client, dev["id"], merge())
    wait_for(lambda: len(fake.job_specs) > jobs and client.app_ref.state.runs._job_waiters)
    (job,) = fake.job_specs[jobs:]
    fake.jobs[job.id] = JobState(running=False, exit_code=97, log_path="/jobs/diff.log", tail="fatal: bad object")
    job_tick(client)
    wait_for(lambda: idle(client, pid))
    assert "it waits for the review of Rev before it lands" in tool_results(client, dev["id"])[-1]
    assert flow_branch(client, pid)["held"] == "review"
    (review,) = reviews_of(client, pid, rev)
    prompt = next(s.prompt for s in fake.specs if f"Assignment #{review['id']} " in s.prompt)
    assert "could not read which paths it changes" in prompt
    land_tick(client)
    assert fake.train_specs == []


def test_approval_of_a_commit_is_not_approval_of_one_handed_over_meanwhile(client, project):
    pid = project["id"]
    dev, rev = setup(client, pid)
    fake = runner(client)
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION])  # abc1234def is reviewed
    fake.branches["feat-a"] = "bbb2222bbb"
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION])  # handed over while the review waits
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), None)  # the same commit again: its paths are read once
    assert "waits for a review of that one" in verdict(client, pid, rev, approve=True)
    assert flow_branch(client, pid)["held"] == "review" and len(reviews_of(client, pid, rev)) == 2
    first, second = reviews_of(client, pid, rev)
    assert "git diff origin/HEAD...bbb2222bbb" in next(s.prompt for s in fake.specs if f"Assignment #{second['id']} " in s.prompt)
    land_tick(client)
    assert fake.train_specs == []
    # The assignment that reviewed abc1234def gives no verdict on bbb2222bbb, though it is the same reviewer's.
    assert "reviewed an earlier commit" in given(client, pid, rev, first["id"])
    assert flow_branch(client, pid)["held"] == "review"
    assert "Approved" in verdict(client, pid, rev, approve=True)  # the commit handed over is the one reviewed now
    land_tick(client)
    assert [t.members for t in fake.train_specs] == [["feat-a"]] and fake.train_specs[0].reviewed == {"feat-a": "bbb2222bbb"}


def given(client, pid: int, reviewer: dict, assignment_id: int) -> str:
    """An approval of the reviewer's, from one of its assignments (as review_verdict passes it)."""
    from plainboard.db import sessionmaker
    from plainboard.models import Agent, Landing, Project, Repository
    from plainboard.orchestration import reviews as review_flow

    async def run() -> str:
        async with sessionmaker()() as s:
            landing = await s.scalar(select(Landing).where(Landing.branch == "feat-a"))
            args = (await s.get(Project, pid), await s.get(Repository, landing.repository_id), landing, await s.get(Agent, reviewer["id"]))
            return await review_flow.verdict(s, client.app_ref.state.runs, *args, True, "", False, assignment_id)

    return client.portal.call(run)


def test_an_approval_never_releases_a_commit_handed_over_while_it_is_given(client, project):
    pid = project["id"]
    dev, rev = setup(client, pid)
    fake = runner(client)
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION])  # abc1234def is reviewed
    fake.branches["feat-a"] = "bbb2222bbb"
    jobs = len(fake.job_specs)
    chat(client, dev["id"], merge())  # handed over while the review waits: it reads its paths, then takes the branch
    wait_for(lambda: len(fake.job_specs) > jobs and client.app_ref.state.runs._job_waiters)
    chat(client, rev["id"], "TOOL review_verdict " + json.dumps({"repository": "api", "branch": "feat-a", "approve": True}))
    wait_for(lambda: any("Approved" in t for t in tool_results(client, rev["id"])))  # abc1234def, the head it read
    (job,) = fake.job_specs[jobs:]
    fake.jobs[job.id] = JobState(running=False, exit_code=0, log_path="/jobs/diff.log", tail="\n".join([review_service.CHANGED_LINE + MIGRATION, review_service.CHANGED_MARK]))
    job_tick(client)
    wait_for(lambda: idle(client, pid))
    assert "it waits for the review of Rev before it lands" in tool_results(client, dev["id"])[-1]
    assert flow_branch(client, pid)["held"] == "review" and len(reviews_of(client, pid, rev)) == 2
    land_tick(client)
    assert fake.train_specs == []  # bbb2222bbb is not what Rev approved
    assert "Approved" in verdict(client, pid, rev, approve=True)
    land_tick(client)
    assert [t.members for t in fake.train_specs] == [["feat-a"]] and fake.train_specs[0].reviewed == {"feat-a": "bbb2222bbb"}


def test_a_commit_handed_over_during_a_round_is_also_reviewed_by_whom_its_paths_call_for(client, project):
    pid = project["id"]
    dev, rev = setup(client, pid)
    sec = make_member(client, pid, "Sec")
    assert client.patch(f"/api/agents/{sec['id']}", json={"reviews_risky": ["app/plainboard/auth/**"]}).status_code == 200
    fake = runner(client)
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION])  # only Rev's area
    assert reviews_of(client, pid, rev) and not [a for a in assignments(client, pid) if a["agent_id"] == sec["id"]]
    fake.branches["feat-a"] = "bbb2222bbb"
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION, "app/plainboard/auth/login.py"])  # now Sec's too
    assert "waits for a review of that one" in verdict(client, pid, rev, approve=True)
    assert flow_branch(client, pid)["held_reason"] == "waits for review by Rev, Sec"
    assert "It still waits for Sec" in verdict(client, pid, rev, approve=True)
    land_tick(client)
    assert fake.train_specs == []
    assert "Approved" in verdict(client, pid, sec, approve=True)
    land_tick(client)
    assert [t.members for t in fake.train_specs] == [["feat-a"]]


def test_a_branch_lands_only_with_the_commit_its_review_approved(client, project):
    pid = project["id"]
    dev, rev = setup(client, pid)
    fake = runner(client)
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION])
    assert "Approved" in verdict(client, pid, rev, approve=True)  # abc1234def
    fake.branches["feat-a"] = "bbb2222bbb"  # pushed after it, not handed over
    land_tick(client)
    wait_for(lambda: idle(client, pid))
    assert fake.train_specs[-1].reviewed == {"feat-a": "abc1234def"} and not fake.train_results[-1].merged
    # Its reviewers review the commit it has now (its paths are not read here: as when its diff cannot be read).
    assert flow_branch(client, pid)["held"] == "review" and len(reviews_of(client, pid, rev)) == 2
    prompt = next(s.prompt for s in fake.specs if f"Assignment #{reviews_of(client, pid, rev)[-1]['id']} " in s.prompt)
    assert "git diff origin/HEAD...bbb2222bbb" in prompt
    assert "Approved" in verdict(client, pid, rev, approve=True)
    land_tick(client)
    assert fake.train_specs[-1].reviewed == {"feat-a": "bbb2222bbb"} and list(fake.train_results[-1].merged) == ["feat-a"]


def test_a_commit_pushed_after_a_hand_over_that_needed_no_review_waits_for_a_hand_over_that_reads_it(client, project):
    pid = project["id"]
    dev, rev = setup(client, pid)
    fake = runner(client)
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), ["app/x.py"])  # abc1234def: no risky path
    fake.branches["feat-a"] = "bbb2222bbb"  # pushed after it, not handed over: it may touch one
    land_tick(client)
    wait_for(lambda: idle(client, pid))
    assert fake.train_specs[-1].reviewed == {"feat-a": "abc1234def"} and not fake.train_results[-1].merged
    assert flow_branch(client, pid)["held"] == "message" and reviews_of(client, pid, rev) == []
    assert any("bbb2222bbb was pushed to your branch feat-a after you handed it over" in s.prompt for s in fake.specs)  # its author was woken
    land_tick(client)
    assert len(fake.train_specs) == 1  # held: no train
    # Handed over again, its paths are read: a risky one waits for the reviewer.
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION])
    assert flow_branch(client, pid)["held"] == "review" and len(reviews_of(client, pid, rev)) == 1
    assert "Approved" in verdict(client, pid, rev, approve=True)
    land_tick(client)
    assert fake.train_specs[-1].reviewed == {"feat-a": "bbb2222bbb"} and list(fake.train_results[-1].merged) == ["feat-a"]


def test_without_area_reviewers_a_branch_lands_with_what_is_pushed(client, project):
    pid = project["id"]
    dev, rev = setup(client, pid, risky=[])
    fake = runner(client)
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), None)
    fake.branches["feat-a"] = "bbb2222bbb"
    land_tick(client)
    assert fake.train_specs[-1].reviewed == {} and list(fake.train_results[-1].merged) == ["feat-a"]


def test_a_repair_after_a_failed_check_has_its_paths_read(client, project):
    pid = project["id"]
    dev, rev = setup(client, pid)
    fake = runner(client)
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), ["app/x.py"])
    land_tick(client)
    finish_check(client, fake, every=True)
    assert flow_branch(client, pid)["status"] == "repairing"
    fake.branches["feat-a"] = "bbb2222bbb"
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION])
    assert flow_branch(client, pid)["held"] == "review" and len(reviews_of(client, pid, rev)) == 1


@pytest.mark.parametrize("land_first", [False, True])
def test_a_runner_that_ignores_the_approved_commit_lands_nothing_of_its_train(client, project, land_first):
    pid = project["id"]
    dev, rev = setup(client, pid)
    (repo,) = client.get(f"/api/projects/{pid}/repositories").json()
    assert client.patch(f"/api/repositories/{repo['id']}", json={"land_first": land_first}).status_code == 200
    fake = runner(client)
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION])
    assert "Approved" in verdict(client, pid, rev, approve=True)  # abc1234def
    fake.branches["feat-a"] = "bbb2222bbb"  # pushed after it, not handed over
    fake.ignores_reviewed = True  # an older runner merges it anyway
    land_tick(client)
    wait_for(lambda: idle(client, pid))
    assert list(fake.train_results[-1].merged) == ["feat-a"]  # what the runner says
    assert fake.check_specs == [] and fake.land_specs == [] and client.get(f"/api/projects/{pid}/flow").json()["trains"] == []
    assert flow_branch(client, pid)["held"] == "review" and len(reviews_of(client, pid, rev)) == 2
    assert "Approved" in verdict(client, pid, rev, approve=True)  # bbb2222bbb
    land_tick(client)
    assert fake.train_specs[-1].reviewed == {"feat-a": "bbb2222bbb"} and (fake.land_specs if land_first else fake.check_specs)


def test_a_pull_request_of_a_runner_that_ignores_the_approved_commit_is_closed(client, project):
    pid = project["id"]
    dev, rev = setup(client, pid, github=True)
    fake = runner(client)
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION])
    assert "Approved" in verdict(client, pid, rev, approve=True)
    fake.branches["feat-a"] = "bbb2222bbb"
    fake.ignores_reviewed = True
    land_tick(client)
    wait_for(lambda: idle(client, pid))
    assert fake.train_results[-1].number in fake.closed and client.get(f"/api/projects/{pid}/flow").json()["trains"] == []
    assert flow_branch(client, pid)["held"] == "review"


def test_another_commit_handed_over_after_the_approval_is_reviewed_too(client, project):
    pid = project["id"]
    dev, rev = setup(client, pid)
    fake = runner(client)
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION])
    assert "Approved" in verdict(client, pid, rev, approve=True)
    fake.branches["feat-a"] = "bbb2222bbb"
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION])
    assert "it waits for the review of Rev before it lands" in tool_results(client, dev["id"])[-1] and len(reviews_of(client, pid, rev)) == 2
    land_tick(client)
    assert fake.train_specs == []


def test_the_last_verdict_and_what_it_decides_are_written_together(client, project, monkeypatch):
    from plainboard.orchestration import reviews as review_flow

    pid = project["id"]
    dev, rev = setup(client, pid)
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION])
    real = review_flow.flow_log.record

    async def stops(s, project_id, kind, **data):  # a stop right after the verdict is written
        if kind == "landing.review_verdict":
            raise RuntimeError("stopped")
        return await real(s, project_id, kind, **data)

    monkeypatch.setattr(review_flow.flow_log, "record", stops)
    verdict(client, pid, rev, approve=True)
    monkeypatch.setattr(review_flow.flow_log, "record", real)
    assert flow_branch(client, pid)["held"] is None  # approved, not a round with every verdict in that still waits


def test_a_verdict_given_while_the_watcher_looks_at_the_review_stays(client, project):
    import asyncio

    from plainboard.db import sessionmaker
    from plainboard.models import Agent, Assignment, AssignmentStatus, Landing, Project, Repository
    from plainboard.orchestration import reviews as review_flow

    pid = project["id"]
    dev, rev = setup(client, pid)
    other = make_member(client, pid, "Rev2")
    assert client.patch(f"/api/agents/{other['id']}", json={"reviews_risky": ["**/migrations/**"]}).status_code == 200
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), [MIGRATION])
    runs, (gone,) = client.app_ref.state.runs, reviews_of(client, pid, other)

    async def run() -> None:
        async with sessionmaker()() as s, sessionmaker()() as other_s:
            (await s.get(Assignment, gone["id"])).status = AssignmentStatus.DONE  # Rev2's review ended without a verdict
            await s.commit()
            landing = await other_s.scalar(select(Landing).where(Landing.branch == "feat-a"))
            args = (other_s, runs, await other_s.get(Project, pid), await other_s.get(Repository, landing.repository_id), landing, await other_s.get(Agent, rev["id"]), True, "", False)
            real, calls, given = s.scalars, [], []

            async def scalars(statement, *a, **k):  # Rev's verdict comes in while the watcher reads the assignments
                calls.append(statement)
                if len(calls) == 2:
                    given.append(asyncio.create_task(review_flow.verdict(*args)))
                    await asyncio.wait(given, timeout=0.5)
                return await real(statement, *a, **k)

            s.scalars = scalars
            await review_flow.missed(s, runs)
            await given[0]
        async with sessionmaker()() as s:
            review = (await s.scalar(select(Landing).where(Landing.branch == "feat-a"))).review
            assert review["told"] and [r["verdict"] for r in review["reviewers"] if r["id"] == rev["id"]] == ["approved"]

    client.portal.call(run)
