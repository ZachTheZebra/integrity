import io
import json
import os
import pathlib
import tomllib
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from integrity.coop_client import UrllibCoop, submit_report
from integrity.coop_setup import BRIDGE_CALLBACK_URL, ITEM_FIELDS, provision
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
        self.decisions: list = []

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

    def save_decision(self, decision) -> None:
        self.decisions.append(decision)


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
    assert flagged.job.id != opened.job.id
    assert len(coop.posts) == 2
    assert actions.calls == []
    assert [row.layer for row in store.decisions] == ["our_rule", "our_rule"]
    assert [row.action for row in store.decisions] == ["allow", "allow"]
    assert [row.rule_id for row in store.decisions] == ["message_sent", "person_flagged"]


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


class DownCoop(FakeCoop):
    def __init__(self) -> None:
        super().__init__()
        self.fail = True

    def post(self, path: str, json: dict, headers: dict) -> dict:
        if self.fail:
            raise urllib.error.URLError("down")
        return super().post(path, json, headers)


def test_failed_coop_post_is_retried_on_the_same_open_job():
    coop = DownCoop()
    first = file_through_app(coop, reporter="a")
    assert first.status_code == 502
    assert first.json()["error"] == "coop_unavailable"
    assert len(coop.store.jobs) == 1
    assert coop.store.jobs[0].coop_report_id is None
    assert coop.posts == []
    coop.fail = False
    second = file_through_app(coop, reporter="b")
    assert second.status_code == 200
    assert second.json()["job_id"] == coop.store.jobs[0].id
    assert second.json()["reporter_count"] == 2
    assert len(coop.posts) == 1
    assert coop.posts[0]["json"]["reportedItem"]["data"]["reporterCount"] == 2
    assert coop.store.jobs[0].coop_report_id == "coop-1"
    third = file_through_app(coop, reporter="c")
    assert third.status_code == 200
    assert third.json()["reporter_count"] == 3
    assert third.json()["job_id"] == second.json()["job_id"]
    assert len(coop.posts) == 1
    assert len(coop.store.jobs) == 1


def test_person_flagged_without_target_is_rejected_before_the_id_is_stored():
    log = MemoryVelocity()
    with pytest.raises(ValueError, match="distinct_target"):
        accept_event(log, event("e1", behavior="person_flagged", distinct_target=None))
    assert log.events == {}
    assert log.sets == {}
    assert accept_event(
        log, event("e1", behavior="person_flagged", distinct_target="person-1")
    )


def test_cap_opens_one_job_and_a_later_event_updates_it():
    os.environ["INTEGRITY_REPORT_TOKEN"] = "secret"
    os.environ["COOP_API_KEY"] = "test-key"
    store = MemoryStore()
    actions = FakeActions()
    coop = FakeCoop()
    log = MemoryVelocity()
    client = Client(
        create_app(Deps(store, FakeStream({}), actions, coop=coop, velocity=log))
    )
    headers = {"Authorization": "Bearer secret"}
    for index in range(1, 20):
        response = client.post(
            "/events",
            json={
                "event_id": f"m{index}",
                "user_id": "u1",
                "behavior": "message_sent",
                "timestamp": "2026-12-01T12:00:00Z",
            },
            headers=headers,
        )
        assert response.status_code == 200
        assert response.json() == {"accepted": True}
    assert store.jobs == []
    assert coop.posts == []
    fired = client.post(
        "/events",
        json={
            "event_id": "m20",
            "user_id": "u1",
            "behavior": "message_sent",
            "timestamp": "2026-12-01T12:00:00Z",
        },
        headers=headers,
    )
    assert fired.status_code == 200
    assert fired.json()["accepted"] is True
    job_id = fired.json()["job_id"]
    assert len(coop.posts) == 1
    assert len(store.decisions) == 1
    assert store.decisions[0].layer == "our_rule"
    assert store.decisions[0].action == "allow"
    assert store.decisions[0].rule_id == "message_sent"
    assert store.decisions[0].result is None
    assert actions.calls == []
    assert store.jobs[0].status == "open"
    assert store.jobs[0].behavior == "message_sent"
    assert store.jobs[0].snapshot_text == "20 in 10m"
    later = client.post(
        "/events",
        json={
            "event_id": "m21",
            "user_id": "u1",
            "behavior": "message_sent",
            "timestamp": "2026-12-01T12:00:01Z",
        },
        headers=headers,
    )
    assert later.status_code == 200
    assert later.json() == {"accepted": True, "job_id": job_id}
    assert len(coop.posts) == 1
    assert len(store.jobs) == 1
    assert len(store.decisions) == 1
    assert store.jobs[0].snapshot_text == "21 in 10m"
    assert actions.calls == []


