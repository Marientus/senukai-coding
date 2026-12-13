"""Content-addressed, atomic storage for compressed response bodies."""

from __future__ import annotations

import gzip
import hashlib
import os
import re
import tempfile
import zlib
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path


class ArchiveIntegrityError(RuntimeError):
    """An existing content-addressed object does not match its expected checksum."""


@dataclass(frozen=True)
class ArchiveObject:
    sha256: str
    object_ref: str
    body_size: int
    compressed_size: int


@dataclass(frozen=True)
class GarbageCollectionResult:
    deleted_objects: tuple[str, ...]
    deleted_temporary_files: tuple[str, ...]


_OBJECT_REF = re.compile(r"sha256/([0-9a-f]{2})/([0-9a-f]{64})\.html\.gz\Z")


def archive_body(root: Path, body: bytes) -> ArchiveObject:
    """Durably write a gzip body under its SHA-256 reference before returning."""
    digest = hashlib.sha256(body).hexdigest()
    object_ref = f"sha256/{digest[:2]}/{digest}.html.gz"
    object_path = root / Path(object_ref)
    object_path.parent.mkdir(parents=True, exist_ok=True)

    if object_path.exists():
        _verify_existing(object_path, digest)
        return _archive_object(object_path, object_ref, digest, len(body))

    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{digest}.",
        suffix=".tmp",
        dir=object_path.parent,
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as raw_file:
            with gzip.GzipFile(filename="", fileobj=raw_file, mode="wb", mtime=0) as compressed:
                compressed.write(body)
            raw_file.flush()
            os.fsync(raw_file.fileno())

        if object_path.exists():
            temporary_path.unlink()
            _verify_existing(object_path, digest)
        else:
            os.replace(temporary_path, object_path)
            _fsync_directory(object_path.parent)
    finally:
        temporary_path.unlink(missing_ok=True)

    return _archive_object(object_path, object_ref, digest, len(body))


def read_archived_body(root: Path, object_ref: str) -> bytes:
    """Read and checksum a content-addressed gzip body without following symlinks."""
    match = _OBJECT_REF.fullmatch(object_ref)
    if match is None or match.group(1) != match.group(2)[:2]:
        raise ArchiveIntegrityError("invalid archive object reference")
    root_path = root.resolve()
    object_path = root_path.joinpath(*Path(object_ref).parts)
    relative_parts = Path(object_ref).parts
    current = root_path
    for part in relative_parts:
        current = current / part
        if current.is_symlink():
            raise ArchiveIntegrityError("archive object path contains a symlink")
    try:
        resolved = object_path.resolve(strict=True)
    except OSError as exc:
        raise ArchiveIntegrityError("archive object does not exist") from exc
    if not resolved.is_relative_to(root_path) or not resolved.is_file():
        raise ArchiveIntegrityError("archive object path is outside the archive root")
    try:
        with gzip.open(resolved, "rb") as body_file:
            body = body_file.read()
    except (OSError, EOFError, zlib.error) as exc:
        raise ArchiveIntegrityError("could not read archive object") from exc
    if hashlib.sha256(body).hexdigest() != match.group(2):
        raise ArchiveIntegrityError("archive object checksum mismatch")
    return body


def garbage_collect(
    root: Path,
    *,
    referenced_objects: Iterable[str],
    minimum_age: timedelta = timedelta(days=14),
) -> GarbageCollectionResult:
    """Delete old unreferenced objects and stale temporary files."""
    if minimum_age < timedelta(0):
        raise ValueError("minimum_age cannot be negative")

    archive_root = root / "sha256"
    if not archive_root.exists():
        return GarbageCollectionResult((), ())

    references = set(referenced_objects)
    cutoff = datetime.now(UTC) - minimum_age
    deleted_objects: list[str] = []
    deleted_temporary_files: list[str] = []

    for path in archive_root.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        object_ref = path.relative_to(root).as_posix()
        modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        if modified_at >= cutoff:
            continue
        if path.name.endswith(".tmp"):
            path.unlink()
            deleted_temporary_files.append(object_ref)
        elif path.name.endswith(".html.gz") and object_ref not in references:
            path.unlink()
            deleted_objects.append(object_ref)

    return GarbageCollectionResult(
        deleted_objects=tuple(sorted(deleted_objects)),
        deleted_temporary_files=tuple(sorted(deleted_temporary_files)),
    )


def _archive_object(
    path: Path,
    object_ref: str,
    digest: str,
    body_size: int,
) -> ArchiveObject:
    return ArchiveObject(
        sha256=digest,
        object_ref=object_ref,
        body_size=body_size,
        compressed_size=path.stat().st_size,
    )


def _verify_existing(path: Path, expected_digest: str) -> None:
    digest = hashlib.sha256()
    try:
        with gzip.open(path, "rb") as body_file:
            while chunk := body_file.read(1024 * 1024):
                digest.update(chunk)
    except (OSError, EOFError, zlib.error) as exc:
        raise ArchiveIntegrityError(f"could not validate archive object: {path}") from exc
    if digest.hexdigest() != expected_digest:
        raise ArchiveIntegrityError(f"archive object checksum mismatch: {path}")


def _fsync_directory(directory: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
