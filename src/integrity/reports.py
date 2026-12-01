from dataclasses import dataclass, replace
from typing import Literal, Protocol
from uuid import uuid4

Status = Literal["open", "kept", "removed"]


@dataclass(frozen=True)
class ReportRequest:
    reporter_id: str
    surface: str
    subject_id: str
    author_id: str | None
    note: str | None
    snapshot_name: str | None
    snapshot_text: str | None


@dataclass(frozen=True)
class Job:
    id: str
    surface: str
    subject_id: str
    author_id: str | None
    status: Status
    reporter_ids: tuple[str, ...]
    snapshot_text: str
    coop_report_id: str | None
    note: str | None = None
    behavior: str | None = None


class MissingMessage(Exception):
    pass


class ColonInEntityId(Exception):
    pass


class StreamReader(Protocol):
    def get_message_text(self, message_id: str) -> str | None:
        """Return the message text, or None if the message is gone."""
        ...


class JobStore(Protocol):
    def find_open(self, surface: str, subject_id: str) -> Job | None:
        """Return the open job for this surface and subject, if any."""
        ...

    def save(self, job: Job) -> None:
        """Insert a job, or replace the stored job with the same id."""
        ...


def file_report(store: JobStore, stream: StreamReader, request: ReportRequest) -> Job:
    if ":" in request.subject_id:
        raise ColonInEntityId(request.subject_id)
    snapshot = _snapshot_text(stream, request)
    existing = store.find_open(request.surface, request.subject_id)
    if existing is not None:
        if request.reporter_id in existing.reporter_ids:
            return existing
        updated = replace(
            existing,
            reporter_ids=(*existing.reporter_ids, request.reporter_id),
        )
        store.save(updated)
        return updated
    job = Job(
        id=str(uuid4()),
        surface=request.surface,
        subject_id=request.subject_id,
        author_id=request.author_id,
        status="open",
        reporter_ids=(request.reporter_id,),
        snapshot_text=snapshot,
        coop_report_id=None,
        note=request.note,
    )
    store.save(job)
    return job


def _snapshot_text(stream: StreamReader, request: ReportRequest) -> str:
    if request.surface == "message":
        if request.author_id is None:
            raise ValueError("message report requires author_id")
        text = stream.get_message_text(request.subject_id)
        if text is None:
            raise MissingMessage(request.subject_id)
        return text
    if request.surface == "person":
        if request.snapshot_name is None:
            raise ValueError("person report requires snapshot_name")
        return request.snapshot_name
    if request.surface == "club":
        if request.author_id is None:
            raise ValueError("club report requires author_id")
        if request.snapshot_name is None:
            raise ValueError("club report requires snapshot_name")
        body = request.snapshot_text if request.snapshot_text is not None else ""
        return f"{request.snapshot_name}\n{body}"
    raise ValueError(f"unknown surface: {request.surface}")
