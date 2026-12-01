import base64
import io
import json
import os
from dataclasses import replace

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from integrity.decisions import ActionResult
from integrity.http_app import create_app


def message_body(subject_id: str, reporter: str = "reporter") -> dict:
    return {
        "reporter_id": reporter,
        "surface": "message",
        "subject_id": subject_id,
        "author_id": "author",
    }


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


class FakeStream:
    def __init__(self, texts: dict[str, str]) -> None:
        self.texts = texts

    def get_message_text(self, message_id: str) -> str | None:
        return self.texts.get(message_id)


class MemoryStore:
    def __init__(self) -> None:
        self.jobs: list = []
        self.decisions: list = []

    def find_open(self, surface: str, subject_id: str):
        for job in self.jobs:
            if (
                job.status == "open"
                and job.surface == surface
                and job.subject_id == subject_id
            ):
                return job
        return None

    def save(self, job) -> None:
        for index, existing in enumerate(self.jobs):
            if existing.id == job.id:
                self.jobs[index] = job
                return
        self.jobs.append(job)

    def mark(self, job_id: str, status: str) -> None:
        for index, existing in enumerate(self.jobs):
            if existing.id == job_id:
                self.jobs[index] = replace(existing, status=status)
                return
        raise KeyError(job_id)

    def save_decision(self, decision) -> None:
        self.decisions.append(decision)


class FakeActions:
    def __init__(self, ok: bool = True, result: str | None = "deleted") -> None:
        self.ok = ok
        self.result = result
        self.calls: list = []

    def apply(self, call) -> ActionResult:
        self.calls.append(call)
        return ActionResult(ok=self.ok, result=self.result)


class Deps:
    def __init__(self, store: MemoryStore, stream: FakeStream, actions: FakeActions) -> None:
        self.store = store
        self.stream = stream
        self.actions = actions


class Response:
    def __init__(self, status_code: int, body: bytes) -> None:
        self.status_code = status_code
        self.body = body

    def json(self) -> dict:
        return json.loads(self.body)


class Client:
    def __init__(self, app, store: MemoryStore, actions: FakeActions, private_key) -> None:
        self.app = app
        self.store = store
        self.actions = actions
        self._private_key = private_key

    def sign(self, body: bytes) -> str:
        signature = self._private_key.sign(body, padding.PKCS1v15(), hashes.SHA256())
        return base64.b64encode(signature).decode("ascii")

    def post(self, path: str, json=None, data=None, headers=None) -> Response:
        if json is not None:
            raw = json_dumps(json)
        elif data is None:
            raw = b""
        elif isinstance(data, bytes):
            raw = data
        else:
            raw = data.encode()
        header_map = dict(headers or {})
        environ = {
            "REQUEST_METHOD": "POST",
            "PATH_INFO": path,
            "CONTENT_LENGTH": str(len(raw)),
            "CONTENT_TYPE": header_map.get("Content-Type", "application/json"),
            "wsgi.input": io.BytesIO(raw),
        }
        for name, value in header_map.items():
            if name.lower() in ("content-type", "content-length"):
                continue
            environ["HTTP_" + name.upper().replace("-", "_")] = value
        captured: dict = {}

        def start_response(status, response_headers, exc_info=None):
            captured["status"] = status

        chunks = self.app(environ, start_response)
        body = b"".join(chunks)
        return Response(int(captured["status"].split()[0]), body)


def json_dumps(payload) -> bytes:
    return json.dumps(payload).encode()


def _keypair():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    return private, pem


def _set_env(token: str | None, pem: str) -> None:
    if token is None:
        os.environ.pop("INTEGRITY_REPORT_TOKEN", None)
    else:
        os.environ["INTEGRITY_REPORT_TOKEN"] = token
    os.environ["COOP_WEBHOOK_PUBLIC_KEY"] = pem
    os.environ["COOP_ACTION_ALLOW"] = "allow-id"
    os.environ["COOP_ACTION_REMOVE"] = "remove"
    os.environ["COOP_ACTION_SUSPEND"] = "suspend-id"
    os.environ["COOP_ACTION_SUSPEND_REMOVE"] = "suspend-remove-id"


