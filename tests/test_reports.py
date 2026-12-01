from dataclasses import replace

import pytest

from integrity.reports import (
    ColonInEntityId,
    Job,
    MissingMessage,
    ReportRequest,
    file_report,
)


def message_report(
    subject_id: str,
    reporter: str = "reporter",
    *,
    author_id: str | None = "author",
    note: str | None = None,
    snapshot_name: str | None = None,
    snapshot_text: str | None = None,
) -> ReportRequest:
    return ReportRequest(
        reporter_id=reporter,
        surface="message",
        subject_id=subject_id,
        author_id=author_id,
        note=note,
        snapshot_name=snapshot_name,
        snapshot_text=snapshot_text,
    )


def person_report(
    subject_id: str,
    *,
    reporter: str = "reporter",
    author_id: str | None = None,
    snapshot_name: str | None = None,
    snapshot_text: str | None = None,
) -> ReportRequest:
    return ReportRequest(
        reporter_id=reporter,
        surface="person",
        subject_id=subject_id,
        author_id=author_id,
        note=None,
        snapshot_name=snapshot_name,
        snapshot_text=snapshot_text,
    )


def club_report(
    subject_id: str,
    *,
    reporter: str = "reporter",
    author_id: str | None = "author",
    snapshot_name: str | None = None,
    snapshot_text: str | None = None,
) -> ReportRequest:
    return ReportRequest(
        reporter_id=reporter,
        surface="club",
        subject_id=subject_id,
        author_id=author_id,
        note=None,
        snapshot_name=snapshot_name,
        snapshot_text=snapshot_text,
    )


class FakeStream:
    def __init__(self, texts: dict[str, str]) -> None:
        self.texts = texts
        self.calls: list[str] = []

    def get_message_text(self, message_id: str) -> str | None:
        self.calls.append(message_id)
        return self.texts.get(message_id)


class MemoryJobs:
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

    def mark(self, job_id: str, status: str) -> None:
        for index, existing in enumerate(self.jobs):
            if existing.id == job_id:
                self.jobs[index] = replace(existing, status=status)
                return
        raise KeyError(job_id)


def test_missing_stream_message_files_nothing():
    store = MemoryJobs()
    stream = FakeStream(texts={})
    with pytest.raises(MissingMessage):
        file_report(store, stream, message_report("m1"))
    assert store.jobs == []


def test_second_reporter_increments_and_same_reporter_does_not():
    store = MemoryJobs()
    stream = FakeStream(texts={"m1": "hello"})
    first = file_report(store, stream, message_report("m1", reporter="a"))
    second = file_report(store, stream, message_report("m1", reporter="b"))
    again = file_report(store, stream, message_report("m1", reporter="a"))
    assert second.id == first.id == again.id
    assert second.reporter_ids == ("a", "b")
    assert again.reporter_ids == ("a", "b")
    assert second.snapshot_text == "hello"
    assert store.jobs == [second]


def test_colon_in_subject_id_is_rejected():
    with pytest.raises(ColonInEntityId):
        file_report(MemoryJobs(), FakeStream(texts={}), message_report("bad:id"))


def test_colon_is_rejected_before_read_or_write():
    store = MemoryJobs()
    stream = FakeStream(texts={"bad:id": "present"})
    with pytest.raises(ColonInEntityId):
        file_report(store, stream, message_report("bad:id"))
    assert store.jobs == []
    assert stream.calls == []


def test_decided_job_opens_a_new_job():
    store = MemoryJobs()
    stream = FakeStream(texts={"m1": "hello"})
    first = file_report(store, stream, message_report("m1"))
    store.mark(first.id, "kept")
    second = file_report(store, stream, message_report("m1", reporter="b"))
    assert second.id != first.id
    assert second.status == "open"
    assert second.reporter_ids == ("b",)
    assert second.snapshot_text == "hello"
    assert [job.status for job in store.jobs] == ["kept", "open"]
    assert store.jobs[1] == second


def test_removed_job_opens_a_new_job():
    store = MemoryJobs()
    stream = FakeStream(texts={"m1": "hello"})
    first = file_report(store, stream, message_report("m1"))
    store.mark(first.id, "removed")
    second = file_report(store, stream, message_report("m1", reporter="b"))
    assert second.id != first.id
    assert second.status == "open"
    assert second.reporter_ids == ("b",)


