import io
import json
import os
import pathlib
import tomllib
from datetime import datetime, timedelta, timezone

import pytest

from integrity.coop_client import submit_report
from integrity.http_app import create_app
from integrity.reports import ColonInEntityId, Job
from integrity.velocity import (
    MemoryVelocity,
    VelocityEvent,
    accept_event,
    open_job_for_rule,
    record_distinct,
)

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def event(event_id: str, **overrides) -> VelocityEvent:
    fields = {
        "event_id": event_id,
        "timestamp": NOW,
        "user_id": "user",
        "behavior": "message_sent",
        "ip": None,
        "api_client_id": None,
        "traffic_source": "human",
        "distinct_target": None,
    }
    fields.update(overrides)
    return VelocityEvent(**fields)


class FakeCoop:
    def __init__(self) -> None:
        self.posts: list[dict] = []

    def post(self, path: str, json: dict, headers: dict) -> dict:
        self.posts.append({"path": path, "json": json, "headers": headers})
        return {"reportId": "coop-1"}


class FakeActions:
    def __init__(self) -> None:
        self.calls: list = []

    def apply(self, call):
        self.calls.append(call)


class FakeStream:
    def __init__(self, texts: dict[str, str]) -> None:
        self.texts = texts

    def get_message_text(self, message_id: str) -> str | None:
        return self.texts.get(message_id)


class MemoryStore:
    def __init__(self) -> None:
        self.jobs: list[Job] = []

    def find_open(self, surface: str, subject_id: str) -> Job | None:
        for job in self.jobs:
            if (
                job.status == "open"
                and job.surface == surface
                and job.subject_id == subject_id
            ):
                return job
        return None

    def save(self, job: Job) -> None:
        for index, existing in enumerate(self.jobs):
            if existing.id == job.id:
                self.jobs[index] = job
                return
        self.jobs.append(job)


class Deps:
    def __init__(self, store, stream, actions, coop=None, velocity=None) -> None:
        self.store = store
        self.stream = stream
        self.actions = actions
        self.coop = coop
        self.velocity = velocity


class Response:
    def __init__(self, status_code: int, body: bytes) -> None:
        self.status_code = status_code
        self.body = body

    def json(self) -> dict:
        return json.loads(self.body)


class Client:
    def __init__(self, app) -> None:
        self.app = app

    def post(self, path: str, json=None, headers=None) -> Response:
        raw = b"" if json is None else json_dumps(json)
        header_map = dict(headers or {})
        environ = {
            "REQUEST_METHOD": "POST",
            "PATH_INFO": path,
            "CONTENT_LENGTH": str(len(raw)),
            "CONTENT_TYPE": "application/json",
            "wsgi.input": io.BytesIO(raw),
        }
        for name, value in header_map.items():
            environ["HTTP_" + name.upper().replace("-", "_")] = value
        captured: dict = {}

        def start_response(status, response_headers, exc_info=None):
            captured["status"] = status

        body = b"".join(self.app(environ, start_response))
        return Response(int(captured["status"].split()[0]), body)


def json_dumps(payload) -> bytes:
    return json.dumps(payload).encode()


def file_through_app(coop: FakeCoop, reporter: str = "a") -> Response:
    if getattr(coop, "client", None) is None:
        os.environ["INTEGRITY_REPORT_TOKEN"] = "secret"
        os.environ["COOP_API_KEY"] = "test-key"
        store = MemoryStore()
        log = MemoryVelocity()
        deps = Deps(
            store,
            FakeStream({"m1": "hello"}),
            FakeActions(),
            coop=coop,
            velocity=log,
        )
        coop.client = Client(create_app(deps))
        coop.log = log
        coop.store = store
    return coop.client.post(
        "/reports",
        json={
            "reporter_id": reporter,
            "surface": "message",
            "subject_id": "m1",
            "author_id": "author",
            "note": "left on the table",
        },
        headers={"Authorization": "Bearer secret"},
    )


def test_first_report_posts_once_and_second_reporter_does_not_post_again():
    coop = FakeCoop()
    first = file_through_app(coop, reporter="a")
    second = file_through_app(coop, reporter="b")
    assert first.status_code == second.status_code == 200
    assert first.json()["reporter_count"] == 1
    assert second.json()["reporter_count"] == 2
    assert second.json()["job_id"] == first.json()["job_id"]
    assert len(coop.posts) == 1
    assert coop.posts[0]["path"] == "/api/v1/report"
    assert coop.posts[0]["headers"]["X-API-KEY"] == "test-key"
    body = coop.posts[0]["json"]
    assert body["reporter"]["id"] == "a"
    assert body["reportedItem"]["data"]["text"] == "hello"
    assert body["reportedItem"]["data"]["authorId"] == "author"
    assert body["reportedItem"]["data"]["note"] == "left on the table"
    assert body["reportedItem"]["data"]["reporterCount"] == 1
    assert "csam" not in body.get("reportedForReason", {})
    assert coop.store.jobs[0].note == "left on the table"
    assert coop.store.jobs[0].coop_report_id == "coop-1"
    assert set(coop.log.sets) == {
        "user:a:person_flagged",
        "user:b:person_flagged",
    }
    assert list(coop.log.sets["user:a:person_flagged"]) == ["author"]
    assert list(coop.log.sets["user:b:person_flagged"]) == ["author"]


