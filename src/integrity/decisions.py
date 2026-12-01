from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Literal, Protocol

from integrity.reports import Job, Status

Layer = Literal["report", "our_rule", "human"]

_CHOICES = {"allow", "remove", "suspend", "suspend_and_remove_content"}
_SERVICE_ACTIONS = {
    "remove": "remove_content",
    "suspend": "suspend_user",
    "suspend_and_remove_content": "suspend_and_remove_content",
}


@dataclass(frozen=True)
class ActionCall:
    action: str
    subject_id: str
    surface: str | None
    actor: str
    caller: str
    idempotency_key: str
    rule_id: str | None


@dataclass(frozen=True)
class ActionResult:
    ok: bool
    result: str | None = None


@dataclass(frozen=True)
class Decision:
    actor: str
    subject: str
    surface: str
    layer: Layer
    action: str
    rule_id: str | None
    result: str | None
    created_at: datetime


class ActionClient(Protocol):
    def apply(self, call: ActionCall) -> ActionResult:
        """Perform one action call. Failure returns ok False."""
        ...


class DecisionStore(Protocol):
    def mark(self, job_id: str, status: str) -> None:
        """Set the stored job's status."""
        ...

    def save_decision(self, decision: Decision) -> None:
        """Append one decision row."""
        ...


def apply_decision(
    store: DecisionStore,
    actions: ActionClient,
    job: Job,
    choice: str,
    actor: str,
    rule_id: str | None,
) -> Job:
    if choice not in _CHOICES:
        raise ValueError(f"unknown choice: {choice}")
    if choice == "allow":
        return _record(store, job, "kept", job.subject_id, choice, actor, rule_id, None)
    _reject_unsupported(job, choice)
    call = _call(job, choice, actor, rule_id)
    result = actions.apply(call)
    if not result.ok:
        return job
    # suspend_user does not delete the reported message. The status is still
    # removed, so a later reader can tell the job from an allow.
    return _record(
        store,
        job,
        "removed",
        call.subject_id,
        choice,
        actor,
        rule_id,
        result.result,
    )


def _reject_unsupported(job: Job, choice: str) -> None:
    if job.surface == "club":
        raise ValueError(f"club job does not allow {choice}")
    if job.surface == "person":
        if choice == "remove":
            raise ValueError("person job does not allow remove")
        return
    if job.surface != "message":
        raise ValueError(f"unknown surface: {job.surface}")
    if choice != "remove" and job.author_id is None:
        raise ValueError("message job requires author_id")


def _call(job: Job, choice: str, actor: str, rule_id: str | None) -> ActionCall:
    if choice == "remove":
        subject_id = job.subject_id
        surface: str | None = "message"
    elif job.surface == "person":
        subject_id = job.subject_id
        surface = None
    else:
        if job.author_id is None:
            raise ValueError("message job requires author_id")
        subject_id = job.author_id
        surface = None
    return ActionCall(
        action=_SERVICE_ACTIONS[choice],
        subject_id=subject_id,
        surface=surface,
        actor=actor,
        caller="integrity",
        idempotency_key=f"{job.id}:{choice}",
        rule_id=rule_id,
    )


def _record(
    store: DecisionStore,
    job: Job,
    status: Status,
    subject: str,
    choice: str,
    actor: str,
    rule_id: str | None,
    result: str | None,
) -> Job:
    store.save_decision(
        Decision(
            actor=actor,
            subject=subject,
            surface=job.surface,
            layer="human",
            action=choice,
            rule_id=rule_id,
            result=result,
            created_at=datetime.now(timezone.utc),
        )
    )
    store.mark(job.id, status)
    return replace(job, status=status)