def client_with(stream, token=None, actions=None) -> Client:
    store = MemoryStore()
    if actions is None:
        actions = FakeActions()
    private, pem = _keypair()
    _set_env(token, pem)
    app = create_app(Deps(store, FakeStream(stream), actions))
    return Client(app, store, actions, private)


def post_coop(client: Client, payload: dict, headers=None) -> Response:
    raw = json_dumps(payload)
    signature = {"Coop-Signature": client.sign(raw)}
    if headers:
        signature.update(headers)
    return client.post("/coop/actions", data=raw, headers=signature)


def coop_body(
    action_id: str,
    *,
    subject_id: str = "m1",
    surface: str = "message",
    actor: str | None = "mod@example.com",
) -> dict:
    payload = {
        "item": {"id": subject_id, "typeId": surface},
        "action": {"id": action_id},
        "creator": {"id": "not-the-author", "typeId": "person"},
    }
    if actor is not None:
        payload["actorEmail"] = actor
    return payload


def test_report_without_token_is_401_and_files_nothing():
    client = client_with(stream={"m1": "hello"})
    response = client.post("/reports", json=message_body("m1"))
    assert response.status_code == 401
    assert client.store.jobs == []


def test_wrong_token_is_401_and_files_nothing():
    client = client_with(stream={"m1": "hello"}, token="secret")
    response = client.post("/reports", json=message_body("m1"), headers=auth("nope"))
    assert response.status_code == 401
    assert client.store.jobs == []
    assert client.actions.calls == []


def test_missing_message_is_404():
    client = client_with(stream={}, token="secret")
    response = client.post("/reports", json=message_body("missing"), headers=auth("secret"))
    assert response.status_code == 404
    assert response.json()["error"] == "missing_message"
    assert client.store.jobs == []


def test_message_report_returns_reporter_count():
    client = client_with(stream={"m1": "from-stream"}, token="secret")
    body = message_body("m1")
    body["note"] = "spam"
    body["snapshot"] = {"name": "ignored", "text": "from-caller"}
    response = client.post("/reports", json=body, headers=auth("secret"))
    assert response.status_code == 200
    payload = response.json()
    assert payload["reporter_count"] == 1
    assert set(payload) == {"job_id", "reporter_count"}
    assert client.store.jobs[0].id == payload["job_id"]
    assert client.store.jobs[0].snapshot_text == "from-stream"
    assert client.store.jobs[0].author_id == "author"
    assert client.store.jobs[0].status == "open"
    assert client.actions.calls == []


def test_second_reporter_returns_the_same_job():
    client = client_with(stream={"m1": "hello"}, token="secret")
    first = client.post("/reports", json=message_body("m1", reporter="a"), headers=auth("secret"))
    second = client.post("/reports", json=message_body("m1", reporter="b"), headers=auth("secret"))
    again = client.post("/reports", json=message_body("m1", reporter="a"), headers=auth("secret"))
    assert first.status_code == second.status_code == again.status_code == 200
    assert second.json()["job_id"] == first.json()["job_id"] == again.json()["job_id"]
    assert second.json()["reporter_count"] == 2
    assert again.json()["reporter_count"] == 2
    assert len(client.store.jobs) == 1


def test_colon_in_subject_id_is_400():
    client = client_with(stream={"bad:id": "hello"}, token="secret")
    response = client.post("/reports", json=message_body("bad:id"), headers=auth("secret"))
    assert response.status_code == 400
    assert response.json()["error"] == "colon_in_entity_id"
    assert client.store.jobs == []


def test_invalid_report_is_400():
    client = client_with(stream={"m1": "hello"}, token="secret")
    body = message_body("m1")
    body["author_id"] = None
    response = client.post("/reports", json=body, headers=auth("secret"))
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_report"
    assert client.store.jobs == []
    malformed = client.post("/reports", data=b"not-json", headers=auth("secret"))
    assert malformed.status_code == 400
    assert malformed.json()["error"] == "invalid_report"
    assert client.store.jobs == []


