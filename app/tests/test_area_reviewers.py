"""Area reviewers (#29): a risky branch waits for the review of its area's reviewer before it lands; others land as before."""

import json

from conftest import agents_by_slug, idle, wait_for
from plainboard_protocol import JobState
from test_own_accounts import inbox
from test_flow import assignments, chat, delegate, finish_check, job_tick, land_tick, make_member, manager_of, runner, tool_results

from plainboard.services import reviews as review_service

MIGRATION = "app/plainboard/migrations/versions/fork_0099_x.py"


def setup(client, pid: int, *, risky: list[str] | None = None, area: list[str] | None = None) -> tuple[dict, dict]:
    """A repository checked by its command, an author and a reviewer of the given area."""
    assert client.post(f"/api/projects/{pid}/repositories", json={"url": "https://gitlab.com/acme/api.git", "check_command": "./ci.sh"}).status_code == 201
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
        fake.jobs[job.id] = JobState(running=False, exit_code=0, log_path="/jobs/diff.log", tail="\n".join([review_service.CHANGED_MARK, *changed]))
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
    assert "git diff origin/HEAD...origin/feat-a" in prompt and MIGRATION in prompt and "review_verdict" in prompt and "app/x.py" not in prompt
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
    hand_over(client, pid, lambda: chat(client, dev["id"], merge()), None)  # the repair: no diff job, the same reviewer
    assert len(reviews_of(client, pid, rev)) == 2 and flow_branch(client, pid)["held"] == "review"
    assert "Approved" in verdict(client, pid, rev, approve=True)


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
