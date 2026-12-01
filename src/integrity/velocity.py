import tomllib
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import uuid4

from integrity.coop_client import submit_report
from integrity.decisions import Decision
from integrity.reports import ColonInEntityId, Job

DAY_SECONDS = 86400
_WINDOW_LABEL = {
    "message_sent": "10m",
    "club_created": "1d",
    "invite_created": "1d",
    "link_created": "1d",
    "person_flagged": "1d",
}
# Seconds, not the plugin's duration strings. 7d is never passed to int().
_WINDOW_SECONDS = {
    "message_sent": 600,
    "club_created": DAY_SECONDS,
    "invite_created": DAY_SECONDS,
    "link_created": DAY_SECONDS,
    "person_flagged": DAY_SECONDS,
}


@dataclass(frozen=True)
class VelocityEvent:
    event_id: str
    timestamp: datetime
    user_id: str
    behavior: str
    ip: str | None
    api_client_id: str | None
    traffic_source: Literal["human", "api"]
    distinct_target: str | None
    trusted: bool = False


@dataclass(frozen=True)
class Capture:
    entity_type: str
    entity_id: str
    behavior: str


@dataclass(frozen=True)
class RuleFire:
    job: Job | None
    captures: tuple[Capture, ...]


class MemoryVelocity:
    """In-memory stand-in for the counter's Redis sorted sets."""

    def __init__(self) -> None:
        self.sets: dict[str, dict[str, int]] = {}
        self.events: dict[str, VelocityEvent] = {}

    def zadd(self, key: str, member: str, score: int) -> None:
        self.sets.setdefault(key, {})[member] = score

    def zcount(self, key: str, low: int, high: int) -> int:
        found = self.sets.get(key, {})
        return sum(1 for score in found.values() if low <= score <= high)

    def count(self, behavior: str) -> int:
        return sum(1 for event in self.events.values() if event.behavior == behavior)


def record_distinct(log: MemoryVelocity, user_id: str, target_id: str, at: datetime) -> int:
    _reject_colon(user_id)
    _reject_colon(target_id)
    key = _key("user", user_id, "person_flagged")
    score = _unix(at)
    log.zadd(key, target_id, score)
    return log.zcount(key, score - DAY_SECONDS, score)


def accept_event(log: MemoryVelocity, event: VelocityEvent) -> bool:
    if event.event_id in log.events:
        return False
    _reject_colon(event.user_id)
    _reject_colon(event.behavior)
    if event.behavior not in _WINDOW_SECONDS:
        raise ValueError(event.behavior)
    if event.behavior == "person_flagged":
        # Reject before the event id is stored, so a retry can still count.
        if event.distinct_target is None:
            raise ValueError("distinct_target")
        record_distinct(log, event.user_id, event.distinct_target, event.timestamp)
    else:
        if event.distinct_target is not None:
            _reject_colon(event.distinct_target)
        log.zadd(
            _key("user", event.user_id, event.behavior),
            event.event_id,
            _unix(event.timestamp),
        )
    log.events[event.event_id] = event
    return True


def capture(entity_type: str, entity_id: str, behavior: str) -> Capture:
    _reject_colon(entity_id)
    return Capture(entity_type=entity_type, entity_id=entity_id, behavior=behavior)


def count_in_window(log: MemoryVelocity, event: VelocityEvent) -> int:
    score = _unix(event.timestamp)
    window = _WINDOW_SECONDS[event.behavior]
    return log.zcount(
        _key("user", event.user_id, event.behavior),
        score - window,
        score,
    )


def open_job_for_rule(
    actions,
    *,
    behavior: str,
    count: int,
    store,
    coop=None,
    user_id: str = "user-1",
    trusted: bool = False,
) -> RuleFire:
    # The action service is available here and must not be called. A firing
    # cap opens one Coop job for this user and behavior. It does not remove
    # or suspend. A later event updates that job and does not post again.
    del actions
    if count < cap_for(behavior, trusted=trusted):
        return RuleFire(job=None, captures=())
    recorded = capture("user", user_id, behavior)
    window = _WINDOW_LABEL[behavior]
    text = f"{count} in {window}"
    note = f"{behavior} {count} in {window}"
    existing = _find_open_rule(store, user_id, behavior)
    if existing is not None:
        updated = replace(existing, snapshot_text=text, note=note)
        store.save(updated)
        if updated.coop_report_id is None and coop is not None:
            report_id = submit_report(updated, client=coop)
            updated = replace(updated, coop_report_id=report_id)
            store.save(updated)
        return RuleFire(job=updated, captures=(recorded,))
    job = Job(
        id=str(uuid4()),
        surface="person",
        subject_id=user_id,
        author_id=user_id,
        status="open",
        reporter_ids=("system",),
        snapshot_text=text,
        coop_report_id=None,
        note=note,
        behavior=behavior,
    )
    store.save(job)
    store.save_decision(
        Decision(
            actor="system",
            subject=user_id,
            surface="person",
            layer="our_rule",
            action="allow",
            rule_id=behavior,
            result=None,
            created_at=datetime.now(timezone.utc),
        )
    )
    if coop is not None:
        report_id = submit_report(job, client=coop)
        job = replace(job, coop_report_id=report_id)
        store.save(job)
    return RuleFire(job=job, captures=(recorded,))


def _find_open_rule(store, user_id: str, behavior: str) -> Job | None:
    jobs = getattr(store, "jobs", None)
    if jobs is None:
        found = store.find_open("person", user_id)
        if found is not None and found.behavior == behavior:
            return found
        return None
    for job in jobs:
        if (
            job.status == "open"
            and job.surface == "person"
            and job.subject_id == user_id
            and job.behavior == behavior
        ):
            return job
    return None


def cap_for(behavior: str, *, trusted: bool = False) -> int:
    caps = tomllib.loads(caps_path().read_text())
    group = "trusted" if trusted else "untrusted"
    return int(caps[group][f"{behavior}_{_WINDOW_LABEL[behavior]}"])


def caps_path() -> Path:
    return Path(__file__).resolve().parents[2] / "rules" / "caps.toml"


def _key(entity_type: str, entity_id: str, behavior: str) -> str:
    _reject_colon(entity_type)
    _reject_colon(entity_id)
    _reject_colon(behavior)
    return f"{entity_type}:{entity_id}:{behavior}"


def _reject_colon(entity_id: str) -> None:
    if ":" in entity_id:
        raise ColonInEntityId(entity_id)


def _unix(at: datetime) -> int:
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return int(at.timestamp())
