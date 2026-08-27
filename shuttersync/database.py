from __future__ import annotations

import json
import sqlite3
from fractions import Fraction
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

SCHEMA_VERSION = 4

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    source_type TEXT NOT NULL,
    source_path TEXT NOT NULL,
    destination_path TEXT NOT NULL,
    file_name TEXT NOT NULL,
    md5 TEXT NOT NULL UNIQUE,
    size INTEGER NOT NULL,
    mime_type TEXT,
    captured_at TEXT,
    file_modified_at TEXT,
    camera TEXT,
    event_period TEXT,
    live_photo_pair_id TEXT,
    media_role TEXT NOT NULL DEFAULT 'original',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    synced_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT,
    is_archived INTEGER NOT NULL DEFAULT 0,
    archived_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_files_source_path ON files(source_path);
CREATE INDEX IF NOT EXISTS idx_files_captured_at ON files(captured_at);
CREATE INDEX IF NOT EXISTS idx_files_live_photo_pair_id ON files(live_photo_pair_id);
CREATE INDEX IF NOT EXISTS idx_files_archive_captured ON files(is_archived, captured_at DESC);

CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    source_type TEXT NOT NULL,
    source_location TEXT NOT NULL,
    destination_type TEXT NOT NULL,
    destination_location TEXT NOT NULL,
    status TEXT NOT NULL,
    discovered INTEGER NOT NULL DEFAULT 0,
    copied INTEGER NOT NULL DEFAULT 0,
    duplicates INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    bytes_copied INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS asset_files (
    id INTEGER PRIMARY KEY,
    asset_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    file_type TEXT NOT NULL,
    path TEXT NOT NULL,
    storage_type TEXT NOT NULL DEFAULT 'local',
    remote_id TEXT,
    mime_type TEXT,
    size INTEGER NOT NULL DEFAULT 0,
    md5 TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT,
    UNIQUE(asset_id, file_type, path)
);
CREATE INDEX IF NOT EXISTS idx_asset_files_asset_type ON asset_files(asset_id, file_type);
CREATE INDEX IF NOT EXISTS idx_asset_files_remote_id ON asset_files(remote_id);