def test_trusted_message_cap_does_not_fire_at_twenty():
    os.environ["INTEGRITY_REPORT_TOKEN"] = "secret"
    store = MemoryStore()
    actions = FakeActions()
    coop = FakeCoop()
    client = Client(
        create_app(
            Deps(store, FakeStream({}), actions, coop=coop, velocity=MemoryVelocity())
        )
    )
    headers = {"Authorization": "Bearer secret"}
    for index in range(20):
        response = client.post(
            "/events",
            json={
                "event_id": f"t{index}",
                "user_id": "trusted-user",
                "behavior": "message_sent",
                "timestamp": "2026-12-01T12:00:00Z",
                "trusted": True,
            },
            headers=headers,
        )
        assert response.status_code == 200
        assert response.json() == {"accepted": True}
    assert store.jobs == []
    assert coop.posts == []
    assert store.decisions == []
    assert actions.calls == []


def test_event_coop_failure_retries_one_post_for_the_same_event():
    os.environ["INTEGRITY_REPORT_TOKEN"] = "secret"
    os.environ["COOP_API_KEY"] = "test-key"
    store = MemoryStore()
    actions = FakeActions()
    coop = DownCoop()
    client = Client(
        create_app(
            Deps(store, FakeStream({}), actions, coop=coop, velocity=MemoryVelocity())
        )
    )
    headers = {"Authorization": "Bearer secret"}
    body = {
        "event_id": "only",
        "user_id": "u1",
        "behavior": "club_created",
        "timestamp": "2026-12-01T12:00:00Z",
    }
    for index in range(2):
        quiet = client.post(
            "/events",
            json={**body, "event_id": f"c{index}"},
            headers=headers,
        )
        assert quiet.status_code == 200
    failed = client.post("/events", json=body, headers=headers)
    assert failed.status_code == 502
    assert len(store.jobs) == 1
    assert store.jobs[0].coop_report_id is None
    assert len(store.decisions) == 1
    assert coop.posts == []
    coop.fail = False
    retried = client.post("/events", json=body, headers=headers)
    assert retried.status_code == 200
    assert retried.json()["accepted"] is False
    assert retried.json()["job_id"] == store.jobs[0].id
    assert len(coop.posts) == 1
    assert len(store.jobs) == 1
    assert len(store.decisions) == 1
    assert store.jobs[0].coop_report_id == "coop-1"
    assert actions.calls == []


def test_urllib_coop_passes_a_timeout(monkeypatch):
    seen = {}

    class Resp:
        def read(self):
            return b'{"reportId": "coop-1"}'

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def urlopen(request, timeout=None):
        seen["timeout"] = timeout
        return Resp()

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    assert UrllibCoop("http://coop.example").post("/api/v1/report", {}, {}) == {
        "reportId": "coop-1"
    }
    assert seen["timeout"] == 30


class FakeGraph:
    def __init__(self) -> None:
        self.types: dict[str, str] = {}
        self.actions: dict[str, str] = {}
        self.keys: list[dict] = []
        self.creates: list[str] = []

    def __call__(self, query: str, variables=None):
        variables = variables or {}
        if "SetupMe" in query:
            return {"me": {"id": "user-1", "orgId": "org-1"}}
        if "SetupOrg" in query:
            return {
                "org": {
                    "itemTypes": [
                        {"__typename": "ItemType", "id": item_id, "name": name}
                        for name, item_id in self.types.items()
                    ],
                    "actions": [
                        {"__typename": "CustomAction", "id": action_id, "name": name}
                        for name, action_id in self.actions.items()
                    ],
                }
            }
        if "SetupApiKeys" in query:
            return {"apiKeys": list(self.keys)}
        if "MutateUserTypeSuccessResponse" in query:
            return self._item(query, variables, "createUserItemType", "MutateUserTypeSuccessResponse")
        if "MutateContentTypeSuccessResponse" in query:
            return self._item(
                query, variables, "createContentItemType", "MutateContentTypeSuccessResponse"
            )
        if "CreateApiKeySuccessResponse" in query:
            self.creates.append("api-key")
            self.keys.append({"id": "key-1", "name": "integrity", "isActive": True})
            return {
                "createApiKey": {
                    "__typename": "CreateApiKeySuccessResponse",
                    "apiKey": "secret-key",
                }
            }
        if "RotateApiKeySuccessResponse" in query:
            self.creates.append("rotate")
            assert variables["input"] == {"id": "key-1"}
            return {
                "rotateApiKey": {
                    "__typename": "RotateApiKeySuccessResponse",
                    "apiKey": "rotated-key",
                }
            }
        if "MutateActionSuccessResponse" in query:
            name = variables["input"]["name"]
            self.creates.append(name)
            action_id = f"action-{name}"
            self.actions[name] = action_id
            return {
                "createAction": {
                    "__typename": "MutateActionSuccessResponse",
                    "data": {"id": action_id},
                }
            }
        raise AssertionError(query)

    def _item(self, query, variables, mutation, success):
        name = variables["input"]["name"]
        assert variables["input"]["fields"] == [dict(field) for field in ITEM_FIELDS]
        assert variables["input"]["fieldRoles"] == {}
        assert "createUserItemType" in query or "createContentItemType" in query
        self.creates.append(name)
        item_id = f"type-{name}"
        self.types[name] = item_id
        return {mutation: {"__typename": success, "data": {"id": item_id}}}


