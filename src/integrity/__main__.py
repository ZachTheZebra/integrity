"""Run the report bridge. Stream credentials on this process are for reads."""

import json
import os
import urllib.error
import urllib.request
from dataclasses import replace
from wsgiref.simple_server import make_server

from integrity.coop_client import UrllibCoop
from integrity.decisions import ActionCall, ActionResult
from integrity.http_app import create_app
from integrity.reports import Job
from integrity.stream_api import message_text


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

    def mark(self, job_id: str, status: str) -> None:
        for index, existing in enumerate(self.jobs):
            if existing.id == job_id:
                self.jobs[index] = replace(existing, status=status)
                return
        raise KeyError(job_id)

    def save_decision(self, decision) -> None:
        self.decisions.append(decision)


class ReadOnlyStream:
    def get_message_text(self, message_id: str) -> str | None:
        return message_text(message_id)


class ActionService:
    def apply(self, call: ActionCall) -> ActionResult:
        url = _actions_url()
        if not url:
            return ActionResult(ok=False, result=None)
        body = {
            "action": call.action,
            "subject_id": call.subject_id,
            "actor": call.actor,
            "caller": call.caller,
            "idempotency_key": call.idempotency_key,
            "rule_id": call.rule_id,
        }
        if call.surface is not None:
            body["surface"] = call.surface
        request = urllib.request.Request(
            url,
            data=json.dumps(body).encode(),
            headers={
                "Authorization": f"Bearer {os.environ.get('ACTION_SERVICE_TOKEN', '')}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = json.loads(response.read().decode() or "null")
        except (urllib.error.URLError, json.JSONDecodeError, TimeoutError):
            return ActionResult(ok=False, result=None)
        result = payload.get("result") if isinstance(payload, dict) else None
        if not isinstance(result, str) or result == "":
            result = None
        return ActionResult(ok=True, result=result)


class Deps:
    def __init__(self) -> None:
        self.store = MemoryStore()
        self.stream = ReadOnlyStream()
        self.actions = ActionService()
        self.coop = UrllibCoop(os.environ.get("COOP_BASE_URL", "http://server:8080"))


def _actions_url() -> str:
    base = os.environ.get("ACTION_SERVICE_URL", "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/actions"):
        return base
    return base + "/actions"


def main() -> None:
    app = create_app(Deps())
    port = int(os.environ.get("PORT", "8000"))
    with make_server("0.0.0.0", port, app) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
