import base64
import hmac
import json
import os
import urllib.error
from dataclasses import replace
from datetime import datetime, timezone

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.serialization import load_pem_public_key

from integrity.coop_client import submit_report
from integrity.decisions import apply_decision
from integrity.reports import (
    ColonInEntityId,
    MissingMessage,
    ReportRequest,
    file_report,
)
from integrity.velocity import (
    MemoryVelocity,
    VelocityEvent,
    accept_event,
    count_in_window,
    open_job_for_rule,
    record_distinct,
)


def create_app(deps):
    log = getattr(deps, "velocity", None)
    if log is None:
        log = MemoryVelocity()

    def app(environ, start_response):
        method = environ.get("REQUEST_METHOD", "")
        path = environ.get("PATH_INFO", "")
        if method != "POST":
            status, payload = _error("405 Method Not Allowed", "method_not_allowed")
        elif path == "/reports":
            status, payload = _handle_report(deps, log, environ)
        elif path == "/events":
            status, payload = _handle_event(deps, environ, log)
        elif path == "/coop/actions":
            status, payload = _handle_coop(deps, environ)
        else:
            status, payload = _error("404 Not Found", "not_found")
        return _send(start_response, status, payload)

    return app


def _handle_report(deps, log, environ):
    if not _bearer_ok(environ):
        return _error("401 Unauthorized", "unauthorized")
    try:
        request = _report_from_body(_raw_body(environ))
        _reject_flag_colon(request)
        prior = deps.store.find_open(request.surface, request.subject_id)
        job = file_report(deps.store, deps.stream, request)
    except MissingMessage:
        return _error("404 Not Found", "missing_message")
    except ColonInEntityId:
        return _error("400 Bad Request", "colon_in_entity_id")
    except ValueError:
        return _error("400 Bad Request", "invalid_report")
    try:
        job = _publish_report(deps, log, request, prior, job)
    except (urllib.error.URLError, TimeoutError, ValueError):
        # The job stays open with no Coop id. The next report of this subject
        # retries this one POST. 200 waits until that id is stored.
        return _error("502 Bad Gateway", "coop_unavailable")
    return "200 OK", {"job_id": job.id, "reporter_count": len(job.reporter_ids)}


def _publish_report(deps, log, request, prior, job):
    added = (
        prior is None
        or prior.id != job.id
        or request.reporter_id not in prior.reporter_ids
    )
    if added:
        target = request.author_id if request.author_id is not None else request.subject_id
        record_distinct(log, request.reporter_id, target, datetime.now(timezone.utc))
    coop = getattr(deps, "coop", None)
    if coop is not None and job.coop_report_id is None:
        report_id = submit_report(job, client=coop)
        job = replace(job, coop_report_id=report_id)
        deps.store.save(job)
    return job


def _reject_flag_colon(request: ReportRequest) -> None:
    target = request.author_id if request.author_id is not None else request.subject_id
    if ":" in request.reporter_id or ":" in target:
        raise ColonInEntityId(request.reporter_id if ":" in request.reporter_id else target)


def _handle_event(deps, environ, log):
    if not _bearer_ok(environ):
        return _error("401 Unauthorized", "unauthorized")
    try:
        payload = json.loads(_raw_body(environ) or b"null")
    except json.JSONDecodeError:
        return _error("400 Bad Request", "invalid_event")
    if not isinstance(payload, dict):
        return _error("400 Bad Request", "invalid_event")
    for field in ("event_id", "user_id", "behavior"):
        value = payload.get(field)
        if not isinstance(value, str) or value == "":
            return _error("400 Bad Request", "invalid_event")
    try:
        event = _event_from_payload(payload)
        accepted = accept_event(log, event)
    except ColonInEntityId:
        return _error("400 Bad Request", "colon_in_entity_id")
    except ValueError:
        return _error("400 Bad Request", "invalid_event")
    try:
        fired = open_job_for_rule(
            getattr(deps, "actions", None),
            behavior=event.behavior,
            count=count_in_window(log, event),
            store=deps.store,
            coop=getattr(deps, "coop", None),
            user_id=event.user_id,
            trusted=event.trusted,
        )
    except (urllib.error.URLError, TimeoutError, ValueError):
        return _error("502 Bad Gateway", "coop_unavailable")
    body = {"accepted": accepted}
    if fired.job is not None:
        body["job_id"] = fired.job.id
    return "200 OK", body


def _event_from_payload(payload: dict) -> VelocityEvent:
    source = payload.get("traffic_source", "human")
    if not isinstance(source, str):
        raise ValueError("traffic_source")
    source = source.lower()
    if source not in ("human", "api"):
        raise ValueError("traffic_source")
    return VelocityEvent(
        event_id=payload["event_id"],
        timestamp=_event_time(payload.get("timestamp")),
        user_id=payload["user_id"],
        behavior=payload["behavior"],
        ip=_optional_event_str(payload, "ip"),
        api_client_id=_optional_event_str(payload, "api_client_id"),
        traffic_source=source,
        distinct_target=_optional_event_str(payload, "distinct_target"),
        trusted=_trusted(payload),
    )