def test_person_snapshot_fields_are_mapped():
    client = client_with(stream={}, token="secret")
    response = client.post(
        "/reports",
        json={
            "reporter_id": "reporter",
            "surface": "person",
            "subject_id": "p1",
            "snapshot": {"name": "Ada", "text": "ignored"},
        },
        headers=auth("secret"),
    )
    assert response.status_code == 200
    assert response.json()["reporter_count"] == 1
    job = client.store.jobs[0]
    assert job.surface == "person"
    assert job.subject_id == "p1"
    assert job.author_id is None
    assert job.snapshot_text == "Ada"
    assert job.status == "open"


def test_club_snapshot_fields_are_mapped():
    client = client_with(stream={}, token="secret")
    response = client.post(
        "/reports",
        json={
            "reporter_id": "reporter",
            "surface": "club",
            "subject_id": "c1",
            "author_id": "host",
            "snapshot": {"name": "Owls", "text": "about"},
        },
        headers=auth("secret"),
    )
    assert response.status_code == 200
    job = client.store.jobs[0]
    assert job.surface == "club"
    assert job.author_id == "host"
    assert job.snapshot_text == "Owls\nabout"


@pytest.mark.parametrize("headers", [None, auth("nope")])
def test_event_missing_or_wrong_token_is_401(headers):
    client = client_with(stream={"m1": "hello"}, token="secret")
    response = client.post(
        "/events",
        json={"event_id": "e1", "user_id": "u1", "behavior": "message_sent"},
        headers=headers,
    )
    assert response.status_code == 401
    assert client.store.jobs == []
    assert client.actions.calls == []


def test_event_is_accepted_without_filing_or_calling():
    client = client_with(stream={"m1": "hello"}, token="secret")
    body = {
        "event_id": "e1",
        "user_id": "u1",
        "behavior": "message_sent",
        "ip": "203.0.113.5",
        "traffic_source": "human",
    }
    first = client.post("/events", json=body, headers=auth("secret"))
    second = client.post("/events", json=body, headers=auth("secret"))
    assert first.status_code == second.status_code == 200
    assert first.json() == {"accepted": True}
    assert second.json() == {"accepted": False}
    assert client.store.jobs == []
    assert client.actions.calls == []
    assert client.store.decisions == []


def test_person_flagged_without_target_can_be_retried():
    client = client_with(stream={}, token="secret")
    body = {"event_id": "e1", "user_id": "u1", "behavior": "person_flagged"}
    missing = client.post("/events", json=body, headers=auth("secret"))
    assert missing.status_code == 400
    assert missing.json()["error"] == "invalid_event"
    body["distinct_target"] = "person-1"
    again = client.post("/events", json=body, headers=auth("secret"))
    assert again.status_code == 200
    assert again.json()["accepted"] is True
    assert client.store.jobs == []
    assert client.actions.calls == []


def test_event_missing_behavior_is_400():
    client = client_with(stream={}, token="secret")
    response = client.post(
        "/events",
        json={"event_id": "e1", "user_id": "u1"},
        headers=auth("secret"),
    )
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_event"
    assert client.store.jobs == []
    assert client.actions.calls == []


