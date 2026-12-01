from dataclasses import replace
from datetime import datetime

import pytest

from integrity.decisions import ActionCall, ActionResult, Decision, apply_decision
from integrity.reports import Job


def open_message_job(
    *,
    author_id: str | None = "author",
    subject_id: str = "m1",
    job_id: str = "job-1",
) -> Job:
    return _job("message", subject_id, author_id=author_id, job_id=job_id)


def open_person_job(
    *,
    subject_id: str = "person-1",
    author_id: str | None = "not-the-subject",
) -> Job:
    return _job("person", subject_id, author_id=author_id, snapshot_text="Ada")


def open_club_job() -> Job:
    return _job("club", "club-1", author_id="host-1", snapshot_text="Owls\nabout")


def _job(
    surface: str,
    subject_id: str,
    *,
    author_id: str | None,
    job_id: str = "job-1",
    snapshot_text: str = "hello",
) -> Job:
    return Job(
        id=job_id,
        surface=surface,
        subject_id=subject_id,
        author_id=author_id,
        status="open",
        reporter_ids=("reporter",),
        snapshot_text=snapshot_text,
        coop_report_id=None,
    )


class MemoryDecisions:
    def __init__(self) -> None:
        self.jobs: list[Job] = []
        self.decisions: list[Decision] = []
        self.marks: list[tuple[str, str]] = []

    def save(self, job: Job) -> None:
        for index, existing in enumerate(self.jobs):
            if existing.id == job.id:
                self.jobs[index] = job
                return
        self.jobs.append(job)

    def mark(self, job_id: str, status: str) -> None:
        for index, existing in enumerate(self.jobs):
            if existing.id == job_id:
                self.jobs[index] = replace(existing, status=status)
                self.marks.append((job_id, status))
                return
        raise KeyError(job_id)

    def save_decision(self, decision: Decision) -> None:
        self.decisions.append(decision)


class FakeActions:
    def __init__(self, ok: bool = True, result: str | None = None) -> None:
        self.ok = ok
        self.result = result
        self.calls: list[ActionCall] = []

    def apply(self, call: ActionCall) -> ActionResult:
        self.calls.append(call)
        return ActionResult(ok=self.ok, result=self.result)


def saved(job: Job) -> tuple[MemoryDecisions, Job]:
    store = MemoryDecisions()
    store.save(job)
    return store, job


def test_allow_does_not_call_the_action_service():
    actions = FakeActions()
    store, job = saved(open_message_job())
    done = apply_decision(store, actions, job, "allow", actor="mod@example.com", rule_id=None)
    assert actions.calls == []
    assert done.status == "kept"
    assert len(store.decisions) == 1
    decision = store.decisions[-1]
    assert decision.action == "allow"
    assert decision.layer == "human"
    assert decision.result is None
    assert decision.subject == job.subject_id
    assert decision.surface == "message"
    assert decision.actor == "mod@example.com"
    assert decision.rule_id is None
    assert isinstance(decision.created_at, datetime)
    assert decision.created_at.tzinfo is not None
    assert store.marks == [(job.id, "kept")]
    assert store.jobs == [done]
    assert done == replace(job, status="kept")


def test_failed_remove_leaves_the_job_open_and_writes_no_decision():
    actions = FakeActions(ok=False, result="deleted")
    store, job = saved(open_message_job())
    done = apply_decision(store, actions, job, "remove", actor="mod@example.com", rule_id=None)
    assert done.status == "open"
    assert store.decisions == []
    assert store.marks == []
    assert store.jobs == [job]
    assert len(actions.calls) == 1
    call = actions.calls[0]
    assert call.action == "remove_content"
    assert call.caller == "integrity"
    assert call.subject_id == job.subject_id
    assert call.surface == "message"
    assert call.actor == "mod@example.com"
    assert call.rule_id is None
    assert call.idempotency_key == f"{job.id}:remove"
    assert done == job


def test_suspend_and_remove_uses_the_author_and_records_the_result():
    actions = FakeActions(ok=True, result="suspended_and_removed")
    store, job = saved(open_message_job(author_id="user-9"))
    done = apply_decision(
        store,
        actions,
        job,
        "suspend_and_remove_content",
        actor="mod@example.com",
        rule_id=None,
    )
    call = actions.calls[0]
    assert call.action == "suspend_and_remove_content"
    assert call.subject_id == "user-9"
    assert call.surface is None
    assert call.caller == "integrity"
    assert call.actor == "mod@example.com"
    assert call.idempotency_key == f"{job.id}:suspend_and_remove_content"
    assert done.status == "removed"
    assert len(store.decisions) == 1
    decision = store.decisions[-1]
    assert decision.result == "suspended_and_removed"
    assert decision.action == "suspend_and_remove_content"
    assert decision.layer == "human"
    assert decision.subject == "user-9"
    assert decision.surface == "message"
    assert decision.rule_id is None
    assert isinstance(decision.created_at, datetime)
    assert store.marks == [(job.id, "removed")]
    assert done == replace(job, status="removed")


def test_suspend_sends_suspend_user_for_the_author():
    actions = FakeActions(ok=True, result="suspended")
    store, job = saved(open_message_job(author_id="user-9", subject_id="m1"))
    done = apply_decision(
        store,
        actions,
        job,
        "suspend",
        actor="mod@example.com",
        rule_id="rule-7",
    )
    call = actions.calls[0]
    assert call.action == "suspend_user"
    assert call.subject_id == "user-9"
    assert call.surface is None
    assert call.caller == "integrity"
    assert call.rule_id == "rule-7"
    assert call.idempotency_key == f"{job.id}:suspend"
    assert done.status == "kept"
    decision = store.decisions[-1]
    assert decision.action == "suspend"
    assert decision.layer == "human"
    assert decision.subject == "user-9"
    assert decision.surface == "message"
    assert decision.result == "suspended"
    assert decision.rule_id == "rule-7"
    assert store.marks == [(job.id, "kept")]


