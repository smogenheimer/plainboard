"""Required approvers (#28): a train that passed its checks waits for approving reviews on GitHub before it lands."""

import pytest
from conftest import idle, wait_for
from plainboard_protocol import PullRequestCheck, PullRequestComment, PullRequestReview
from test_flow import assignments, finish_check, land_tick, last_update, pid_of, team_with_branches
from test_review_gate import review_of, tie_to_ticket

GITHUB = "https://github.com/acme/api.git"


@pytest.fixture(autouse=True)
def read_every_tick(monkeypatch):
    from plainboard.orchestration import landing

    monkeypatch.setattr(landing, "APPROVAL_POLL_SECONDS", 0)


def repo_of(client, pid: int) -> dict:
    (repo,) = client.get(f"/api/projects/{pid}/repositories").json()
    return repo


def require(client, pid: int, logins: list[str], **extra):
    return client.patch(f"/api/repositories/{repo_of(client, pid)['id']}", json={"required_approvers": logins, **extra})


def with_token(client, pid: int) -> None:
    assert client.patch(f"/api/projects/{pid}", json={"github_token": "ghp_secret"}).status_code == 200


def review(fake, number: int, login: str, state: str, commit: str | None = None, body: str = "") -> None:
    key = ("acme/api", number)
    pull = fake.pulls[key]
    fake.pulls[key] = pull.model_copy(update={"reviews": [*pull.reviews, PullRequestReview(login=login, state=state, commit=commit or pull.head_sha, body=body)]})


def checks_pass(fake, number: int) -> None:
    key = ("acme/api", number)
    fake.pulls[key] = fake.pulls[key].model_copy(update={"checks": [PullRequestCheck(name="ci / test", state="pass")]})


def train_of(client, pid: int) -> dict:
    (train,) = client.get(f"/api/projects/{pid}/flow").json()["trains"]
    return train


def test_the_setting_needs_github_a_token_and_no_land_first(client, project):
    pid = project["id"]
    assert client.post(f"/api/projects/{pid}/repositories", json={"url": "https://gitlab.com/acme/lib.git", "check_command": "./ci.sh"}).status_code == 201
    resp = require(client, pid, ["octocat"])
    assert resp.status_code == 400 and "GitHub" in resp.json()["detail"]
    client.delete(f"/api/repositories/{repo_of(client, pid)['id']}")

    assert client.post(f"/api/projects/{pid}/repositories", json={"url": GITHUB}).status_code == 201
    resp = require(client, pid, ["octocat"])
    assert resp.status_code == 400 and "GitHub token" in resp.json()["detail"]
    with_token(client, pid)
    assert require(client, pid, ["octocat"], land_first=True).status_code == 400
    assert require(client, pid, ["bad login!"]).status_code == 400
    resp = require(client, pid, ["@octocat", "coderabbitai[bot]", "Octocat"])
    assert resp.status_code == 200 and resp.json()["required_approvers"] == ["octocat", "coderabbitai[bot]"]
    assert repo_of(client, pid)["required_approvers"] == ["octocat", "coderabbitai[bot]"]
    resp = client.patch(f"/api/repositories/{repo_of(client, pid)['id']}", json={"land_first": True})
    assert resp.status_code == 400 and repo_of(client, pid)["land_first"] is False  # refused, nothing kept
    assert require(client, pid, []).status_code == 200 and repo_of(client, pid)["required_approvers"] == []


def test_a_checked_train_waits_for_approval_on_its_head_commit_then_lands(client, project):
    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a"], url=GITHUB)
    with_token(client, pid)
    assert require(client, pid, ["octocat"]).status_code == 200
    land_tick(client)
    (spec,) = fake.train_specs
    assert spec.github == "acme/api"  # checked by its command, but with a pull request for the reviewer
    number = fake.train_results[-1].number
    finish_check(client, fake)
    assert fake.land_specs == []  # passed, waits
    train = train_of(client, pid)
    assert train["approval_waits"] == ["octocat"] and train["url"].endswith(f"/pull/{number}")

    review(fake, number, "octocat", "APPROVED", commit="an-older-commit")  # a stale approval counts for nothing
    land_tick(client)
    assert fake.land_specs == [] and train_of(client, pid)["approval_waits"] == ["octocat"]
    assert len(fake.check_specs) == 1 and not assignments(client, pid)  # no new check run, nobody busy

    review(fake, number, "octocat", "APPROVED")
    land_tick(client)
    wait_for(lambda: idle(client, pid_of(client)))
    (landed,) = fake.land_specs
    assert landed.head_sha == fake.train_results[-1].head_sha and "Landed on main in api" in last_update(fake)
    assert number not in fake.closed


