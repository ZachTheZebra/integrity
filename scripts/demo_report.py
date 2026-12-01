#!/usr/bin/env python3
"""Create one Stream message, file it with the bridge, and print the job id."""

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from integrity.stream_api import call  # noqa: E402


def main() -> None:
    message_id = create_message()
    job_id = file_report(message_id)
    print(job_id)


def create_message() -> str:
    channel_type = os.environ.get("STREAM_CHANNEL_TYPE", "club")
    channel_id = _required("STREAM_CHANNEL_ID")
    author_id = _required("STREAM_AUTHOR_ID")
    path = (
        f"channels/{urllib.parse.quote(channel_type, safe='')}"
        f"/{urllib.parse.quote(channel_id, safe='')}"
    )
    call(
        "POST",
        f"{path}/query",
        {
            "data": {"created_by": {"id": author_id}},
            "watch": False,
            "state": False,
            "presence": False,
        },
    )
    created = call(
        "POST",
        f"{path}/message",
        {"message": {"text": "Integrity demo report", "user": {"id": author_id}}},
    )
    message = created.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("id"), str) or message["id"] == "":
        raise RuntimeError("stream did not return a message id")
    return message["id"]


def file_report(message_id: str) -> str:
    base = os.environ.get("INTEGRITY_URL", "http://127.0.0.1:8000").rstrip("/")
    body = {
        "reporter_id": os.environ.get("STREAM_REPORTER_ID", "demo-reporter"),
        "surface": "message",
        "subject_id": message_id,
        "author_id": _required("STREAM_AUTHOR_ID"),
        "note": os.environ.get("STREAM_REPORT_NOTE", "demo"),
    }
    request = urllib.request.Request(
        f"{base}/reports",
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {_required('INTEGRITY_REPORT_TOKEN')}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode())
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")
        raise SystemExit(f"report failed: {error.code} {detail}") from error
    job_id = payload.get("job_id") if isinstance(payload, dict) else None
    if not isinstance(job_id, str) or job_id == "":
        raise SystemExit("report response did not include job_id")
    return job_id


def _required(name: str) -> str:
    value = os.environ.get(name, "")
    if value == "":
        raise SystemExit(f"{name} is required")
    return value


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")
        raise SystemExit(f"stream failed: {error.code} {detail}") from error