def test_same_person_flagged_twice_counts_once():
    log = MemoryVelocity()
    assert record_distinct(log, "reporter", "person-1", NOW) == 1
    assert record_distinct(log, "reporter", "person-1", NOW) == 1
    assert record_distinct(log, "reporter", "person-2", NOW) == 2


def test_distinct_count_drops_targets_older_than_a_day():
    log = MemoryVelocity()
    stale = NOW - timedelta(days=1, seconds=1)
    assert record_distinct(log, "reporter", "stale", stale) == 1
    assert record_distinct(log, "reporter", "fresh", NOW) == 1
    kept = MemoryVelocity()
    assert record_distinct(kept, "reporter", "edge", NOW - timedelta(days=1)) == 1
    assert record_distinct(kept, "reporter", "fresh", NOW) == 2


def test_colon_in_distinct_ids_is_rejected_before_write():
    log = MemoryVelocity()
    with pytest.raises(ColonInEntityId):
        record_distinct(log, "bad:user", "person-1", NOW)
    with pytest.raises(ColonInEntityId):
        record_distinct(log, "reporter", "bad:person", NOW)
    assert log.sets == {}


def test_retried_event_id_does_not_count_twice():
    log = MemoryVelocity()
    assert accept_event(log, event("e1")) is True
    assert accept_event(log, event("e1")) is False
    assert log.count("message_sent") == 1


def test_colon_in_event_user_is_rejected_before_write():
    log = MemoryVelocity()
    with pytest.raises(ColonInEntityId):
        accept_event(log, event("e1", user_id="bad:user"))
    assert log.count("message_sent") == 0
    assert log.sets == {}


def test_event_route_says_duplicate_and_does_not_file():
    os.environ["INTEGRITY_REPORT_TOKEN"] = "secret"
    store = MemoryStore()
    actions = FakeActions()
    log = MemoryVelocity()
    client = Client(create_app(Deps(store, FakeStream({}), actions, velocity=log)))
    body = {
        "event_id": "e1",
        "user_id": "u1",
        "behavior": "message_sent",
        "ip": "203.0.113.5",
        "traffic_source": "human",
    }
    headers = {"Authorization": "Bearer secret"}
    first = client.post("/events", json=body, headers=headers)
    second = client.post("/events", json=body, headers=headers)
    assert first.status_code == second.status_code == 200
    assert first.json() == {"accepted": True}
    assert second.json() == {"accepted": False}
    assert log.count("message_sent") == 1
    assert store.jobs == []
    assert actions.calls == []


def test_rules_file_uses_the_spec_caps():
    text = pathlib.Path("rules/velocity.sml").read_text()
    assert "message_sent" in text and "20" in text and "100" in text
    assert "person_flagged" in text and "10" in text
    assert "VelocityCount" in text
    assert "club_created" in text and "invite_created" in text and "link_created" in text
    assert "capture" in text
    caps = tomllib.loads(pathlib.Path("rules/caps.toml").read_text())
    assert caps["untrusted"]["club_created_1d"] == 3
    assert caps["untrusted"]["invite_created_1d"] == 10
    assert caps["untrusted"]["link_created_1d"] == 3


def test_a_firing_rule_does_not_call_the_action_service():
    actions = FakeActions()
    coop = FakeCoop()
    store = MemoryStore()
    os.environ["COOP_API_KEY"] = "test-key"
    quiet = open_job_for_rule(
        actions, behavior="message_sent", count=19, store=store, coop=coop
    )
    assert quiet.job is None
    assert quiet.captures == ()
    assert actions.calls == []
    assert coop.posts == []
    assert store.jobs == []
    opened = open_job_for_rule(
        actions, behavior="message_sent", count=20, store=store, coop=coop
    )
    assert actions.calls == []
    assert opened.job is not None
    assert opened.job.status == "open"
    assert opened.job.coop_report_id == "coop-1"
    assert opened.captures[0].behavior == "message_sent"
    assert len(coop.posts) == 1
    assert coop.posts[0]["path"] == "/api/v1/report"
    assert coop.posts[0]["headers"]["X-API-KEY"] == "test-key"
    assert coop.posts[0]["json"]["reportedItem"]["data"]["text"] == opened.job.snapshot_text
    assert store.jobs == [opened.job]
    flagged = open_job_for_rule(
        actions, behavior="person_flagged", count=10, store=store, coop=coop
    )
    assert flagged.job is not None
    assert flagged.job.coop_report_id == "coop-1"
    assert actions.calls == []


def test_submit_report_reads_the_job_note():
    job = Job(
        id="job-1",
        surface="message",
        subject_id="m1",
        author_id="author",
        status="open",
        reporter_ids=("a",),
        snapshot_text="hello",
        coop_report_id=None,
        note="spam",
    )
    coop = FakeCoop()
    os.environ["COOP_API_KEY"] = "test-key"
    assert submit_report(job, client=coop) == "coop-1"
    data = coop.posts[0]["json"]["reportedItem"]["data"]
    assert data["text"] == "hello"
    assert data["authorId"] == "author"
    assert data["note"] == "spam"
    assert data["reporterCount"] == 1