def test_approvals_of_a_commit_pushed_to_the_pull_request_later_do_not_land_the_checked_one(client, project):
    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a"], url=GITHUB)
    with_token(client, pid)
    assert require(client, pid, ["octocat"]).status_code == 200
    land_tick(client)
    number = fake.train_results[-1].number
    finish_check(client, fake)
    key = ("acme/api", number)
    fake.pulls[key] = fake.pulls[key].model_copy(update={"head_sha": "pushed-later"})  # GitHub's "Update branch", say
    review(fake, number, "octocat", "APPROVED")  # of the commit pushed later
    land_tick(client)
    assert fake.land_specs == [] and number in fake.closed
    land_tick(client)
    assert len(fake.train_specs) == 2 and fake.train_specs[-1].members == ["feat-a"]  # assembled and checked again


def test_a_github_checked_train_whose_pull_request_head_moved_is_assembled_again(client, project):
    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a"], url=GITHUB, check_command="")
    with_token(client, pid)
    land_tick(client)
    number = fake.train_results[-1].number
    key = ("acme/api", number)
    fake.pulls[key] = fake.pulls[key].model_copy(update={"head_sha": "pushed-later"})  # GitHub's "Update branch", say
    checks_pass(fake, number)  # the checks of the commit pushed later
    land_tick(client)
    assert not fake.merged and number in fake.closed
    land_tick(client)
    assert len(fake.train_specs) == 2 and fake.train_specs[-1].members == ["feat-a"]  # assembled and checked again
    # The same head as assembled: merged, only at that commit.
    number = fake.train_results[-1].number
    checks_pass(fake, number)
    land_tick(client)
    ((_, merged_number, options),) = fake.merged
    assert merged_number == number and options["head_sha"] == fake.train_results[-1].head_sha


def test_without_approvers_nothing_changes(client, project):
    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a"], url=GITHUB)
    with_token(client, pid)
    land_tick(client)
    assert fake.train_specs[-1].github is None
    finish_check(client, fake)
    assert len(fake.land_specs) == 1 and not any(reviews for _, reviews in fake.pull_reads)


def test_changes_requested_gather_all_comments_into_one_repair(client, project):
    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a", "feat-b"], url=GITHUB, check_command="")
    with_token(client, pid)
    assert require(client, pid, ["coderabbitai[bot]", "octocat"]).status_code == 200
    land_tick(client)
    number = fake.train_results[-1].number
    checks_pass(fake, number)
    land_tick(client)
    assert not fake.merged and train_of(client, pid)["approval_waits"] == ["coderabbitai[bot]", "octocat"]

    head = fake.pulls[("acme/api", number)].head_sha
    review(fake, number, "coderabbitai", "COMMENTED", body="Two actionable comments")
    land_tick(client)  # octocat has not reviewed yet: a comment alone does not end the wait
    assert not fake.merged and number not in fake.closed
    review(fake, number, "octocat", "CHANGES_REQUESTED", body="Please add a test")
    fake.pull_comments[number] = [
        PullRequestComment(login="coderabbitai[bot]", path="app/menu.py", line=12, commit=head, body="Handle the empty list"),
        PullRequestComment(login="coderabbitai[bot]", path="app/old.py", line=3, commit="older", body="Outdated remark"),
        PullRequestComment(login="someone", path="app/menu.py", line=1, commit=head, body="Not a required reviewer"),
    ]
    land_tick(client)
    wait_for(lambda: idle(client, pid) and any("pass together" in a["title"] for a in assignments(client, pid)))
    repairs = [a for a in assignments(client, pid) if "pass together" in a["title"]]
    assert len(repairs) == 1 and not fake.merged and fake.closed == [number]
    text = repairs[0]["instructions"]
    assert "Please add a test" in text and "Two actionable comments" in text and "app/menu.py:12: Handle the empty list" in text
    assert "Outdated remark" not in text and "Not a required reviewer" not in text


def test_the_user_can_let_it_land_without_the_approval(client, project):
    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a"], url=GITHUB, check_command="")
    with_token(client, pid)
    assert require(client, pid, ["octocat"]).status_code == 200
    land_tick(client)
    number = fake.train_results[-1].number
    assert client.post(f"/api/trains/{train_of(client, pid)['id']}/land-anyway").status_code == 409  # still checking: nothing to skip
    checks_pass(fake, number)
    land_tick(client)
    train = train_of(client, pid)
    assert train["approval_waits"] == ["octocat"] and not fake.merged
    assert client.post(f"/api/trains/{train['id']}/land-anyway").status_code == 204
    land_tick(client)
    wait_for(lambda: idle(client, pid_of(client)))
    ((_, merged, _),) = fake.merged
    assert merged == number