CREATE TABLE IF NOT EXISTS asset_exif (
    asset_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
    width INTEGER,
    height INTEGER,
    format TEXT,
    make TEXT,
    model TEXT,
    lens_model TEXT,
    orientation TEXT,
    date_time_original TEXT,
    modify_date TEXT,
    duration REAL,
    codec TEXT,
    mime_type TEXT,
    latitude REAL,
    longitude REAL,
    aperture REAL,
    exposure_time TEXT,
    iso INTEGER,
    focal_length REAL,
    raw_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_asset_exif_make_model ON asset_exif(make, model);
CREATE INDEX IF NOT EXISTS idx_asset_exif_date_time_original ON asset_exif(date_time_original);
CREATE INDEX IF NOT EXISTS idx_asset_exif_location ON asset_exif(latitude, longitude);

CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'manual' CHECK(kind IN ('automatic', 'manual')),
    name_is_custom INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_dates ON events(start_date, end_date);

CREATE TABLE IF NOT EXISTS event_assets (
    event_id TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    asset_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY(event_id, asset_id)
);
CREATE INDEX IF NOT EXISTS idx_event_assets_asset ON event_assets(asset_id);

CREATE TABLE IF NOT EXISTS thumbnail_jobs (
    asset_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued', 'running', 'complete', 'failed')),
    error TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    queued_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_thumbnail_jobs_status ON thumbnail_jobs(status, queued_at);

CREATE TABLE IF NOT EXISTS event_suggestions (
    id TEXT PRIMARY KEY,
    proposed_name TEXT NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'approved', 'dismissed')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_event_suggestions_status_dates
ON event_suggestions(status, start_date, end_date);

CREATE TABLE IF NOT EXISTS event_suggestion_assets (
    suggestion_id TEXT NOT NULL REFERENCES event_suggestions(id) ON DELETE CASCADE,
    asset_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY(suggestion_id, asset_id)
);
CREATE INDEX IF NOT EXISTS idx_event_suggestion_assets_asset
ON event_suggestion_assets(asset_id);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class SyncDatabase:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            # Existing version-1 catalogs need columns before indexes can refer to them.
            connection.executescript(SCHEMA.split("CREATE INDEX IF NOT EXISTS idx_files_live_photo_pair_id")[0])
            self._migrate_files(connection)
            connection.executescript(SCHEMA)
            self._migrate_asset_exif(connection)
            connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            connection.execute("PRAGMA optimize")

    @staticmethod
    def _migrate_files(connection: sqlite3.Connection) -> None:
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(files)").fetchall()}
        additions = {
            "file_modified_at": "TEXT",
            "live_photo_pair_id": "TEXT",
            "media_role": "TEXT NOT NULL DEFAULT 'original'",
            "updated_at": "TEXT",
            "deleted_at": "TEXT",
            "is_archived": "INTEGER NOT NULL DEFAULT 0",
            "archived_at": "TEXT",
        }
        for name, definition in additions.items():
            if name not in columns:
                connection.execute(f"ALTER TABLE files ADD COLUMN {name} {definition}")
        now = utc_now()
        connection.execute("UPDATE files SET updated_at=COALESCE(updated_at, synced_at, ?)", (now,))
        connection.execute("UPDATE files SET file_modified_at=COALESCE(file_modified_at, captured_at)")

    @staticmethod
    def _migrate_asset_exif(connection: sqlite3.Connection) -> None:
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(asset_exif)").fetchall()}
        additions = {
            "aperture": "REAL",
            "exposure_time": "TEXT",
            "iso": "INTEGER",
            "focal_length": "REAL",
        }
        for name, definition in additions.items():
            if name not in columns:
                connection.execute(f"ALTER TABLE asset_exif ADD COLUMN {name} {definition}")

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    def checkpoint(self) -> None:
        with self.connect() as connection:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def contains_hash(self, md5: str) -> bool:
        with self.connect() as connection:
            row = connection.execute("SELECT 1 FROM files WHERE md5 = ? AND deleted_at IS NULL", (md5,)).fetchone()
        return row is not None

    def refresh_file_metadata(
        self, md5: str, camera: str, file_modified_at: str,
        metadata: dict[str, object], mime_type: str | None = None,
    ) -> int | None:
        now = utc_now()
        with self.connect() as connection:
            row = connection.execute("SELECT id,camera FROM files WHERE md5=?", (md5,)).fetchone()
            if not row:
                return None
            effective_camera = camera if camera and camera != "Unknown camera" else row["camera"]
            connection.execute(
                """UPDATE files SET camera=?,file_modified_at=?,metadata_json=?,
                mime_type=COALESCE(?,mime_type),updated_at=?
                WHERE id=?""",
                (effective_camera, file_modified_at, json.dumps(metadata, default=str), mime_type, now, row["id"]),
            )
            return int(row["id"])

    def repair_asset_metadata(
        self, asset_id: int, camera: str, captured_at: str,
        metadata: dict[str, object], mime_type: str | None = None,
    ) -> None:
        now = utc_now()
        with self.connect() as connection:
            row = connection.execute(
                "SELECT camera,metadata_json FROM files WHERE id=? AND deleted_at IS NULL", (asset_id,),
            ).fetchone()
            if not row:
                return
            existing = json.loads(str(row["metadata_json"] or "{}"))
            merged = {**existing, **metadata}
            effective_camera = camera if camera and camera != "Unknown camera" else row["camera"]
            connection.execute(
                """UPDATE files SET camera=?,captured_at=?,metadata_json=?,
                mime_type=COALESCE(?,mime_type),updated_at=? WHERE id=?""",
                (effective_camera, captured_at, json.dumps(merged, default=str), mime_type, now, asset_id),
            )

    def record_file(self, **values: object) -> int:
        now = utc_now()
        values["metadata_json"] = json.dumps(values.pop("metadata", {}), default=str)
        values["synced_at"] = now
        values["updated_at"] = now
        columns = ", ".join(values)
        placeholders = ", ".join("?" for _ in values)
        with self.connect() as connection:
            cursor = connection.execute(
                f"INSERT INTO files ({columns}) VALUES ({placeholders})",
                tuple(values.values()),
            )
            return int(cursor.lastrowid)

    def record_asset_file(
        self, asset_id: int, file_type: str, path: str, storage_type: str,
        mime_type: str | None, size: int, md5: str, remote_id: str | None = None,
    ) -> None:
        now = utc_now()
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO asset_files
                (asset_id,file_type,path,storage_type,remote_id,mime_type,size,md5,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(asset_id,file_type,path) DO UPDATE SET
                remote_id=excluded.remote_id,mime_type=excluded.mime_type,size=excluded.size,
                md5=excluded.md5,updated_at=excluded.updated_at,deleted_at=NULL""",
                (asset_id, file_type, path, storage_type, remote_id, mime_type, size, md5, now, now),
            )

    def create_event(
        self, event_id: str, name: str, start_date: str, end_date: str,
        asset_ids: list[int] | None = None,
    ) -> None:
        now = utc_now()
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO events
                (id,name,start_date,end_date,kind,name_is_custom,created_at,updated_at)
                VALUES(?,?,?,?,'manual',1,?,?)""",
                (event_id, name, start_date, end_date, now, now),
            )
            for asset_id in asset_ids or []:
                connection.execute("DELETE FROM event_assets WHERE asset_id=?", (asset_id,))
                connection.execute(
                    "INSERT OR IGNORE INTO event_assets(event_id,asset_id,created_at) VALUES(?,?,?)",
                    (event_id, asset_id, now),
                )

    def replace_pending_event_suggestions(self, suggestions: list[dict[str, object]]) -> None:
        """Replace provisional suggestions with maximal ranges from the full catalog."""
        now = utc_now()
        with self.connect() as connection:
            pending = connection.execute(
                "SELECT id FROM event_suggestions WHERE status='pending'"
            ).fetchall()
            for row in pending:
                connection.execute("DELETE FROM event_suggestion_assets WHERE suggestion_id=?", (row["id"],))
                connection.execute("DELETE FROM event_suggestions WHERE id=?", (row["id"],))
            for suggestion in suggestions:
                connection.execute(
                    """INSERT INTO event_suggestions
                    (id,proposed_name,start_date,end_date,status,created_at,updated_at)
                    VALUES(?,?,?,?,'pending',?,?)
                    ON CONFLICT(id) DO NOTHING""",
                    (
                        suggestion["id"], suggestion["name"], suggestion["start_date"],
                        suggestion["end_date"], now, now,
                    ),
                )
                connection.executemany(
                    """INSERT OR IGNORE INTO event_suggestion_assets
                    (suggestion_id,asset_id,created_at)
                    SELECT ?,?,? WHERE EXISTS (
                        SELECT 1 FROM event_suggestions WHERE id=? AND status='pending'
                    )""",
                    [
                        (suggestion["id"], asset_id, now, suggestion["id"])
                        for asset_id in suggestion["asset_ids"]
                    ],
                )

    def unassigned_event_assets(self) -> list[dict[str, object]]:
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT f.id,f.captured_at FROM files f
                LEFT JOIN event_assets ea ON ea.asset_id=f.id
                WHERE f.deleted_at IS NULL AND ea.asset_id IS NULL
                AND f.media_role!='live_photo_video' AND f.captured_at IS NOT NULL
                ORDER BY f.captured_at,f.id"""
            ).fetchall()
        return [dict(row) for row in rows]

    def upsert_event_suggestion(
        self, suggestion_id: str, start_date: str, end_date: str, proposed_name: str,
    ) -> None:
        now = utc_now()
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO event_suggestions
                (id,proposed_name,start_date,end_date,status,created_at,updated_at)
                VALUES(?,?,?,?,'pending',?,?)
                ON CONFLICT(id) DO UPDATE SET
                proposed_name=CASE WHEN event_suggestions.status='pending' THEN excluded.proposed_name
                    ELSE event_suggestions.proposed_name END,
                start_date=excluded.start_date,end_date=excluded.end_date,updated_at=excluded.updated_at""",
                (suggestion_id, proposed_name, start_date, end_date, now, now),
            )

    def link_suggestion_asset(self, suggestion_id: str, asset_id: int) -> None:
        with self.connect() as connection:
            connection.execute(
                """INSERT OR IGNORE INTO event_suggestion_assets(suggestion_id,asset_id,created_at)
                SELECT ?,?,? WHERE EXISTS (
                    SELECT 1 FROM event_suggestions WHERE id=? AND status='pending'
                )""",
                (suggestion_id, asset_id, utc_now(), suggestion_id),
            )

    def event_suggestions(self) -> list[dict[str, object]]:
        with self.connect() as connection:
            suggestions = connection.execute(
                """SELECT s.*,COUNT(sa.asset_id) asset_count
                FROM event_suggestions s
                JOIN event_suggestion_assets sa ON sa.suggestion_id=s.id
                JOIN files f ON f.id=sa.asset_id AND f.deleted_at IS NULL
                WHERE s.status='pending' GROUP BY s.id ORDER BY s.start_date DESC"""
            ).fetchall()
            result: list[dict[str, object]] = []
            for suggestion in suggestions:
                item = dict(suggestion)
                assets = connection.execute(
                    """SELECT f.id,f.file_name,f.camera,f.captured_at,f.mime_type,f.media_role,
                    t.path thumbnail_path
                    FROM event_suggestion_assets sa JOIN files f ON f.id=sa.asset_id
                    LEFT JOIN asset_files t ON t.asset_id=f.id AND t.file_type='thumbnail' AND t.deleted_at IS NULL
                    WHERE sa.suggestion_id=? AND f.deleted_at IS NULL
                    AND f.media_role!='live_photo_video' ORDER BY f.captured_at,f.id""",
                    (suggestion["id"],),
                ).fetchall()
                item["assets"] = [dict(asset) for asset in assets]
                result.append(item)
        return result

    def approve_event_suggestion(
        self, suggestion_id: str, event_id: str, name: str, asset_ids: list[int],
    ) -> dict[str, object] | None:
        now = utc_now()
        with self.connect() as connection:
            suggestion = connection.execute(
                "SELECT * FROM event_suggestions WHERE id=? AND status='pending'",
                (suggestion_id,),
            ).fetchone()
            if not suggestion:
                return None
            placeholders = ",".join("?" for _ in asset_ids)
            assets = connection.execute(
                f"""SELECT id,captured_at FROM files
                WHERE id IN ({placeholders}) AND deleted_at IS NULL""",
                tuple(asset_ids),
            ).fetchall()
            if len(assets) != len(set(asset_ids)):
                raise ValueError("One or more selected assets were not found")
            dates = sorted(str(asset["captured_at"])[:10] for asset in assets)
            connection.execute(
                """INSERT INTO events
                (id,name,start_date,end_date,kind,name_is_custom,created_at,updated_at)
                VALUES(?,?,?,?,'manual',1,?,?)""",
                (event_id, name, dates[0], dates[-1], now, now),
            )
            for asset_id in asset_ids:
                connection.execute("DELETE FROM event_assets WHERE asset_id=?", (asset_id,))
                connection.execute(
                    "INSERT INTO event_assets(event_id,asset_id,created_at) VALUES(?,?,?)",
                    (event_id, asset_id, now),
                )
            connection.execute(
                "UPDATE event_suggestions SET status='approved',updated_at=? WHERE id=?",
                (now, suggestion_id),
            )
        return {"id": event_id, "name": name, "start_date": dates[0], "end_date": dates[-1]}

    def dismiss_event_suggestion(self, suggestion_id: str) -> bool:
        with self.connect() as connection:
            cursor = connection.execute(
                """UPDATE event_suggestions SET status='dismissed',updated_at=?
                WHERE id=? AND status='pending'""",
                (utc_now(), suggestion_id),
            )
        return cursor.rowcount > 0

    def rename_event(self, event_id: str, name: str) -> bool:
        with self.connect() as connection:
            cursor = connection.execute(
                "UPDATE events SET name=?,name_is_custom=1,updated_at=? WHERE id=?",
                (name, utc_now(), event_id),
            )
        return cursor.rowcount > 0

    def events(self) -> list[dict[str, object]]:
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT e.*,COUNT(ea.asset_id) asset_count FROM events e
                LEFT JOIN event_assets ea ON ea.event_id=e.id
                GROUP BY e.id ORDER BY e.start_date DESC"""
            ).fetchall()
        return [dict(row) for row in rows]

    def move_assets_to_event(self, event_id: str, asset_ids: list[int]) -> dict[str, object] | None:
        now = utc_now()
        unique_ids = list(dict.fromkeys(asset_ids))
        with self.connect() as connection:
            event = connection.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
            if not event:
                return None
            placeholders = ",".join("?" for _ in unique_ids)
            assets = connection.execute(
                f"SELECT id FROM files WHERE id IN ({placeholders}) AND deleted_at IS NULL",
                tuple(unique_ids),
            ).fetchall()
            if len(assets) != len(unique_ids):
                raise ValueError("One or more selected assets were not found")
            previous_events = {
                str(row["event_id"]) for row in connection.execute(
                    f"SELECT DISTINCT event_id FROM event_assets WHERE asset_id IN ({placeholders})",
                    tuple(unique_ids),
                ).fetchall()
            }
            connection.execute(
                f"DELETE FROM event_assets WHERE asset_id IN ({placeholders})", tuple(unique_ids),
            )
            connection.executemany(
                "INSERT INTO event_assets(event_id,asset_id,created_at) VALUES(?,?,?)",
                [(event_id, asset_id, now) for asset_id in unique_ids],
            )
            for affected_id in previous_events | {event_id}:
                dates = connection.execute(
                    """SELECT MIN(substr(f.captured_at,1,10)) start_date,
                    MAX(substr(f.captured_at,1,10)) end_date,COUNT(*) asset_count
                    FROM event_assets ea JOIN files f ON f.id=ea.asset_id
                    WHERE ea.event_id=? AND f.deleted_at IS NULL""",
                    (affected_id,),
                ).fetchone()
                if dates and dates["asset_count"]:
                    connection.execute(
                        "UPDATE events SET start_date=?,end_date=?,updated_at=? WHERE id=?",
                        (dates["start_date"], dates["end_date"], now, affected_id),
                    )
            updated = connection.execute(
                """SELECT e.*,COUNT(ea.asset_id) asset_count FROM events e
                LEFT JOIN event_assets ea ON ea.event_id=e.id WHERE e.id=? GROUP BY e.id""",
                (event_id,),
            ).fetchone()
        return dict(updated) if updated else None

    def set_archived(self, asset_id: int, archived: bool) -> bool:
        now = utc_now()
        with self.connect() as connection:
            cursor = connection.execute(
                "UPDATE files SET is_archived=?,archived_at=?,updated_at=? WHERE id=? AND deleted_at IS NULL",
                (int(archived), now if archived else None, now, asset_id),
            )
        return cursor.rowcount > 0

    def enqueue_thumbnails(
        self, asset_ids: list[int] | None = None, retry_failed: bool = False,
    ) -> int:
        now = utc_now()
        parameters: list[object] = []
        condition = ""
        if asset_ids:
            condition = f" AND f.id IN ({','.join('?' for _ in asset_ids)})"
            parameters.extend(asset_ids)
        with self.connect() as connection:
            assets = connection.execute(
                f"""SELECT f.id FROM files f
                WHERE f.deleted_at IS NULL AND (
                    f.mime_type LIKE 'image/%' OR f.mime_type LIKE 'video/%'
                    OR LOWER(f.file_name) LIKE '%.heic' OR LOWER(f.file_name) LIKE '%.heif'
                    OR LOWER(f.file_name) LIKE '%.hif'
                )
                AND NOT EXISTS (
                    SELECT 1 FROM asset_files af
                    WHERE af.asset_id=f.id AND af.file_type='thumbnail' AND af.deleted_at IS NULL
                ) AND NOT EXISTS (
                    SELECT 1 FROM thumbnail_jobs tj WHERE tj.asset_id=f.id
                    AND (tj.status IN ('queued','running','complete')
                        OR (tj.status='failed' AND ?=0))
                ){condition}""",
                tuple([int(retry_failed), *parameters]),
            ).fetchall()
            for asset in assets:
                connection.execute(
                    """INSERT INTO thumbnail_jobs(asset_id,status,error,queued_at,updated_at)
                    VALUES(?,'queued',NULL,?,?)
                    ON CONFLICT(asset_id) DO UPDATE SET status='queued',error=NULL,
                    queued_at=excluded.queued_at,started_at=NULL,completed_at=NULL,
                    updated_at=excluded.updated_at""",
                    (asset["id"], now, now),
                )
        return len(assets)

    def recover_interrupted_thumbnails(self) -> int:
        with self.connect() as connection:
            cursor = connection.execute(
                """UPDATE thumbnail_jobs SET status='queued',error='Interrupted before completion',
                updated_at=? WHERE status='running'""",
                (utc_now(),),
            )
        return max(cursor.rowcount, 0)

    def pending_thumbnails(self, limit: int = 100) -> list[dict[str, object]]:
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT j.*,f.destination_path,f.file_name,f.mime_type,f.media_role,f.camera,
                af.storage_type,af.remote_id
                FROM thumbnail_jobs j JOIN files f ON f.id=j.asset_id
                LEFT JOIN asset_files af ON af.asset_id=f.id AND af.file_type=f.media_role
                WHERE j.status='queued' AND f.deleted_at IS NULL
                ORDER BY j.queued_at LIMIT ?""",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def mark_thumbnail_running(self, asset_id: int) -> None:
        now = utc_now()
        with self.connect() as connection:
            connection.execute(
                """UPDATE thumbnail_jobs SET status='running',started_at=?,completed_at=NULL,
                attempt_count=attempt_count+1,error=NULL,updated_at=? WHERE asset_id=?""",
                (now, now, asset_id),
            )

    def finish_thumbnail(self, asset_id: int, error: str | None = None) -> None:
        now = utc_now()
        with self.connect() as connection:
            connection.execute(
                """UPDATE thumbnail_jobs SET status=?,error=?,completed_at=?,updated_at=? WHERE asset_id=?""",
                ("failed" if error else "complete", error, now, now, asset_id),
            )

    def thumbnail_summary(self) -> dict[str, int]:
        summary = {"queued": 0, "running": 0, "complete": 0, "failed": 0}
        with self.connect() as connection:
            rows = connection.execute("SELECT status,COUNT(*) count FROM thumbnail_jobs GROUP BY status").fetchall()
        summary.update({row["status"]: int(row["count"]) for row in rows})
        return summary

    def asset(self, asset_id: int) -> dict[str, object] | None:
        with self.connect() as connection:
            row = connection.execute(
                """SELECT f.*,e.width,e.height,e.duration,e.codec,e.latitude,e.longitude,
                e.format,e.make,e.model,e.lens_model,e.orientation,e.aperture,e.exposure_time,
                e.iso,e.focal_length,e.raw_json,
                t.path thumbnail_path,t.storage_type thumbnail_storage_type,t.remote_id thumbnail_remote_id
                FROM files f LEFT JOIN asset_exif e ON e.asset_id=f.id
                LEFT JOIN asset_files t ON t.asset_id=f.id AND t.file_type='thumbnail' AND t.deleted_at IS NULL
                WHERE f.id=? AND f.deleted_at IS NULL""",
                (asset_id,),
            ).fetchone()
        return dict(row) if row else None

    def asset_metadata(self, asset_id: int) -> dict[str, object] | None:
        asset = self.asset(asset_id)
        if not asset:
            return None
        raw = json.loads(str(asset.pop("raw_json") or "{}"))
        metadata = {
            "id": asset["id"], "file_name": asset["file_name"], "camera": asset["camera"],
            "captured_at": asset["captured_at"], "size": asset["size"], "mime_type": asset["mime_type"],
            "width": asset.get("width"), "height": asset.get("height"), "format": asset.get("format"),
            "make": asset.get("make"), "model": asset.get("model"), "lens_model": asset.get("lens_model"),
            "orientation": asset.get("orientation"), "aperture": asset.get("aperture"),
            "exposure_time": asset.get("exposure_time"), "iso": asset.get("iso"),
            "focal_length": asset.get("focal_length"), "duration": asset.get("duration"),
            "codec": asset.get("codec"), "latitude": asset.get("latitude"), "longitude": asset.get("longitude"),
        }
        # Preserve useful tags from older catalogs whose dedicated columns were not populated yet.
        aliases = {
            "aperture": ("FNumber", "Aperture", "aperture"),
            "exposure_time": ("ExposureTime", "ShutterSpeed", "exposure_time"),
            "iso": ("ISO", "ISOSpeedRatings", "iso"),
            "focal_length": ("FocalLength", "focal_length"),
        }
        for field, names in aliases.items():
            if metadata[field] is None:
                metadata[field] = next((raw[name] for name in names if raw.get(name) is not None), None)
        return metadata

    def gallery_files(
        self, query: str = "", camera: str | list[str] = "", date_from: str = "", date_to: str = "",
        archived: bool = False, limit: int = 250, offset: int = 0, media_kind: str = "",
    ) -> list[dict[str, object]]:
        conditions = ["f.deleted_at IS NULL", "f.is_archived=?", "f.media_role!='live_photo_video'"]
        parameters: list[object] = [int(archived)]
        if query:
            conditions.append("(f.file_name LIKE ? OR f.camera LIKE ? OR ev.name LIKE ?)")
            token = f"%{query}%"
            parameters.extend([token, token, token])
        cameras = [camera] if isinstance(camera, str) and camera else list(camera) if camera else []
        if cameras:
            placeholders = ",".join("?" for _ in cameras)
            conditions.append(f"f.camera IN ({placeholders})")
            parameters.extend(cameras)
        raw_condition = """(
            UPPER(COALESCE(e.format,'')) IN ('ARW','NEF','DNG')
            OR LOWER(f.file_name) LIKE '%.arw' OR LOWER(f.file_name) LIKE '%.nef'
            OR LOWER(COALESCE(f.mime_type,'')) IN ('image/x-sony-arw','image/x-nikon-nef','image/x-adobe-dng')
        )"""
        if media_kind == "raw":
            conditions.append(raw_condition)
        elif media_kind == "processed":
            conditions.append(f"""(
                f.mime_type LIKE 'image/%' OR LOWER(f.file_name) LIKE '%.heic'
                OR LOWER(f.file_name) LIKE '%.heif' OR LOWER(f.file_name) LIKE '%.hif'
            ) AND NOT {raw_condition}""")
        elif media_kind == "video":
            conditions.append("f.mime_type LIKE 'video/%'")
        if date_from:
            conditions.append("f.captured_at>=?")
            parameters.append(date_from)
        if date_to:
            conditions.append("f.captured_at<=?")
            parameters.append(date_to + "T23:59:59" if "T" not in date_to else date_to)
        parameters.extend([limit, offset])
        with self.connect() as connection:
            rows = connection.execute(
                f"""SELECT f.id,f.file_name,f.size,f.mime_type,f.captured_at,f.camera,
                f.live_photo_pair_id,f.media_role,f.is_archived,
                e.width,e.height,e.duration,e.format,t.path thumbnail_path,
                ev.id event_id,ev.name event_name,ev.start_date event_start_date,ev.end_date event_end_date
                FROM files f LEFT JOIN asset_exif e ON e.asset_id=f.id
                LEFT JOIN asset_files t ON t.asset_id=f.id AND t.file_type='thumbnail' AND t.deleted_at IS NULL
                LEFT JOIN event_assets ea ON ea.asset_id=f.id
                LEFT JOIN events ev ON ev.id=ea.event_id
                WHERE {' AND '.join(conditions)} ORDER BY f.captured_at DESC,f.id DESC LIMIT ? OFFSET ?""",
                tuple(parameters),
            ).fetchall()
        return [dict(row) for row in rows]

    def cameras(self) -> list[str]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT DISTINCT camera FROM files WHERE deleted_at IS NULL AND camera IS NOT NULL ORDER BY camera"
            ).fetchall()
        return [str(row[0]) for row in rows]

    def upsert_exif(self, asset_id: int, metadata: dict[str, object]) -> None:
        now = utc_now()
        get = lambda *names: next((metadata[name] for name in names if metadata.get(name) is not None), None)
        def numeric(value: object, integer: bool = False) -> float | int | None:
            if value is None:
                return None
            try:
                parsed = float(Fraction(str(value).split()[0]))
                return int(parsed) if integer else parsed
            except (ValueError, ZeroDivisionError, TypeError):
                return None

        exposure = get("ExposureTime", "ShutterSpeed", "exposure_time")
        values = (
            asset_id, get("width", "ImageWidth"), get("height", "ImageHeight"), get("format", "FileType"),
            get("Make", "make"), get("Model", "model"), get("LensModel", "lens_model"),
            str(get("Orientation", "orientation") or "") or None,
            get("DateTimeOriginal", "date_time_original"), get("ModifyDate", "modify_date"),
            get("duration", "Duration"), get("codec", "VideoCodec"), get("mime_type", "MIMEType"),
            get("GPSLatitude", "latitude"), get("GPSLongitude", "longitude"),
            numeric(get("FNumber", "Aperture", "aperture")), str(exposure) if exposure is not None else None,
            numeric(get("ISO", "ISOSpeedRatings", "iso"), integer=True),
            numeric(get("FocalLength", "focal_length")),
            json.dumps(metadata, default=str), now, now,
        )
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO asset_exif
                (asset_id,width,height,format,make,model,lens_model,orientation,date_time_original,
                 modify_date,duration,codec,mime_type,latitude,longitude,aperture,exposure_time,
                 iso,focal_length,raw_json,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(asset_id) DO UPDATE SET
                width=excluded.width,height=excluded.height,format=excluded.format,make=excluded.make,
                model=excluded.model,lens_model=excluded.lens_model,orientation=excluded.orientation,
                date_time_original=excluded.date_time_original,modify_date=excluded.modify_date,
                duration=excluded.duration,codec=excluded.codec,mime_type=excluded.mime_type,
                latitude=excluded.latitude,longitude=excluded.longitude,aperture=excluded.aperture,
                exposure_time=excluded.exposure_time,iso=excluded.iso,focal_length=excluded.focal_length,
                raw_json=excluded.raw_json,
                updated_at=excluded.updated_at""",
                values,
            )

    def start_run(self, **values: str) -> int:
        with self.connect() as connection:
            cursor = connection.execute(
                """INSERT INTO sync_runs
                (started_at, source_type, source_location, destination_type,
                 destination_location, status) VALUES (?, ?, ?, ?, ?, 'running')""",
                (utc_now(), values["source_type"], values["source_location"],
                 values["destination_type"], values["destination_location"]),
            )
            return int(cursor.lastrowid)

    def finish_run(self, run_id: int, status: str, result: object) -> None:
        with self.connect() as connection:
            connection.execute(
                """UPDATE sync_runs SET finished_at=?, status=?, discovered=?, copied=?,
                duplicates=?, failed=?, bytes_copied=? WHERE id=?""",
                (utc_now(), status, result.discovered, result.copied, result.duplicates,
                 result.failed, result.bytes_copied, run_id),
            )

    def recent_runs(self, limit: int = 30) -> list[dict[str, object]]:
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT id,started_at,finished_at,source_type,source_location,
                destination_type,destination_location,status,discovered,copied,
                duplicates,failed,bytes_copied FROM sync_runs
                ORDER BY id DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def recent_files(self, limit: int = 12) -> list[dict[str, object]]:
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT f.* FROM files f
                WHERE f.deleted_at IS NULL ORDER BY f.synced_at DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def search_files(
        self, query: str = "", camera: str = "", file_format: str = "",
        media_role: str = "", date_from: str = "", date_to: str = "", limit: int = 100,
    ) -> list[dict[str, object]]:
        conditions = ["f.deleted_at IS NULL"]
        parameters: list[object] = []
        if query:
            conditions.append("(f.file_name LIKE ? OR f.camera LIKE ?)")
            token = f"%{query}%"
            parameters.extend([token, token])
        if camera:
            conditions.append("f.camera = ?")
            parameters.append(camera)
        if file_format:
            conditions.append("UPPER(e.format) = UPPER(?)")
            parameters.append(file_format)
        if media_role:
            conditions.append("f.media_role = ?")
            parameters.append(media_role)
        if date_from:
            conditions.append("f.captured_at >= ?")
            parameters.append(date_from)
        if date_to:
            conditions.append("f.captured_at <= ?")
            parameters.append(date_to)
        parameters.append(limit)
        with self.connect() as connection:
            rows = connection.execute(
                f"""SELECT f.*,e.format,e.make,e.model
                FROM files f LEFT JOIN asset_exif e ON e.asset_id=f.id
                WHERE {' AND '.join(conditions)} ORDER BY f.captured_at DESC LIMIT ?""",
                tuple(parameters),
            ).fetchall()
        return [dict(row) for row in rows]

    def summary(self) -> dict[str, int]:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) files, COALESCE(SUM(size),0) bytes FROM files WHERE deleted_at IS NULL"
            ).fetchone()
            runs = connection.execute("SELECT COUNT(*) FROM sync_runs").fetchone()[0]
        return {"files": int(row["files"]), "bytes": int(row["bytes"]), "runs": int(runs)}