def test_remove_sends_remove_content_for_the_message():
    actions = FakeActions(ok=True, result="deleted")
    store, job = saved(open_message_job(subject_id="m1", author_id="user-9"))
    done = apply_decision(
        store,
        actions,
        job,
        "remove",
        actor="mod@example.com",
        rule_id="rule-7",
    )
    call = actions.calls[0]
    assert call.action == "remove_content"
    assert call.subject_id == "m1"
    assert call.surface == "message"
    assert call.caller == "integrity"
    assert call.rule_id == "rule-7"
    assert call.idempotency_key == f"{job.id}:remove"
    assert done.status == "removed"
    decision = store.decisions[-1]
    assert decision.action == "remove"
    assert decision.layer == "human"
    assert decision.subject == "m1"
    assert decision.surface == "message"
    assert decision.result == "deleted"
    assert decision.rule_id == "rule-7"
    assert store.marks == [(job.id, "removed")]


def test_person_remove_raises_before_any_call():
    actions = FakeActions()
    store, job = saved(open_person_job())
    with pytest.raises(ValueError, match="remove"):
        apply_decision(store, actions, job, "remove", actor="mod@example.com", rule_id=None)
    assert actions.calls == []
    assert store.decisions == []
    assert store.marks == []
    assert store.jobs[0].status == "open"


@pytest.mark.parametrize("choice", ["suspend", "suspend_and_remove_content"])
def test_person_suspension_targets_the_person(choice: str):
    result = "suspended" if choice == "suspend" else "suspended_and_removed"
    actions = FakeActions(ok=True, result=result)
    store, job = saved(open_person_job(subject_id="person-1", author_id="not-the-subject"))
    done = apply_decision(store, actions, job, choice, actor="mod@example.com", rule_id=None)
    call = actions.calls[0]
    assert call.action == ("suspend_user" if choice == "suspend" else choice)
    assert call.subject_id == "person-1"
    assert call.surface is None
    assert call.caller == "integrity"
    assert call.idempotency_key == f"{job.id}:{choice}"
    assert done.status == ("kept" if choice == "suspend" else "removed")
    decision = store.decisions[-1]
    assert decision.subject == "person-1"
    assert decision.surface == "person"
    assert decision.action == choice
    assert decision.layer == "human"
    assert decision.result == result


def test_club_allow_keeps_the_job_without_a_call():
    actions = FakeActions()
    store, job = saved(open_club_job())
    done = apply_decision(store, actions, job, "allow", actor="mod@example.com", rule_id=None)
    assert actions.calls == []
    assert done.status == "kept"
    assert store.decisions[-1].action == "allow"
    assert store.decisions[-1].subject == "club-1"
    assert store.decisions[-1].surface == "club"
    assert store.decisions[-1].layer == "human"
    assert store.decisions[-1].result is None


@pytest.mark.parametrize("choice", ["remove", "suspend", "suspend_and_remove_content"])
def test_club_job_rejects_enforcement_before_any_call(choice: str):
    actions = FakeActions()
    store, job = saved(open_club_job())
    with pytest.raises(ValueError, match="club"):
        apply_decision(store, actions, job, choice, actor="mod@example.com", rule_id=None)
    assert actions.calls == []
    assert store.decisions == []
    assert store.marks == []
    assert store.jobs[0].status == "open"


@pytest.mark.parametrize("choice", ["suspend", "suspend_and_remove_content"])
def test_failed_suspension_leaves_the_job_open_and_writes_no_decision(choice: str):
    actions = FakeActions(ok=False, result="suspended")
    store, job = saved(open_message_job(author_id="user-9"))
    done = apply_decision(store, actions, job, choice, actor="mod@example.com", rule_id=None)
    assert done.status == "open"
    assert done == job
    assert store.decisions == []
    assert store.marks == []
    assert len(actions.calls) == 1
    assert actions.calls[0].caller == "integrity"
    assert actions.calls[0].subject_id == "user-9"


@pytest.mark.parametrize("choice", ["suspend", "suspend_and_remove_content"])
def test_message_suspend_without_author_raises_before_any_call(choice: str):
    actions = FakeActions()
    store, job = saved(open_message_job(author_id=None))
    with pytest.raises(ValueError, match="author_id"):
        apply_decision(store, actions, job, choice, actor="mod@example.com", rule_id=None)
    assert actions.calls == []
    assert store.decisions == []
    assert store.marks == []


def test_unknown_choice_raises_before_any_call():
    actions = FakeActions()
    store, job = saved(open_message_job())
    with pytest.raises(ValueError, match="choice"):
        apply_decision(store, actions, job, "ban", actor="mod@example.com", rule_id=None)
    assert actions.calls == []
    assert store.decisions == []
    assert store.marks == []


def test_unknown_surface_rejects_remove_before_any_call():
    actions = FakeActions()
    store, job = saved(_job("post", "p1", author_id="author"))
    with pytest.raises(ValueError, match="surface"):
        apply_decision(store, actions, job, "remove", actor="mod@example.com", rule_id=None)
    assert actions.calls == []
    assert store.decisions == []
    assert store.marks == []
