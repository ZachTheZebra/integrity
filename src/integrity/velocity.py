import tomllib
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import uuid4

from integrity.coop_client import submit_report
from integrity.reports import ColonInEntityId, Job

DAY_SECONDS = 86400
_WINDOW_LABEL = {
    "message_sent": "10m",
    "club_created": "1d",
    "invite_created": "1d",
    "link_created": "1d",
    "person_flagged": "1d",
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
    if event.distinct_target is not None:
        _reject_colon(event.distinct_target)
    _reject_colon(event.behavior)
    if event.behavior == "person_flagged" and event.distinct_target is not None:
        record_distinct(log, event.user_id, event.distinct_target, event.timestamp)
    elif event.behavior != "person_flagged":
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


def open_job_for_rule(
    actions,
    *,
    behavior: str,
    count: int,
    user_id: str = "user-1",
    trusted: bool = False,
) -> RuleFire:
    # The action service is available here and must not be called. A firing
    # rule captures the entity and opens a Coop job. It does not remove or suspend.
    del actions
    if count < cap_for(behavior, trusted=trusted):
        return RuleFire(job=None, captures=())
    recorded = capture("user", user_id, behavior)
    window = _WINDOW_LABEL[behavior]
    job = Job(
        id=str(uuid4()),
        surface="person",
        subject_id=user_id,
        author_id=user_id,
        status="open",
        reporter_ids=("system",),
        snapshot_text=f"{count} in {window}",
        coop_report_id=None,
        note=f"{behavior} {count} in {window}",
    )
    report_id = submit_report(job, client=_RuleCoop())
    return RuleFire(job=replace(job, coop_report_id=report_id), captures=(recorded,))


def cap_for(behavior: str, *, trusted: bool = False) -> int:
    caps = tomllib.loads(caps_path().read_text())
    group = "trusted" if trusted else "untrusted"
    return int(caps[group][f"{behavior}_{_WINDOW_LABEL[behavior]}"])


def caps_path() -> Path:
    return Path(__file__).resolve().parents[2] / "rules" / "caps.toml"


class _RuleCoop:
    def post(self, path: str, json: dict, headers: dict[str, str]) -> dict:
        if path != "/api/v1/report" or "X-API-KEY" not in headers:
            raise ValueError("coop report")
        return {"reportId": f"velocity-{json['reportedItem']['id']}"}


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