def test_with_the_review_gate_the_approvers_come_first_then_the_user(client, project):
    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a"], url=GITHUB)
    with_token(client, pid)
    assert require(client, pid, ["octocat"], review_gate=True).status_code == 200
    task = tie_to_ticket(client, pid)
    land_tick(client)
    number = fake.train_results[-1].number
    finish_check(client, fake)
    assert not [d for d in client.get(f"/api/tasks/{task['id']}").json()["decisions"] if d["kind"] == "review"]  # not asked before the approval
    review(fake, number, "octocat", "APPROVED")
    land_tick(client)
    asked = review_of(client, task["id"])
    assert asked["status"] == "open" and fake.land_specs == [] and train_of(client, pid)["approval_waits"] == []
    assert client.post(f"/api/decisions/{asked['id']}/answer", json={"option_index": 0}).status_code == 200
    land_tick(client)
    wait_for(lambda: idle(client, pid_of(client)))
    assert len(fake.land_specs) == 1


def test_a_ticket_whose_branch_a_repair_branch_carries_shows_that_trains_approval_wait(client, project):
    from plainboard.models import Landing, LandingStatus, Train
    from test_mcp_server import db

    pid = project["id"]
    assert client.post(f"/api/projects/{pid}/repositories", json={"url": GITHUB}).status_code == 201
    repo_id = repo_of(client, pid)["id"]
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Carried"}).json()

    async def carry(s):
        train = Train(project_id=pid, repository_id=repo_id, mode="github", approval_waits=["octocat"])
        s.add(train)
        await s.flush()
        carrier = Landing(project_id=pid, repository_id=repo_id, branch="repair", status=LandingStatus.TRAIN, train_id=train.id)
        s.add(carrier)
        await s.flush()
        s.add(Landing(project_id=pid, repository_id=repo_id, branch="ticket", task_id=task["id"], status=LandingStatus.CLOSED, carried_by=carrier.id))
        await s.commit()

    db(carry)
    (row,) = [t for t in client.get(f"/api/projects/{pid}/tasks").json() if t["id"] == task["id"]]
    assert row["landing"] == "approval"


def test_a_train_whose_push_finds_the_base_moved_closes_its_pull_request_before_it_is_assembled_again(client, project):
    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a"], url=GITHUB)
    with_token(client, pid)
    assert require(client, pid, ["octocat"]).status_code == 200
    land_tick(client)
    number = fake.train_results[-1].number
    finish_check(client, fake)
    review(fake, number, "octocat", "APPROVED")
    fake.land_error = "! [rejected] main -> main (fetch first)"
    land_tick(client)
    assert number in fake.closed  # its approvals do not stay actionable for a train that is no more
    fake.land_error = ""
    land_tick(client)
    assert len(fake.train_specs) == 2 and fake.train_specs[-1].members == ["feat-a"]


def test_a_train_whose_push_is_refused_closes_its_pull_request(client, project):
    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a"], url=GITHUB)
    with_token(client, pid)
    assert require(client, pid, ["octocat"]).status_code == 200
    land_tick(client)
    number = fake.train_results[-1].number
    finish_check(client, fake)
    review(fake, number, "octocat", "APPROVED")
    fake.land_error = "protected branch hook declined"
    land_tick(client)
    assert number in fake.closed  # the train is over: its pull request does not stay open on GitHub


def test_a_command_checked_train_gets_a_draft_pull_request_marked_ready_once_its_check_passed(client, project):
    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a"], url=GITHUB)
    with_token(client, pid)
    assert require(client, pid, ["octocat"]).status_code == 200
    land_tick(client)
    (spec,) = fake.train_specs
    assert spec.draft  # nobody merges it on GitHub before its check passed
    number = fake.train_results[-1].number
    finish_check(client, fake)
    # Ready for its approvers once the check passed (a bot reviews only ready pull requests); still not landed without them.
    assert fake.readied == [(number, 0)] and fake.land_specs == []
    land_tick(client)
    assert fake.readied == [(number, 0)]  # once
    review(fake, number, "octocat", "APPROVED")
    land_tick(client)
    wait_for(lambda: idle(client, pid_of(client)))
    assert len(fake.land_specs) == 1