def test_setup_creates_item_types_a_key_and_bridge_callbacks():
    graph = FakeGraph()
    first = provision(graph)
    assert first["COOP_API_KEY"] == "secret-key"
    assert first["COOP_ITEM_TYPE_MESSAGE"] == "type-message"
    assert first["COOP_ITEM_TYPE_PERSON"] == "type-person"
    assert first["COOP_ITEM_TYPE_CLUB"] == "type-club"
    assert first["COOP_ACTION_ALLOW"] == "action-Allow"
    assert first["COOP_ACTION_REMOVE"] == "action-Remove"
    assert first["COOP_ACTION_SUSPEND"] == "action-Suspend"
    assert first["COOP_ACTION_SUSPEND_REMOVE"] == "action-Suspend and remove content"
    assert graph.creates.count("person") == 1
    assert "localhost" not in BRIDGE_CALLBACK_URL
    second = provision(graph)
    assert second["COOP_API_KEY"] == "rotated-key"
    assert graph.creates.count("person") == 1
    assert graph.creates.count("message") == 1
    assert graph.creates.count("Allow") == 1
    assert graph.creates.count("rotate") == 1


def test_setup_action_callbacks_use_the_bridge_hostname():
    seen = []

    def graphql(query, variables=None):
        variables = variables or {}
        if "SetupMe" in query:
            return {"me": {"id": "u", "orgId": "org"}}
        if "SetupOrg" in query:
            return {"org": {"itemTypes": [], "actions": []}}
        if "SetupApiKeys" in query:
            return {"apiKeys": []}
        if "MutateUserTypeSuccessResponse" in query:
            return {
                "createUserItemType": {
                    "__typename": "MutateUserTypeSuccessResponse",
                    "data": {"id": "type-person"},
                }
            }
        if "MutateContentTypeSuccessResponse" in query:
            name = variables["input"]["name"]
            return {
                "createContentItemType": {
                    "__typename": "MutateContentTypeSuccessResponse",
                    "data": {"id": f"type-{name}"},
                }
            }
        if "CreateApiKeySuccessResponse" in query:
            assert variables["input"]["name"] == "integrity"
            return {
                "createApiKey": {
                    "__typename": "CreateApiKeySuccessResponse",
                    "apiKey": "secret-key",
                }
            }
        if "MutateActionSuccessResponse" in query:
            seen.append(variables["input"])
            return {
                "createAction": {
                    "__typename": "MutateActionSuccessResponse",
                    "data": {"id": variables["input"]["name"]},
                }
            }
        raise AssertionError(query)

    provision(graphql)
    by_name = {item["name"]: item for item in seen}
    assert set(by_name) == {
        "Allow",
        "Remove",
        "Suspend",
        "Suspend and remove content",
    }
    for item in seen:
        assert item["callbackUrl"] == "http://bridge:8000/coop/actions"
        assert "localhost" not in item["callbackUrl"]
    assert by_name["Allow"]["itemTypeIds"] == [
        "type-message",
        "type-person",
        "type-club",
    ]
    assert by_name["Remove"]["itemTypeIds"] == ["type-message"]
    assert by_name["Suspend"]["itemTypeIds"] == ["type-message", "type-person"]
    assert by_name["Suspend and remove content"]["itemTypeIds"] == [
        "type-message",
        "type-person",
    ]
