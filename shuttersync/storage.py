from __future__ import annotations

import hashlib
import mimetypes
import os
import shutil
import threading
import uuid
from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Iterable

from .metadata import IMAGE_MIME_TYPES, MEDIA_EXTENSIONS
from .models import MediaItem


class StorageAdapter(ABC):
    @abstractmethod
    def iter_media(self) -> Iterable[MediaItem]: ...

    @abstractmethod
    def materialize(self, item: MediaItem, temp_dir: Path) -> Path: ...

    @abstractmethod
    def store(
        self, source: Path, relative_path: PurePosixPath, mime_type: str | None,
        checksum: str | None = None,
    ) -> str: ...


class LocalStorage(StorageAdapter):
    def __init__(self, root: str):
        self.root = Path(root).expanduser().resolve()
        self._store_lock = threading.Lock()
        self._reserved_targets: set[Path] = set()

    def iter_media(self) -> Iterable[MediaItem]:
        if not self.root.is_dir():
            raise ValueError(f"Folder does not exist: {self.root}")
        for path in self.root.rglob("*"):
            relative = path.relative_to(self.root)
            # Ignore ShutterSync's internal folder only when it is inside the
            # chosen source. Network staging itself intentionally lives below
            # ~/.shuttersync, so checking the absolute path excludes every upload.
            if path.is_file() and path.suffix.lower() in MEDIA_EXTENSIONS and ".shuttersync" not in relative.parts:
                stat = path.stat()
                yield MediaItem(
                    id=str(path), name=path.name, size=stat.st_size,
                    modified_at=datetime.fromtimestamp(stat.st_mtime),
                    source_path=str(relative), local_path=path,
                    mime_type=IMAGE_MIME_TYPES.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0],
                )

    def materialize(self, item: MediaItem, temp_dir: Path) -> Path:
        if item.local_path is None:
            raise ValueError("Local media item is missing its file path")
        return item.local_path

    def store(
        self, source: Path, relative_path: PurePosixPath, mime_type: str | None,
        checksum: str | None = None,
    ) -> str:
        if not self.root.is_dir():
            raise OSError(f"Destination is unavailable: {self.root}")
        target = self.root.joinpath(*relative_path.parts)
        source_hash = checksum or hash_file(source)
        with self._store_lock:
            # A prior attempt may have completed the file before the catalog became
            # unavailable. Reuse it instead of creating a second physical copy.
            if target.is_file() and target.stat().st_size == source.stat().st_size:
                if hash_file(target) == source_hash:
                    return str(target)
            if target.exists() or target in self._reserved_targets:
                target = target.with_name(f"{target.stem}-{source_hash[:8]}{target.suffix}")
                if target.is_file() and target.stat().st_size == source.stat().st_size:
                    if hash_file(target) == source_hash:
                        return str(target)
            target.parent.mkdir(parents=True, exist_ok=True)
            self._reserved_targets.add(target)

        temporary = target.with_name(f".{target.name}.shuttersync-part-{uuid.uuid4().hex}")
        try:
            with source.open("rb") as input_stream, temporary.open("xb") as output_stream:
                shutil.copyfileobj(input_stream, output_stream, length=8 * 1024 * 1024)
                output_stream.flush()
                os.fsync(output_stream.fileno())
            if temporary.stat().st_size != source.stat().st_size or hash_file(temporary) != source_hash:
                raise OSError(f"Checksum verification failed while copying {source.name}")
            shutil.copystat(source, temporary)
            os.replace(temporary, target)
            return str(target)
        finally:
            with self._store_lock:
                self._reserved_targets.discard(target)
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def hash_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.md5()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()