def test_person_without_snapshot_name_stores_nothing():
    store = MemoryJobs()
    stream = FakeStream(texts={})
    with pytest.raises(ValueError, match="snapshot_name"):
        file_report(store, stream, person_report("p1"))
    assert store.jobs == []
    assert stream.calls == []


def test_club_without_snapshot_name_stores_nothing():
    store = MemoryJobs()
    stream = FakeStream(texts={})
    with pytest.raises(ValueError, match="snapshot_name"):
        file_report(store, stream, club_report("c1", snapshot_text="about"))
    assert store.jobs == []
    assert stream.calls == []


def test_message_without_author_stores_nothing():
    store = MemoryJobs()
    stream = FakeStream(texts={"m1": "hello"})
    with pytest.raises(ValueError, match="author_id"):
        file_report(store, stream, message_report("m1", author_id=None))
    assert store.jobs == []
    assert stream.calls == []


def test_club_without_author_stores_nothing():
    store = MemoryJobs()
    stream = FakeStream(texts={})
    with pytest.raises(ValueError, match="author_id"):
        file_report(
            store,
            stream,
            club_report("c1", author_id=None, snapshot_name="Owls"),
        )
    assert store.jobs == []
    assert stream.calls == []


def test_message_snapshot_is_stream_text_not_caller_text():
    store = MemoryJobs()
    stream = FakeStream(texts={"m1": "from-stream"})
    job = file_report(
        store,
        stream,
        message_report(
            "m1",
            reporter="a",
            author_id="author-1",
            note="spam",
            snapshot_name="caller-name",
            snapshot_text="from-caller",
        ),
    )
    assert job.surface == "message"
    assert job.subject_id == "m1"
    assert job.author_id == "author-1"
    assert job.status == "open"
    assert job.reporter_ids == ("a",)
    assert job.snapshot_text == "from-stream"
    assert job.coop_report_id is None
    assert stream.calls == ["m1"]


def test_person_snapshot_is_name():
    store = MemoryJobs()
    stream = FakeStream(texts={})
    job = file_report(
        store,
        stream,
        person_report(
            "p1",
            reporter="a",
            snapshot_name="Ada",
            snapshot_text="ignored",
        ),
    )
    assert job.surface == "person"
    assert job.subject_id == "p1"
    assert job.author_id is None
    assert job.status == "open"
    assert job.reporter_ids == ("a",)
    assert job.snapshot_text == "Ada"
    assert job.coop_report_id is None
    assert stream.calls == []
    assert store.jobs == [job]


def test_club_snapshot_joins_name_and_text():
    store = MemoryJobs()
    stream = FakeStream(texts={})
    job = file_report(
        store,
        stream,
        club_report(
            "c1",
            reporter="a",
            author_id="author-1",
            snapshot_name="Night Owls",
            snapshot_text="We meet Tuesdays",
        ),
    )
    assert job.surface == "club"
    assert job.subject_id == "c1"
    assert job.author_id == "author-1"
    assert job.status == "open"
    assert job.reporter_ids == ("a",)
    assert job.snapshot_text == "Night Owls\nWe meet Tuesdays"
    assert job.coop_report_id is None
    assert stream.calls == []
    assert store.jobs == [job]


def test_unknown_surface_stores_nothing():
    store = MemoryJobs()
    request = ReportRequest(
        reporter_id="a",
        surface="post",
        subject_id="p1",
        author_id=None,
        note=None,
        snapshot_name=None,
        snapshot_text=None,
    )
    with pytest.raises(ValueError, match="surface"):
        file_report(store, FakeStream(texts={}), request)
    assert store.jobs == []


def test_open_job_is_keyed_by_surface_and_subject():
    store = MemoryJobs()
    stream = FakeStream(texts={"m1": "hello", "m2": "other"})
    message = file_report(store, stream, message_report("m1", reporter="a"))
    person = file_report(
        store,
        stream,
        person_report("m1", reporter="b", snapshot_name="Ada"),
    )
    other_message = file_report(store, stream, message_report("m2", reporter="c"))
    assert message.id != person.id
    assert message.id != other_message.id
    assert person.snapshot_text == "Ada"
    assert other_message.snapshot_text == "other"
    assert len(store.jobs) == 3
