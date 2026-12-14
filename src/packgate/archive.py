"""Bounded, read-only inventory of the regular files in a package."""

from __future__ import annotations

import gzip
import hashlib
import io
import re
import stat
import tarfile
import unicodedata
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol

CHUNK = 128 * 1024
MAX_SOURCE = 256 * 1024**2
MAX_FILE = 128 * 1024**2
MAX_TOTAL = 512 * 1024**2
MAX_TAR_STREAM = MAX_TOTAL + 32 * 1024**2
MAX_MEMBERS = 20_000
MAX_PATH = 1024
MAX_STRIP_COMPONENTS = 32
DRIVE_PREFIX = re.compile(r"^[a-zA-Z]:")


class ArtifactError(ValueError):
    """The supplied artifact cannot safely be inventoried."""


class Reader(Protocol):
    def read(self, size: int, /) -> bytes: ...


class _BoundedTarStream(io.RawIOBase):
    def __init__(self, stream: Reader) -> None:
        super().__init__()
        self.stream = stream
        self.remaining = MAX_TAR_STREAM

    def read(self, size: int = -1) -> bytes:
        if size < 0 or size > self.remaining:
            raise ArtifactError("tar expansion exceeds the stream limit")
        data = self.stream.read(size)
        self.remaining -= len(data)
        return data


@dataclass(frozen=True, slots=True)
class Entry:
    size: int
    sha256: str


def normalize_member(name: str, *, directory: bool = False) -> str:
    # GNU tar commonly prefixes './'; remove those markers only.
    while name.startswith("./"):
        name = name[2:]
    if directory and name in ("", "."):
        return ""
    if directory:
        name = name.rstrip("/")
    if (
        not name
        or len(name) > MAX_PATH
        or name.startswith("/")
        or DRIVE_PREFIX.match(name)
        or "\\" in name
        or any(part in {"", ".", ".."} for part in name.split("/"))
        or any(unicodedata.category(ch) in {"Cc", "Cf", "Cs"} for ch in name)
    ):
        raise ArtifactError(f"invalid archive path: {name!r}")
    return name


class _Inventory:
    def __init__(self, strip_components: int) -> None:
        self.strip_components = strip_components
        self.entries: dict[str, Entry] = {}
        self.members = self.total = 0
        self.seen: set[str] = set()

    def member(self, name: str, *, directory: bool) -> str | None:
        self.members += 1
        if self.members > MAX_MEMBERS:
            raise ArtifactError(f"archive exceeds {MAX_MEMBERS} members")
        path = normalize_member(name, directory=directory)
        if not path:
            return None
        if path in self.seen:
            raise ArtifactError(f"duplicate archive path: {path!r}")
        self.seen.add(path)
        if directory:
            return None
        parts = path.split("/")
        if len(parts) <= self.strip_components:
            raise ArtifactError(f"cannot strip {self.strip_components} components from {path!r}")
        path = "/".join(parts[self.strip_components :])
        if path in self.entries:
            raise ArtifactError(f"duplicate archive path after stripping: {path!r}")
        return path

    def add(self, path: str, size: int, stream: Reader) -> None:
        if size < 0 or size > MAX_FILE:
            raise ArtifactError(f"member exceeds file size limit or is invalid: {path!r}")
        if self.total + size > MAX_TOTAL:
            raise ArtifactError("members exceed the total expanded file limit")
        digest = hashlib.sha256()
        remaining = size
        while remaining:
            block = stream.read(min(CHUNK, remaining))
            if not block or len(block) > remaining:
                raise ArtifactError(f"member length does not match the archive header: {path!r}")
            digest.update(block)
            remaining -= len(block)
        if stream.read(1):
            raise ArtifactError(f"member exceeds its declared size: {path!r}")
        self.total += size
        self.entries[path] = Entry(size, digest.hexdigest())

    def finish(self) -> dict[str, Entry]:
        for path in self.entries:
            parent, _, _ = path.rpartition("/")
            while parent:
                if parent in self.entries:
                    raise ArtifactError(f"file is also a parent directory: {parent!r}")
                parent, _, _ = parent.rpartition("/")
        return self.entries


def _zip_inventory(raw: BinaryIO, inventory: _Inventory) -> None:
    with zipfile.ZipFile(raw) as archive:
        if len(archive.infolist()) > MAX_MEMBERS:
            raise ArtifactError(f"archive exceeds {MAX_MEMBERS} members")
        for member in archive.infolist():
            directory = member.is_dir()
            path = inventory.member(member.orig_filename, directory=directory)
            if member.flag_bits & 1:
                raise ArtifactError(f"encrypted member: {member.orig_filename!r}")
            mode = stat.S_IFMT(member.external_attr >> 16) if member.create_system == 3 else 0
            if mode not in (0, stat.S_IFDIR if directory else stat.S_IFREG):
                raise ArtifactError(f"non-regular member: {member.orig_filename!r}")
            if path is not None:
                with archive.open(member) as stream:
                    inventory.add(path, member.file_size, stream)


def _tar_inventory(raw: Reader, inventory: _Inventory) -> None:
    bounded = _BoundedTarStream(raw)
    # Consume sequentially; the decompressor is also bounded for metadata and padding.
    with tarfile.open(fileobj=bounded, mode="r|", errorlevel=2) as archive:
        for member in archive:
            path = inventory.member(member.name, directory=member.isdir())
            if not member.isdir() and (not member.isreg() or member.issparse()):
                raise ArtifactError(f"non-regular or sparse member: {member.name!r}")
            if path is not None:
                stream = archive.extractfile(member)
                if stream is None:
                    raise ArtifactError(f"unreadable member: {member.name!r}")
                with stream:
                    inventory.add(path, member.size, stream)
    # Force gzip integrity checks on the trailing data as well as member streams.
    while bounded.read(min(CHUNK, bounded.remaining)):
        if not bounded.remaining:
            raise ArtifactError("tar expansion exceeds the stream limit")


def inventory(path: Path, *, strip_components: int = 0) -> dict[str, Entry]:
    """Return file paths and byte-based fingerprints, ignoring container metadata."""
    if not 0 <= strip_components <= MAX_STRIP_COMPONENTS:
        raise ArtifactError(f"strip-components must be between 0 and {MAX_STRIP_COMPONENTS}")
    try:
        if not path.is_file():
            raise ArtifactError("artifact must be a local regular file")
        if path.stat().st_size > MAX_SOURCE:
            raise ArtifactError("artifact exceeds the source size limit")
        name = path.name.lower()
        result = _Inventory(strip_components)
        with path.open("rb") as stream:
            if name.endswith((".zip", ".whl", ".jar")):
                _zip_inventory(stream, result)
            elif name.endswith((".tar.gz", ".tgz", ".tar")):
                if name.endswith(".tar"):
                    _tar_inventory(stream, result)
                else:
                    with gzip.GzipFile(fileobj=stream, mode="rb") as decompressed:
                        _tar_inventory(decompressed, result)
            else:
                raise ArtifactError("expected .zip, .whl, .jar, .tgz, .tar.gz, or .tar")
        return result.finish()
    except ArtifactError as exc:
        raise ArtifactError(f"{path.name!r}: {exc}") from exc
    except (
        OSError,
        EOFError,
        tarfile.TarError,
        zipfile.BadZipFile,
        UnicodeError,
        RuntimeError,
        NotImplementedError,
        zlib.error,
    ) as exc:
        raise ArtifactError(f"{path.name!r}: unreadable or unsupported archive ({exc})") from exc
