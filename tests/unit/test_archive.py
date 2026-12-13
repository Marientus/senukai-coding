from __future__ import annotations

import gzip
import hashlib
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO, Self

import pytest

import bqscraper.archive as archive
from bqscraper.archive import (
    ArchiveIntegrityError,
    archive_body,
    garbage_collect,
    read_archived_body,
)


def test_archive_is_content_addressed_compressed_and_idempotent(tmp_path: Path) -> None:
    body = b"<html>fixture archive</html>"

    first = archive_body(tmp_path, body)
    second = archive_body(tmp_path, body)

    assert first == second
    assert first.sha256 == hashlib.sha256(body).hexdigest()
    assert first.object_ref == f"sha256/{first.sha256[:2]}/{first.sha256}.html.gz"
    assert first.body_size == len(body)
    assert gzip.decompress((tmp_path / first.object_ref).read_bytes()) == body
    assert first.compressed_size == (tmp_path / first.object_ref).stat().st_size


def test_partial_archive_write_never_publishes_an_object(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = b"partially written response body"
    digest = hashlib.sha256(body).hexdigest()

    class FailingGzipWriter:
        def __init__(self, *, fileobj: BinaryIO, **kwargs: Any) -> None:
            self.fileobj = fileobj

        def __enter__(self) -> Self:
            return self

        def __exit__(
            self,
            exc_type: object,
            exc_value: object,
            traceback: object,
        ) -> bool:
            return False

        def write(self, data: bytes) -> None:
            self.fileobj.write(b"partial")
            raise OSError("simulated interrupted compression")

    monkeypatch.setattr(archive.gzip, "GzipFile", FailingGzipWriter)

    with pytest.raises(OSError, match="interrupted"):
        archive_body(tmp_path, body)

    object_path = tmp_path / "sha256" / digest[:2] / f"{digest}.html.gz"
    assert not object_path.exists()
    assert list(tmp_path.rglob("*.tmp")) == []


def test_corrupt_existing_object_is_reported(tmp_path: Path) -> None:
    body = b"archived response"
    saved = archive_body(tmp_path, body)
    (tmp_path / saved.object_ref).write_bytes(gzip.compress(b"different body", mtime=0))

    with pytest.raises(ArchiveIntegrityError):
        archive_body(tmp_path, body)


def test_archived_body_reader_checks_content_and_rejects_invalid_references(
    tmp_path: Path,
) -> None:
    body = b"captured response body"
    saved = archive_body(tmp_path, body)

    assert read_archived_body(tmp_path, saved.object_ref) == body
    with pytest.raises(ArchiveIntegrityError, match="invalid archive object reference"):
        read_archived_body(tmp_path, "../secret.html.gz")

    (tmp_path / saved.object_ref).write_bytes(gzip.compress(b"tampered", mtime=0))
    with pytest.raises(ArchiveIntegrityError, match="checksum mismatch"):
        read_archived_body(tmp_path, saved.object_ref)


def test_garbage_collection_keeps_referenced_and_recent_objects(tmp_path: Path) -> None:
    referenced = archive_body(tmp_path, b"still referenced")
    orphaned = archive_body(tmp_path, b"orphaned old object")
    recent = archive_body(tmp_path, b"recent orphan")
    old_time = (datetime.now(UTC) - timedelta(days=30)).timestamp()
    os.utime(tmp_path / orphaned.object_ref, (old_time, old_time))
    stale_temp = tmp_path / orphaned.object_ref.split("/")[0] / orphaned.sha256[:2] / ".crash.tmp"
    stale_temp.write_bytes(b"partial")
    os.utime(stale_temp, (old_time, old_time))

    result = garbage_collect(
        tmp_path,
        referenced_objects=(referenced.object_ref,),
        minimum_age=timedelta(days=14),
    )

    assert not (tmp_path / orphaned.object_ref).exists()
    assert (tmp_path / referenced.object_ref).exists()
    assert (tmp_path / recent.object_ref).exists()
    assert not stale_temp.exists()
    assert result.deleted_objects == (orphaned.object_ref,)
    assert result.deleted_temporary_files == (stale_temp.relative_to(tmp_path).as_posix(),)