@pytest.mark.parametrize(
    ("action_id", "choice", "service_action", "target", "status", "result"),
    [
        pytest.param(
            "remove",
            "remove",
            "remove_content",
            "m1",
            "removed",
            "deleted",
            id="remove",
        ),
        pytest.param(
            "suspend-id",
            "suspend",
            "suspend_user",
            "author",
            "removed",
            "suspended",
            id="suspend",
        ),
        pytest.param(
            "suspend-remove-id",
            "suspend_and_remove_content",
            "suspend_and_remove_content",
            "author",
            "removed",
            "suspended_and_removed",
            id="suspend_and_remove",
        ),
    ],
)
def test_coop_action_calls_the_service_and_marks_the_job(
    action_id, choice, service_action, target, status, result
):
    client = client_with(
        stream={"m1": "hello"},
        token="secret",
        actions=FakeActions(ok=True, result=result),
    )
    filed = client.post("/reports", json=message_body("m1"), headers=auth("secret"))
    assert filed.status_code == 200
    assert filed.json()["reporter_count"] == 1
    job_id = filed.json()["job_id"]
    response = post_coop(client, coop_body(action_id))
    assert response.status_code == 200
    assert response.json() == {"job_id": job_id, "status": status}
    assert len(client.actions.calls) == 1
    call = client.actions.calls[0]
    assert call.action == service_action
    assert call.subject_id == target
    assert call.surface == ("message" if choice == "remove" else None)
    assert call.actor == "mod@example.com"
    assert call.caller == "integrity"
    assert call.rule_id is None
    assert call.idempotency_key == f"{job_id}:{choice}"
    assert client.store.jobs[0].status == status
    decision = client.store.decisions[0]
    assert decision.action == choice
    assert decision.result == result
    assert decision.layer == "human"
    assert decision.actor == "mod@example.com"
    assert decision.subject == target
    assert decision.surface == "message"
    assert decision.rule_id is None


def test_coop_allow_without_actor_email_uses_system():
    client = client_with(stream={"m1": "hello"}, token="secret")
    filed = client.post("/reports", json=message_body("m1"), headers=auth("secret"))
    job_id = filed.json()["job_id"]
    response = post_coop(client, coop_body("allow-id", actor=None))
    assert response.status_code == 200
    assert response.json() == {"job_id": job_id, "status": "kept"}
    assert client.actions.calls == []
    assert client.store.jobs[0].status == "kept"
    decision = client.store.decisions[0]
    assert decision.action == "allow"
    assert decision.actor == "system"
    assert decision.result is None
    assert decision.layer == "human"
    assert decision.rule_id is None


def test_coop_bad_signature_is_401_and_calls_nothing():
    client = client_with(stream={"m1": "hello"}, token="secret")
    client.post("/reports", json=message_body("m1"), headers=auth("secret"))
    raw = json_dumps(coop_body("remove"))
    response = client.post(
        "/coop/actions",
        data=raw,
        headers={"Coop-Signature": base64.b64encode(b"not-the-signature").decode()},
    )
    assert response.status_code == 401
    assert client.actions.calls == []
    assert client.store.decisions == []
    assert client.store.jobs[0].status == "open"


def test_coop_missing_signature_is_401_and_calls_nothing():
    client = client_with(stream={"m1": "hello"}, token="secret")
    client.post("/reports", json=message_body("m1"), headers=auth("secret"))
    response = client.post("/coop/actions", data=json_dumps(coop_body("remove")))
    assert response.status_code == 401
    assert client.actions.calls == []
    assert client.store.jobs[0].status == "open"
    assert client.store.decisions == []


def test_coop_rejects_a_bad_signature_before_parsing():
    client = client_with(stream={"m1": "hello"}, token="secret")
    response = client.post(
        "/coop/actions",
        data=b"not-json",
        headers={"Coop-Signature": "@@@"},
    )
    assert response.status_code == 401
    assert client.actions.calls == []
    assert client.store.jobs == []


def test_coop_signed_invalid_json_is_400_and_calls_nothing():
    client = client_with(stream={}, token="secret")
    raw = b"not-json"
    response = client.post(
        "/coop/actions",
        data=raw,
        headers={"Coop-Signature": client.sign(raw)},
    )
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_callback"
    assert client.actions.calls == []


def test_coop_tampered_body_is_401_and_calls_nothing():
    client = client_with(stream={"m1": "hello"}, token="secret")
    client.post("/reports", json=message_body("m1"), headers=auth("secret"))
    raw = json_dumps(coop_body("remove"))
    signature = client.sign(raw)
    tampered = raw.replace(b'"remove"', b'"allow-id"', 1)
    response = client.post(
        "/coop/actions",
        data=tampered,
        headers={"Coop-Signature": signature},
    )
    assert response.status_code == 401
    assert client.actions.calls == []
    assert client.store.jobs[0].status == "open"
    assert client.store.decisions == []


