import json as jsonlib
import os
import urllib.request
from datetime import datetime, timezone
from typing import Protocol

from integrity.reports import Job

DEFAULT_TIMEOUT = 30


class CoopTransport(Protocol):
    def post(self, path: str, json: dict, headers: dict[str, str]) -> dict:
        """POST one JSON body and return the decoded response."""
        ...


class UrllibCoop:
    def __init__(self, base_url: str, timeout: float = DEFAULT_TIMEOUT) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def post(self, path: str, json: dict, headers: dict[str, str]) -> dict:
        raw = json_dumps(json).encode()
        request = urllib.request.Request(
            self.base_url + path,
            data=raw,
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            return jsonlib.loads(response.read().decode())


def submit_report(job: Job, client: CoopTransport | None = None) -> str:
    body = report_body(job)
    headers = {
        "X-API-KEY": os.environ.get("COOP_API_KEY", ""),
        "Content-Type": "application/json",
    }
    if client is None:
        client = UrllibCoop(os.environ.get("COOP_BASE_URL", "http://localhost:8080"))
    payload = client.post("/api/v1/report", json=body, headers=headers)
    report_id = payload["reportId"]
    if not isinstance(report_id, str) or report_id == "":
        raise ValueError("reportId")
    return report_id


def item_type_id(name: str) -> str:
    """Coop assigns the id. The env value is that id; the name is only the fallback."""
    env = {
        "message": "COOP_ITEM_TYPE_MESSAGE",
        "person": "COOP_ITEM_TYPE_PERSON",
        "club": "COOP_ITEM_TYPE_CLUB",
    }.get(name)
    if env is None:
        return name
    return os.environ.get(env) or name


def report_body(job: Job) -> dict:
    reporter_id = job.reporter_ids[0] if job.reporter_ids else "system"
    return {
        "reporter": {
            "kind": "user",
            "id": reporter_id,
            "typeId": item_type_id("person"),
        },
        "reportedAt": _now(),
        "reportedItem": {
            "id": job.subject_id,
            "typeId": item_type_id(job.surface),
            "data": {
                "text": job.snapshot_text,
                "authorId": job.author_id,
                "note": job.note,
                "reporterCount": len(job.reporter_ids),
            },
        },
    }


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def json_dumps(payload: dict) -> str:
    return jsonlib.dumps(payload)
