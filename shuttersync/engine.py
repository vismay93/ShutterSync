from __future__ import annotations

import re
import sqlite3
import tempfile
import threading
import time
import uuid
import errno
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import Counter
from datetime import date, timedelta
from pathlib import Path, PurePosixPath
from typing import Callable

from .database import SyncDatabase
from .metadata import extract_metadata
from .models import MediaItem, SyncResult
from .storage import LocalStorage, StorageAdapter, hash_file

ProgressCallback = Callable[[dict[str, object]], None]


class SyncCancelled(Exception):
    """Raised at a safe checkpoint when a sync has been cancelled."""


class SyncControl:
    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._paused = False
        self._cancelled = False

    def pause(self) -> None:
        with self._condition:
            self._paused = True

    def resume(self) -> None:
        with self._condition:
            self._paused = False
            self._condition.notify_all()

    def cancel(self) -> None:
        with self._condition:
            self._cancelled = True
            self._paused = False
            self._condition.notify_all()

    def checkpoint(self) -> None:
        with self._condition:
            while self._paused and not self._cancelled:
                self._condition.wait(timeout=1)
            if self._cancelled:
                raise SyncCancelled()

    def wait(self, seconds: float) -> None:
        """Wait interruptibly so a paused, disconnected, or cancelled job stays responsive."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.checkpoint()
            time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))


def is_disconnect_error(exc: BaseException) -> bool:
    if isinstance(exc, OSError):
        if exc.errno in {errno.ENOENT, errno.EIO, errno.ENXIO, errno.ENODEV, errno.ESTALE, errno.ETIMEDOUT}:
            return True
        message = str(exc).lower()
        return exc.errno is None and any(token in message for token in ("destination", "disconnect", "disk"))
    if isinstance(exc, sqlite3.OperationalError):
        message = str(exc).lower()
        return any(token in message for token in ("disk i/o", "unable to open", "readonly", "locked"))
    return False


def retry_after_reconnect(
    operation: Callable[[], object], control: SyncControl,
    progress: ProgressCallback | None, file_name: str,
) -> object:
    """Retry an I/O operation until removable storage returns or the user cancels."""
    attempts = 0
    while True:
        control.checkpoint()
        try:
            return operation()
        except Exception as exc:
            if not is_disconnect_error(exc):
                raise
            attempts += 1
            if progress:
                progress({
                    "stage": "waiting_for_destination", "file": file_name,
                    "message": "Destination unavailable. Reconnect the drive; ShutterSync will resume automatically.",
                    "reconnect_attempts": attempts,
                })
            control.wait(min(10.0, 1.0 + attempts))


def safe_segment(value: str) -> str:
    cleaned = re.sub(r"[^\w .()\-]+", "-", value, flags=re.UNICODE).strip(" .-")
    return cleaned[:100] or "Unsorted"


def build_event_periods(items: list[MediaItem]) -> dict[date, str]:
    counts = Counter((item.captured_at or item.modified_at).date() for item in items)
    return build_event_periods_from_counts(counts)


def build_event_periods_from_counts(counts: Counter[date]) -> dict[date, str]:
    """Return every day in each maximal consecutive run of busy catalog days."""
    dense_days = sorted(day for day, count in counts.items() if count > 20)
    periods: dict[date, str] = {}
    if not dense_days:
        return periods
    start = previous = dense_days[0]
    groups: list[tuple[date, date]] = []
    for day in dense_days[1:]:
        if day != previous + timedelta(days=1):
            groups.append((start, previous))
            start = day
        previous = day
    groups.append((start, previous))
    for start, end in groups:
        # A single busy day is not an event period; it belongs in its month folder.
        if start == end:
            continue
        label = f"{start.isoformat()} to {end.isoformat()}"
        cursor = start
        while cursor <= end:
            periods[cursor] = label
            cursor += timedelta(days=1)
    return periods


def suggestion_identity(label: str) -> tuple[str, str, str]:
    start_date, end_date = label.split(" to ", 1)
    event_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"shuttersync:event:{start_date}:{end_date}"))
    return event_id, start_date, end_date


def rebuild_event_suggestions(database: SyncDatabase) -> int:
    """Rebuild provisional ranges from all unassigned assets, across sync runs."""
    assets_by_day: dict[date, list[int]] = {}
    for asset in database.unassigned_event_assets():
        day = date.fromisoformat(str(asset["captured_at"])[:10])
        assets_by_day.setdefault(day, []).append(int(asset["id"]))
    periods = build_event_periods_from_counts(Counter({day: len(ids) for day, ids in assets_by_day.items()}))
    suggestions: dict[str, dict[str, object]] = {}
    for day, label in periods.items():
        suggestion_id, start_date, end_date = suggestion_identity(label)
        suggestion = suggestions.setdefault(suggestion_id, {
            "id": suggestion_id, "name": label, "start_date": start_date,
            "end_date": end_date, "asset_ids": [],
        })
        suggestion["asset_ids"].extend(assets_by_day.get(day, []))  # type: ignore[union-attr]
    database.replace_pending_event_suggestions(list(suggestions.values()))
    return len(suggestions)


def pair_live_photos(items: list[MediaItem], source_key: str = "") -> int:
    candidates: dict[tuple[str, str], dict[str, MediaItem]] = {}
    for item in items:
        path = PurePosixPath(item.source_path)
        suffix = path.suffix.lower()
        if suffix not in {".jpg", ".jpeg", ".mov"}:
            continue
        candidates.setdefault((str(path.parent).casefold(), path.stem.casefold()), {})[suffix] = item

    paired = 0
    for (parent, stem), parts in candidates.items():
        preview = parts.get(".jpg") or parts.get(".jpeg")
        motion = parts.get(".mov")
        if not preview or not motion:
            continue
        pair_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"shuttersync:{source_key}:{parent}/{stem}"))
        preview.live_photo_pair_id = motion.live_photo_pair_id = pair_id
        preview.media_role = "live_photo_preview"
        motion.media_role = "live_photo_video"
        paired += 1
    return paired


def harmonize_live_photo_metadata(items: list[MediaItem]) -> None:
    paired_items: dict[str, list[MediaItem]] = {}
    for item in items:
        if item.live_photo_pair_id:
            paired_items.setdefault(item.live_photo_pair_id, []).append(item)
    for pair in paired_items.values():
        preview = next((item for item in pair if item.media_role == "live_photo_preview"), pair[0])
        captured_at = preview.captured_at or next((item.captured_at for item in pair if item.captured_at), None)
        camera = preview.camera
        if not camera or camera == "Unknown camera":
            camera = next(
                (item.camera for item in pair if item.camera and item.camera != "Unknown camera"),
                "Unknown camera",
            )
        for item in pair:
            item.captured_at = captured_at
            item.camera = camera


def adapter(kind: str, location: str) -> StorageAdapter:
    if kind == "local":
        return LocalStorage(location)
    raise ValueError(f"Unsupported storage type: {kind}")


def destination_database(kind: str, location: str) -> Path:
    if kind == "local":
        return Path(location).expanduser().resolve() / ".shuttersync" / "shuttersync.db"
    raise ValueError(f"Unsupported storage type: {kind}")


def sync(
    source_type: str, source_location: str, destination_type: str,
    destination_location: str, camera_override: str = "", progress: ProgressCallback | None = None,
    control: SyncControl | None = None, record_run: bool = True,
) -> tuple[SyncResult, Path]:
    control = control or SyncControl()
    source = adapter(source_type, source_location)
    destination = adapter(destination_type, destination_location)
    db_path = destination_database(destination_type, destination_location)
    database = SyncDatabase(db_path)
    result = SyncResult()
    run_id = database.start_run(
        source_type=source_type, source_location=source_location,
        destination_type=destination_type, destination_location=destination_location,
    ) if record_run else None
    try:
        items = list(source.iter_media())
        result.discovered = len(items)
        if progress:
            progress({"stage": "metadata", "total": len(items), "current": 0})
        with tempfile.TemporaryDirectory(prefix="shuttersync-") as temp:
            temp_dir = Path(temp)
            for index, item in enumerate(items):
                control.checkpoint()
                try:
                    local_path = source.materialize(item, temp_dir)
                    provider_metadata = item.metadata
                    extracted, item.captured_at, item.camera = extract_metadata(local_path)
                    item.metadata = {**provider_metadata, **extracted}
                except Exception as exc:
                    result.failed += 1
                    result.errors.append(f"{item.name}: {exc}")
                if progress:
                    progress({"stage": "metadata", "total": len(items), "current": index + 1, "file": item.name})

            pair_live_photos(items, f"{source_type}:{source_location}")
            harmonize_live_photo_metadata(items)

            viable = [item for item in items if item.captured_at]

            claimed_digests: dict[str, int] = {}
            claim_lock = threading.Lock()

            def copy_item(item: MediaItem) -> tuple[str, int, str | None]:
                control.checkpoint()
                local_path = source.materialize(item, temp_dir)
                digest = hash_file(local_path)
                with claim_lock:
                    owner = claimed_digests.setdefault(digest, id(item))
                if owner != id(item):
                    return "duplicate", 0, None

                def store_and_catalog() -> tuple[str, int, str | None]:
                    if database.contains_hash(digest):
                        existing_id = database.refresh_file_metadata(
                            digest, item.camera or "Unknown camera",
                            item.modified_at.isoformat(), item.metadata, item.mime_type,
                        )
                        if existing_id is not None:
                            database.upsert_exif(existing_id, item.metadata)
                        return "duplicate", 0, None
                    taken = item.captured_at or item.modified_at
                    period = taken.strftime("%Y-%m")
                    camera = safe_segment(camera_override or item.camera or "Unknown camera")
                    relative = PurePosixPath(
                        safe_segment(period), taken.strftime("%Y-%m-%d"), camera, safe_segment(item.name),
                    )
                    destination_path = destination.store(local_path, relative, item.mime_type, checksum=digest)
                    asset_id = database.record_file(
                        source_type=source_type, source_path=item.source_path,
                        destination_path=destination_path, file_name=item.name,
                        md5=digest, size=item.size, mime_type=item.mime_type,
                        captured_at=taken.isoformat(), file_modified_at=item.modified_at.isoformat(),
                        camera=camera, event_period=period,
                        live_photo_pair_id=item.live_photo_pair_id, media_role=item.media_role,
                        metadata=item.metadata,
                    )
                    database.record_asset_file(
                        asset_id=asset_id, file_type=item.media_role, path=destination_path,
                        storage_type=destination_type, remote_id=None, mime_type=item.mime_type,
                        size=item.size, md5=digest,
                    )
                    database.upsert_exif(asset_id, item.metadata)
                    return "copied", item.size, None

                try:
                    return retry_after_reconnect(
                        store_and_catalog, control, progress, item.name,
                    )  # type: ignore[return-value]
                except Exception as exc:
                    return "failed", 0, f"{item.name}: {exc}"

            workers = 4 if source_type == "local" and destination_type == "local" else 1
            completed = 0
            if progress:
                progress({"stage": "copying", "total": len(viable), "current": 0, "workers": workers})
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="shuttersync-copy") as executor:
                futures = {executor.submit(copy_item, item): item for item in viable}
                for future in as_completed(futures):
                    control.checkpoint()
                    item = futures[future]
                    status, copied_bytes, error = future.result()
                    completed += 1
                    if status == "copied":
                        result.copied += 1
                        result.bytes_copied += copied_bytes
                    elif status == "duplicate":
                        result.duplicates += 1
                    else:
                        result.failed += 1
                        if error:
                            result.errors.append(error)
                    if progress:
                        progress({
                            "stage": "copying", "total": len(viable), "current": completed,
                            "file": item.name, "workers": workers,
                        })
            retry_after_reconnect(
                lambda: rebuild_event_suggestions(database), control, progress, "event suggestions",
            )
        if run_id is not None:
            database.finish_run(run_id, "complete" if result.failed == 0 else "complete_with_errors", result)
        database.checkpoint()
        return result, db_path
    except SyncCancelled:
        result.cancelled = True
        if run_id is not None:
            database.finish_run(run_id, "cancelled", result)
        database.checkpoint()
        return result, db_path
    except Exception:
        if run_id is not None:
            database.finish_run(run_id, "failed", result)
        database.checkpoint()
        raise