def test_coop_report_token_does_not_authorize():
    client = client_with(stream={"m1": "hello"}, token="secret")
    client.post("/reports", json=message_body("m1"), headers=auth("secret"))
    response = client.post(
        "/coop/actions",
        data=json_dumps(coop_body("remove")),
        headers=auth("secret"),
    )
    assert response.status_code == 401
    assert client.actions.calls == []
    assert client.store.jobs[0].status == "open"


def test_coop_unknown_action_is_400_and_calls_nothing():
    client = client_with(stream={"m1": "hello"}, token="secret")
    client.post("/reports", json=message_body("m1"), headers=auth("secret"))
    response = post_coop(client, coop_body("nope"))
    assert response.status_code == 400
    assert response.json()["error"] == "unknown_action"
    assert client.actions.calls == []
    assert client.store.decisions == []
    assert client.store.jobs[0].status == "open"


def test_coop_without_an_open_job_is_404_and_calls_nothing():
    client = client_with(stream={"m1": "hello"}, token="secret")
    response = post_coop(client, coop_body("remove"))
    assert response.status_code == 404
    assert response.json()["error"] == "no_open_job"
    assert client.actions.calls == []
    assert client.store.decisions == []
    assert client.store.jobs == []


def test_coop_item_type_is_the_surface():
    client = client_with(stream={"m1": "hello"}, token="secret")
    client.post("/reports", json=message_body("m1"), headers=auth("secret"))
    response = post_coop(client, coop_body("remove", surface="person"))
    assert response.status_code == 404
    assert response.json()["error"] == "no_open_job"
    assert client.actions.calls == []
    assert client.store.jobs[0].status == "open"


def test_failed_remove_leaves_the_job_open():
    client = client_with(
        stream={"m1": "hello"},
        token="secret",
        actions=FakeActions(ok=False, result="deleted"),
    )
    filed = client.post("/reports", json=message_body("m1"), headers=auth("secret"))
    response = post_coop(client, coop_body("remove"))
    assert response.status_code == 502
    assert response.json()["status"] == "open"
    assert response.json()["job_id"] == filed.json()["job_id"]
    assert len(client.actions.calls) == 1
    assert client.actions.calls[0].action == "remove_content"
    assert client.store.jobs[0].status == "open"
    assert client.store.decisions == []


def test_coop_passes_the_first_rule_id():
    client = client_with(
        stream={"m1": "hello"},
        token="secret",
        actions=FakeActions(ok=True, result="deleted"),
    )
    filed = client.post("/reports", json=message_body("m1"), headers=auth("secret"))
    payload = coop_body("remove", actor=None)
    payload["rules"] = [
        {"id": "rule-7", "name": "Spam"},
        {"id": "rule-8", "name": "Other"},
    ]
    response = post_coop(client, payload)
    assert response.status_code == 200
    assert client.actions.calls[0].rule_id == "rule-7"
    assert client.actions.calls[0].actor == "system"
    assert client.store.decisions[0].rule_id == "rule-7"
    assert client.store.jobs[0].id == filed.json()["job_id"]
    assert client.store.jobs[0].status == "removed"


def test_person_remove_is_400_and_calls_nothing():
    client = client_with(stream={}, token="secret")
    filed = client.post(
        "/reports",
        json={
            "reporter_id": "reporter",
            "surface": "person",
            "subject_id": "p1",
            "snapshot": {"name": "Ada"},
        },
        headers=auth("secret"),
    )
    assert filed.status_code == 200
    response = post_coop(client, coop_body("remove", subject_id="p1", surface="person"))
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_decision"
    assert client.actions.calls == []
    assert client.store.decisions == []
    assert client.store.jobs[0].status == "open"