def test_a_pull_request_merged_by_hand_while_its_check_ran_counts_as_landed_not_as_failed(client, project):
    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a"], url=GITHUB)
    with_token(client, pid)
    assert require(client, pid, ["octocat"]).status_code == 200
    land_tick(client)
    number = fake.train_results[-1].number
    key = ("acme/api", number)
    fake.pulls[key] = fake.pulls[key].model_copy(update={"state": "merged"})
    finish_check(client, fake, every=True)  # the check fails after the merge
    wait_for(lambda: "Landed on main in api" in last_update(fake))
    assert "merged on GitHub by hand, before its check passed" in last_update(fake) and fake.land_specs == []
    assert number not in fake.closed and not any(a["title"].startswith("Make") for a in assignments(client, pid))


def test_a_github_checked_train_gets_no_draft(client, project):
    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a"], url=GITHUB, check_command="")
    with_token(client, pid)
    assert require(client, pid, ["octocat"]).status_code == 200
    land_tick(client)
    assert not fake.train_specs[-1].draft  # GitHub merges it through its pull request


def test_a_pull_request_merged_by_hand_before_its_approval_tells_the_manager(client, project):
    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a"], url=GITHUB)
    with_token(client, pid)
    assert require(client, pid, ["octocat"]).status_code == 200
    land_tick(client)
    number = fake.train_results[-1].number
    finish_check(client, fake)
    key = ("acme/api", number)
    fake.pulls[key] = fake.pulls[key].model_copy(update={"state": "merged"})
    land_tick(client)
    wait_for(lambda: idle(client, pid_of(client)) and "Landed on main in api" in last_update(fake))
    assert "merged on GitHub by hand, without the approval of octocat" in last_update(fake) and fake.land_specs == []


def test_a_check_that_cannot_be_started_closes_the_assemblys_pull_request(client, project):
    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a"], url=GITHUB)
    with_token(client, pid)
    assert require(client, pid, ["octocat"]).status_code == 200
    fake.check_error = "runner busy"
    land_tick(client)
    number = fake.train_results[-1].number
    assert number in fake.closed and not client.get(f"/api/projects/{pid}/flow").json()["trains"]
    fake.check_error = ""
    land_tick(client)
    assert len(fake.train_specs) == 2 and len(fake.check_specs) == 1 and fake.train_results[-1].number not in fake.closed


def test_approvers_required_while_a_train_without_a_pull_request_is_checked_assemble_it_again(client, project):
    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a"], url=GITHUB)
    with_token(client, pid)
    land_tick(client)
    assert fake.train_specs[-1].github is None
    assert require(client, pid, ["octocat"]).status_code == 200
    finish_check(client, fake)
    assert fake.land_specs == [] and "Not landed" not in last_update(fake)  # not stuck
    land_tick(client)
    assert len(fake.train_specs) == 2 and fake.train_specs[-1].github == "acme/api" and fake.train_specs[-1].members == ["feat-a"]


def test_a_draft_that_could_not_be_marked_ready_is_marked_ready_with_the_next_look(client, project):
    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a"], url=GITHUB)
    with_token(client, pid)
    assert require(client, pid, ["octocat"]).status_code == 200
    land_tick(client)
    number = fake.train_results[-1].number
    fake.ready_fails = 1
    finish_check(client, fake)  # the call right after the check gets lost; the approval look sees the draft and asks again
    assert not fake.pulls[("acme/api", number)].draft and len(fake.readied) == 2
    land_tick(client)
    assert len(fake.readied) == 2  # ready: not asked again


def test_a_branch_handed_over_again_while_its_train_ran_is_not_marked_merged_with_that_train(client, project):
    from sqlalchemy import select, update

    from plainboard.models import Landing, LandingStatus
    from plainboard.services import landings as landing_service
    from test_mcp_server import db

    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a"], url=GITHUB)
    with_token(client, pid)
    assert require(client, pid, ["octocat"]).status_code == 200
    land_tick(client)
    number = fake.train_results[-1].number

    async def newer(s):  # what a hand-over of a newer commit does while the branch is on a train
        await s.execute(update(Landing).where(Landing.branch == "feat-a").values(head_sha="sha-newer", hold=landing_service.NEXT))
        await s.commit()

    db(newer)
    fake.branches["feat-a"] = "sha-newer"
    first = train_of(client, pid)["id"]
    key = ("acme/api", number)
    fake.pulls[key] = fake.pulls[key].model_copy(update={"state": "merged"})  # merged by hand
    finish_check(client, fake, every=True)
    wait_for(lambda: "Landed on main in api" in last_update(fake))

    async def row(s):
        return (await s.execute(select(Landing.status, Landing.head_sha, Landing.train_id))).one()

    status, head, train_id = db(row)
    assert status != LandingStatus.MERGED and head == "sha-newer" and train_id != first  # the newer commit goes on the next train