def _trusted(payload: dict) -> bool:
    if "trusted" not in payload or payload["trusted"] is None:
        return False
    value = payload["trusted"]
    if not isinstance(value, bool):
        raise ValueError("trusted")
    return value


def _event_time(value) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if not isinstance(value, str) or value == "":
        raise ValueError("timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _optional_event_str(payload: dict, key: str) -> str | None:
    if key not in payload or payload[key] is None:
        return None
    value = payload[key]
    if not isinstance(value, str):
        raise ValueError(key)
    return value


def _handle_coop(deps, environ):
    body = _raw_body(environ)
    if not _signature_ok(body, environ):
        return _error("401 Unauthorized", "unauthorized")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return _error("400 Bad Request", "invalid_callback")
    if not isinstance(payload, dict):
        return _error("400 Bad Request", "invalid_callback")
    action = payload.get("action")
    if not isinstance(action, dict) or not isinstance(action.get("id"), str):
        return _error("400 Bad Request", "invalid_callback")
    choice = _action_ids().get(action["id"])
    if choice is None:
        return _error("400 Bad Request", "unknown_action")
    item = payload.get("item")
    if not isinstance(item, dict):
        return _error("400 Bad Request", "invalid_callback")
    subject_id = item.get("id")
    surface = item.get("typeId")
    if not isinstance(subject_id, str) or not isinstance(surface, str):
        return _error("400 Bad Request", "invalid_callback")
    job = deps.store.find_open(surface, subject_id)
    if job is None:
        return _error("404 Not Found", "no_open_job")
    actor = payload.get("actorEmail")
    if not isinstance(actor, str) or actor == "":
        actor = "system"
    try:
        done = apply_decision(
            deps.store,
            deps.actions,
            job,
            choice,
            actor,
            _rule_id(payload),
        )
    except ValueError:
        return _error("400 Bad Request", "invalid_decision")
    # A failed action leaves the job open. 502 makes Coop retry the delivery.
    if done.status == "open":
        return "502 Bad Gateway", {"job_id": done.id, "status": done.status}
    return "200 OK", {"job_id": done.id, "status": done.status}


def _rule_id(payload: dict) -> str | None:
    rules = payload.get("rules")
    if not isinstance(rules, list) or not rules:
        return None
    first = rules[0]
    if not isinstance(first, dict):
        return None
    rule_id = first.get("id")
    if not isinstance(rule_id, str) or rule_id == "":
        return None
    return rule_id


def _action_ids() -> dict[str, str]:
    pairs = (
        ("COOP_ACTION_ALLOW", "allow"),
        ("COOP_ACTION_REMOVE", "remove"),
        ("COOP_ACTION_SUSPEND", "suspend"),
        ("COOP_ACTION_SUSPEND_REMOVE", "suspend_and_remove_content"),
    )
    found: dict[str, str] = {}
    for env_name, choice in pairs:
        value = os.environ.get(env_name)
        if value:
            found[value] = choice
    return found


def _report_from_body(body: bytes) -> ReportRequest:
    payload = json.loads(body or b"null")
    if not isinstance(payload, dict):
        raise ValueError("body")
    snapshot = payload.get("snapshot")
    if snapshot is None:
        snapshot = {}
    if not isinstance(snapshot, dict):
        raise ValueError("snapshot")
    return ReportRequest(
        reporter_id=_required_str(payload, "reporter_id"),
        surface=_required_str(payload, "surface"),
        subject_id=_required_str(payload, "subject_id"),
        author_id=_optional_str(payload.get("author_id"), "author_id"),
        note=_optional_str(payload.get("note"), "note"),
        snapshot_name=_optional_str(snapshot.get("name"), "name"),
        snapshot_text=_optional_str(snapshot.get("text"), "text"),
    )


def _required_str(payload: dict, key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or value == "":
        raise ValueError(key)
    return value


def _optional_str(value, key: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(key)
    return value


def _bearer_ok(environ) -> bool:
    expected = os.environ.get("INTEGRITY_REPORT_TOKEN", "")
    if not expected:
        return False
    header = environ.get("HTTP_AUTHORIZATION", "")
    prefix = "Bearer "
    if not header.startswith(prefix):
        return False
    return hmac.compare_digest(header[len(prefix) :], expected)


def _signature_ok(body: bytes, environ) -> bool:
    # Coop signs the raw body. Reject before any JSON parse.
    header = environ.get("HTTP_COOP_SIGNATURE", "").strip()
    pem = os.environ.get("COOP_WEBHOOK_PUBLIC_KEY", "")
    if not header or not pem:
        return False
    try:
        signature = base64.b64decode(header)
        key = load_pem_public_key(pem.encode())
        key.verify(signature, body, padding.PKCS1v15(), hashes.SHA256())
    except (InvalidSignature, ValueError, TypeError):
        return False
    return True


def _raw_body(environ) -> bytes:
    length = int(environ.get("CONTENT_LENGTH") or 0)
    if length <= 0:
        return b""
    return environ["wsgi.input"].read(length)


def _error(status: str, code: str):
    return status, {"error": code}


def _send(start_response, status: str, payload: dict):
    raw = json.dumps(payload).encode()
    start_response(
        status,
        [
            ("Content-Type", "application/json"),
            ("Content-Length", str(len(raw))),
        ],
    )
    return [raw]
