from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import uuid
import weakref
import zlib
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Callable


UPLOAD_PROFILE = "resumable-chunks-v3"
CHUNK_SIZE = 4 * 1024 * 1024
MAX_CHUNK_SIZE = CHUNK_SIZE
MAX_FILES_PER_SESSION = 10_000
MAX_PATH_LENGTH = 700
ACTIVE_SESSION_STATUSES = {"uploading", "queued", "assembling", "ready"}


def safe_relative_path(value: str) -> PurePosixPath:
    """Validate a browser-provided relative path before using it on the server."""
    normalized = value.replace("\\", "/")
    path = PurePosixPath(normalized)
    if (
        not normalized or len(normalized) > MAX_PATH_LENGTH or path.is_absolute()
        or not path.parts or ":" in path.parts[0]
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise ValueError(f"Invalid upload path: {value}")
    return path


class NetworkUploadStore:
    """Persistent chunk receipts and offset-addressed staging for device uploads."""

    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self._locks_guard = threading.Lock()
        # Weak lock caches cannot grow with abandoned sessions. A caller keeps
        # its lock alive for the duration of each critical section.
        self._locks: weakref.WeakValueDictionary[str, threading.RLock] = weakref.WeakValueDictionary()
        self._file_locks: weakref.WeakValueDictionary[tuple[str, str], threading.RLock] = weakref.WeakValueDictionary()
        self._create_lock = threading.RLock()
        self._received_guard = threading.Lock()
        self._received_cache: dict[str, dict[str, set[int]]] = {}

    def _lock(self, session_id: str) -> threading.RLock:
        with self._locks_guard:
            lock = self._locks.get(session_id)
            if lock is None:
                lock = threading.RLock()
                self._locks[session_id] = lock
            return lock

    def _file_lock(self, session_id: str, file_id: str) -> threading.RLock:
        key = (session_id, file_id)
        with self._locks_guard:
            lock = self._file_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._file_locks[key] = lock
            return lock

    def _session(self, session_id: str) -> Path:
        if len(session_id) != 32 or any(character not in "0123456789abcdef" for character in session_id):
            raise ValueError("Invalid upload session")
        return self.root / session_id

    def _manifest_path(self, session_id: str) -> Path:
        return self._session(session_id) / "manifest.json"

    def _save(self, session_id: str, manifest: dict[str, object]) -> None:
        path = self._manifest_path(session_id)
        temporary = path.with_suffix(f".tmp-{uuid.uuid4().hex}")
        temporary.write_text(json.dumps(manifest, separators=(",", ":")))
        os.replace(temporary, path)

    @staticmethod
    def _expected_chunk_size(item: dict[str, object], index: int) -> int:
        chunk_size = int(item["chunk_size"])
        return min(chunk_size, int(item["size"]) - index * chunk_size)

    @staticmethod
    def _read_receipt(path: Path, expected_size: int) -> dict[str, object] | None:
        try:
            receipt = json.loads(path.read_text())
            checksum = str(receipt["sha256"])
            size = int(receipt["size"])
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            return None
        if (
            size != expected_size or len(checksum) != 64
            or any(character not in "0123456789abcdef" for character in checksum.lower())
        ):
            return None
        return {"size": size, "sha256": checksum}

    def _scan_received(
        self, session_id: str, manifest: dict[str, object],
    ) -> dict[str, set[int]]:
        scanned: dict[str, set[int]] = {}
        parts_root = self._session(session_id) / "parts"
        for item in manifest["files"]:  # type: ignore[union-attr]
            file_id = str(item["id"])
            folder = parts_root / file_id
            received: set[int] = set()
            data_file = folder / "data.upload"
            assembled_file = self._session(session_id) / "files" / Path(
                *safe_relative_path(str(item["path"])).parts
            )
            if assembled_file.is_file() and assembled_file.stat().st_size == int(item["size"]):
                scanned[file_id] = set(range(int(item["chunks"])))
                continue
            if data_file.is_file() and data_file.stat().st_size == int(item["size"]):
                for path in folder.glob("*.part"):
                    try:
                        index = int(path.stem)
                    except ValueError:
                        continue
                    if (
                        0 <= index < int(item["chunks"])
                        and self._read_receipt(path, self._expected_chunk_size(item, index)) is not None
                    ):
                        received.add(index)
            scanned[file_id] = received
        return scanned

    def _received(self, session_id: str, manifest: dict[str, object]) -> dict[str, set[int]]:
        with self._received_guard:
            cached = self._received_cache.get(session_id)
            if cached is not None:
                return {file_id: set(indexes) for file_id, indexes in cached.items()}

        scanned = self._scan_received(session_id, manifest)
        with self._received_guard:
            cached = self._received_cache.get(session_id)
            if cached is None:
                self._received_cache[session_id] = scanned
                return {file_id: set(indexes) for file_id, indexes in scanned.items()}
            # A chunk may have completed while the cold scan was running.
            for file_id, indexes in scanned.items():
                cached.setdefault(file_id, set()).update(indexes)
            return {file_id: set(indexes) for file_id, indexes in cached.items()}

    def _mark_received(self, session_id: str, file_id: str, index: int) -> None:
        with self._received_guard:
            self._received_cache.setdefault(session_id, {}).setdefault(file_id, set()).add(index)

    def load(self, session_id: str, refresh_received: bool = True) -> dict[str, object]:
        try:
            manifest = json.loads(self._manifest_path(session_id).read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("Upload session was not found") from exc
        if manifest.get("status") == "ready":
            for item in manifest["files"]:
                item["received"] = list(range(int(item["chunks"])))
        elif refresh_received and manifest.get("status") in ACTIVE_SESSION_STATUSES:
            received = self._received(session_id, manifest)
            for item in manifest["files"]:
                item["received"] = sorted(received.get(str(item["id"]), set()))
        return manifest

    def create(self, files: list[dict[str, object]]) -> dict[str, object]:
        if not files:
            raise ValueError("Select at least one media file")
        if len(files) > MAX_FILES_PER_SESSION:
            raise ValueError(
                f"Selection exceeds the maximum of {MAX_FILES_PER_SESSION:,} files per upload session"
            )
        session_id = uuid.uuid4().hex
        session = self._session(session_id)
        seen_paths: set[str] = set()
        manifest_files: list[dict[str, object]] = []
        for source in files:
            relative = str(safe_relative_path(str(source["path"])))
            if relative in seen_paths:
                raise ValueError(f"The selection contains the same path twice: {relative}")
            seen_paths.add(relative)
            size = int(source["size"])
            if size <= 0:
                raise ValueError(f"Empty or invalid file: {relative} (size={size})")
            file_id = uuid.uuid4().hex
            chunks = (size + CHUNK_SIZE - 1) // CHUNK_SIZE
            manifest_files.append({
                "id": file_id,
                "path": relative,
                "size": size,
                "last_modified": int(source.get("last_modified") or 0),
                "mime_type": str(source.get("mime_type") or "application/octet-stream"),
                "chunk_size": CHUNK_SIZE,
                "chunks": chunks,
                "received": [],
            })
        (session / "parts").mkdir(parents=True)
        (session / "files").mkdir()
        now = datetime.now(timezone.utc).isoformat()
        manifest: dict[str, object] = {
            "id": session_id,
            "status": "uploading",
            "created_at": now,
            "updated_at": now,
            "upload_profile": UPLOAD_PROFILE,
            "chunk_size": CHUNK_SIZE,
            "files": manifest_files,
        }
        self._save(session_id, manifest)
        with self._received_guard:
            self._received_cache[session_id] = {
                str(item["id"]): set() for item in manifest_files
            }
        return manifest

    @staticmethod
    def _selection_matches(manifest: dict[str, object], files: list[dict[str, object]]) -> bool:
        if manifest.get("upload_profile") != UPLOAD_PROFILE:
            return False
        manifest_files = manifest.get("files")
        if not isinstance(manifest_files, list) or len(manifest_files) != len(files):
            return False

        def timestamps_compatible(remote: object, local: object) -> bool:
            remote_value = int(remote or 0)
            local_value = int(local or 0)
            return remote_value == 0 or local_value == 0 or remote_value == local_value

        return all(
            str(remote.get("path")) == str(safe_relative_path(str(local["path"])))
            and int(remote.get("size", -1)) == int(local["size"])
            and timestamps_compatible(remote.get("last_modified"), local.get("last_modified"))
            and int(remote.get("chunk_size") or 0) == CHUNK_SIZE
            for remote, local in zip(manifest_files, files)
        )

    def _find_matching_session(
        self, candidates: list[Path], files: list[dict[str, object]],
    ) -> tuple[str, dict[str, object]] | None:
        for candidate in candidates:
            try:
                manifest = self.load(candidate.name)
            except ValueError:
                continue
            if (
                manifest.get("status") in ACTIVE_SESSION_STATUSES
                and self._selection_matches(manifest, files)
            ):
                return candidate.name, manifest
        return None

    def create_or_resume(self, files: list[dict[str, object]]) -> dict[str, object]:
        """Rediscover an interrupted selection without serializing the disk scan."""
        try:
            candidates = sorted(
                (path for path in self.root.iterdir() if path.is_dir()),
                key=lambda path: path.stat().st_mtime,
                reverse=True,
            )[:50]
        except OSError:
            candidates = []
        scanned_ids = {path.name for path in candidates}
        matched = self._find_matching_session(candidates, files)

        with self._create_lock:
            if matched is not None:
                session_id, _ = matched
                current = self._find_matching_session([self._session(session_id)], files)
                if current is not None:
                    return current[1]

            # Only sessions created while the read-only scan was running need
            # inspection under the creation lock. This closes the duplicate-
            # session race without holding the global lock during normal scans.
            try:
                new_candidates = [
                    path for path in self.root.iterdir()
                    if path.is_dir() and path.name not in scanned_ids
                ]
            except OSError:
                new_candidates = []
            concurrent_match = self._find_matching_session(new_candidates, files)
            if concurrent_match is not None:
                return concurrent_match[1]
            return self.create(files)

    @staticmethod
    def _find_file(manifest: dict[str, object], file_id: str) -> dict[str, object]:
        for item in manifest["files"]:  # type: ignore[union-attr]
            if item["id"] == file_id:
                return item
        raise ValueError("Upload file was not found")

    def chunk_status(
        self, session_id: str, file_id: str, index: int,
    ) -> dict[str, object]:
        with self._lock(session_id):
            manifest = self.load(session_id)
            item = self._find_file(manifest, file_id)
            if index < 0 or index >= int(item["chunks"]):
                raise ValueError("Invalid chunk number")
            return {
                "file_id": file_id,
                "chunk": index,
                "received": index in {int(value) for value in item["received"]},
                "expected_size": self._expected_chunk_size(item, index),
            }

    def file_status(self, session_id: str, file_id: str) -> dict[str, object]:
        with self._lock(session_id):
            manifest = self.load(session_id)
            item = self._find_file(manifest, file_id)
            received = sorted(int(value) for value in item["received"])
            return {
                "file_id": file_id,
                "complete": len(received) == int(item["chunks"]),
                "expected_size": int(item["size"]),
                "received": received,
                "chunks": int(item["chunks"]),
            }

    def claim_completion(
        self, session_id: str, job_id: str, reclaim_from: str | None = None,
    ) -> dict[str, object]:
        """Atomically claim completion, using the prior job ID as a CAS token."""
        with self._lock(session_id):
            manifest = self.load(session_id)
            existing = str(manifest.get("job_id") or "")
            if existing and existing != (reclaim_from or ""):
                return {"job_id": existing, "claimed": False}
            if existing and reclaim_from is None:
                return {"job_id": existing, "claimed": False}
            if manifest.get("status") not in ACTIVE_SESSION_STATUSES:
                raise ValueError("Upload session cannot be completed")
            if manifest.get("status") != "ready":
                for item in manifest["files"]:
                    if len(item["received"]) != int(item["chunks"]):
                        raise ValueError(f"Upload is incomplete for {item['path']}")
            manifest["job_id"] = job_id
            manifest["status"] = "queued"
            manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
            self._save(session_id, manifest)
            return {"job_id": job_id, "claimed": True}

    def put_chunk(
        self, session_id: str, file_id: str, index: int, content: bytes, checksum: str = "",
    ) -> dict[str, object]:
        with self._lock(session_id):
            manifest = self.load(session_id, refresh_received=False)
            if manifest["status"] != "uploading":
                raise ValueError("Upload session is not accepting chunks")
            item = self._find_file(manifest, file_id)
            chunks = int(item["chunks"])
            if index < 0 or index >= chunks:
                raise ValueError("Invalid chunk number")
            expected_size = self._expected_chunk_size(item, index)
            if len(content) != expected_size:
                raise ValueError(f"Expected {expected_size} bytes but received {len(content)}")
            if checksum:
                if checksum.lower().startswith("crc32:"):
                    digest = f"crc32:{zlib.crc32(content) & 0xffffffff:08x}"
                else:
                    digest = hashlib.sha256(content).hexdigest()
                if digest != checksum.lower():
                    raise ValueError("Chunk checksum did not match")
            receipt_checksum = hashlib.sha256(content).hexdigest()
            folder = self._session(session_id) / "parts" / file_id

        with self._file_lock(session_id, file_id):
            # Completion may have claimed the session after the first, cheap
            # validation. Recheck after waiting for the file lock so a late
            # retry cannot recreate staging after assembly starts.
            with self._lock(session_id):
                current = self.load(session_id, refresh_received=False)
                if current["status"] != "uploading":
                    raise ValueError("Upload session is not accepting chunks")
            folder.mkdir(parents=True, exist_ok=True)
            receipt_path = folder / f"{index}.part"
            existing = self._read_receipt(receipt_path, expected_size)
            data_path = folder / "data.upload"
            if (
                existing is not None
                and existing["sha256"] == receipt_checksum
                and data_path.is_file()
                and data_path.stat().st_size == int(item["size"])
            ):
                self._mark_received(session_id, file_id, index)
                return {
                    "file_id": file_id, "chunk": index, "received": True,
                    "chunks": chunks, "receipt_checksum": receipt_checksum,
                }

            if not data_path.exists():
                with data_path.open("xb") as output:
                    output.truncate(int(item["size"]))
            elif data_path.stat().st_size != int(item["size"]):
                with data_path.open("r+b") as output:
                    output.truncate(int(item["size"]))
            with data_path.open("r+b") as output:
                output.seek(index * int(item["chunk_size"]))
                written = output.write(content)
                output.flush()
            if written != expected_size:
                raise OSError(f"Could not persist upload chunk {index}")

            temporary = receipt_path.with_suffix(f".tmp-{uuid.uuid4().hex}")
            temporary.write_text(json.dumps({
                "size": expected_size,
                "sha256": receipt_checksum,
            }, separators=(",", ":")))
            os.replace(temporary, receipt_path)
            self._mark_received(session_id, file_id, index)
            return {
                "file_id": file_id, "chunk": index, "received": True,
                "chunks": chunks, "receipt_checksum": receipt_checksum,
            }

    def assemble(
        self, session_id: str,
        progress: Callable[[dict[str, object]], None] | None = None,
    ) -> Path:
        with self._lock(session_id):
            manifest = self.load(session_id)
            source_root = self._session(session_id) / "files"
            if manifest["status"] == "ready":
                if all(
                    source_root.joinpath(*safe_relative_path(str(item["path"])).parts).is_file()
                    and source_root.joinpath(*safe_relative_path(str(item["path"])).parts).stat().st_size == int(item["size"])
                    for item in manifest["files"]  # type: ignore[union-attr]
                ):
                    return source_root
                raise ValueError("Assembled upload files are no longer available")
            if manifest["status"] not in {"uploading", "queued", "assembling"}:
                raise ValueError("Upload session cannot be assembled")
            for item in manifest["files"]:  # type: ignore[union-attr]
                if len(item["received"]) != int(item["chunks"]):
                    raise ValueError(f"Upload is incomplete for {item['path']}")
            manifest["status"] = "assembling"
            manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
            self._save(session_id, manifest)

        total = sum(int(item["size"]) for item in manifest["files"])
        assembled = 0
        try:
            for item in manifest["files"]:  # type: ignore[union-attr]
                with self._file_lock(session_id, str(item["id"])):
                    relative = safe_relative_path(str(item["path"]))
                    target = source_root.joinpath(*relative.parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if not (target.is_file() and target.stat().st_size == int(item["size"])):
                        data_path = self._session(session_id) / "parts" / str(item["id"]) / "data.upload"
                        if not data_path.is_file() or data_path.stat().st_size != int(item["size"]):
                            raise ValueError(f"Staged size did not match for {item['path']}")
                        os.replace(data_path, target)
                    modified_ms = int(item.get("last_modified") or 0)
                    if modified_ms:
                        modified = modified_ms / 1000
                        os.utime(target, (modified, modified))
                assembled += int(item["size"])
                if progress:
                    progress({
                        "stage": "assembling", "current": assembled, "total": total,
                        "file": str(item["path"]),
                    })
        except Exception:
            with self._lock(session_id):
                failed = self.load(session_id, refresh_received=False)
                failed["status"] = "uploading"
                failed["updated_at"] = datetime.now(timezone.utc).isoformat()
                self._save(session_id, failed)
            raise

        with self._lock(session_id):
            manifest = self.load(session_id, refresh_received=False)
            manifest["status"] = "ready"
            manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
            self._save(session_id, manifest)
            shutil.rmtree(self._session(session_id) / "parts", ignore_errors=True)
            shutil.rmtree(self._session(session_id) / "processing", ignore_errors=True)
            with self._received_guard:
                self._received_cache.pop(session_id, None)
        return source_root

    def remove(self, session_id: str) -> None:
        session = self._session(session_id)
        with self._lock(session_id):
            if session.is_dir() and session.parent == self.root:
                shutil.rmtree(session)
        with self._received_guard:
            self._received_cache.pop(session_id, None)
        with self._locks_guard:
            self._locks.pop(session_id, None)
            for key in [key for key in self._file_locks if key[0] == session_id]:
                self._file_locks.pop(key, None)
