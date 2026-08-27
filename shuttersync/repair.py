from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .database import SyncDatabase, utc_now
from .engine import safe_segment
from .metadata import HEIF_EXTENSIONS, extract_metadata
from .storage import hash_file


@dataclass
class RepairResult:
    assets: int = 0
    event_folders: int = 0
    moved: list[tuple[Path, Path]] = field(default_factory=list)


@dataclass
class HeicRepairResult:
    assets: int = 0
    moved: list[tuple[Path, Path]] = field(default_factory=list)
    backup: Path | None = None


def _is_single_day(value: str) -> bool:
    try:
        datetime.strptime(value, "%Y-%m-%d")
        return len(value) == 10
    except ValueError:
        return False


def repair_single_day_events(destination: Path, dry_run: bool = False) -> RepairResult:
    root = destination.expanduser().resolve()
    database_path = root / ".shuttersync" / "shuttersync.db"
    if not root.is_dir():
        raise ValueError(f"Destination does not exist: {root}")
    if not database_path.is_file():
        raise ValueError(f"ShutterSync catalog does not exist: {database_path}")

    connection = sqlite3.connect(database_path, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(
            """SELECT id,event_period,destination_path FROM files
            WHERE deleted_at IS NULL AND length(event_period)=10
            ORDER BY event_period,id"""
        ).fetchall()
        candidates: list[tuple[int, str, Path, Path]] = []
        conflicts: list[str] = []
        for row in rows:
            period = str(row["event_period"])
            if not _is_single_day(period):
                continue
            source = Path(str(row["destination_path"])).expanduser().resolve()
            try:
                relative = source.relative_to(root)
            except ValueError:
                conflicts.append(f"Catalog path is outside destination: {source}")
                continue
            if not relative.parts or relative.parts[0] != period:
                conflicts.append(f"Catalog path does not match event period {period}: {source}")
                continue
            target = root / period[:7] / Path(*relative.parts[1:])
            if not source.is_file():
                conflicts.append(f"Source file is missing: {source}")
            elif target.exists() and target != source:
                conflicts.append(f"Target file already exists: {target}")
            else:
                candidates.append((int(row["id"]), period[:7], source, target))

        if conflicts:
            preview = "\n".join(conflicts[:20])
            suffix = f"\n…and {len(conflicts) - 20} more" if len(conflicts) > 20 else ""
            raise RuntimeError(f"Repair preflight found {len(conflicts)} conflict(s):\n{preview}{suffix}")

        result = RepairResult(
            assets=len(candidates),
            event_folders=len({source.relative_to(root).parts[0] for _, _, source, _ in candidates}),
        )
        if dry_run:
            result.moved = [(source, target) for _, _, source, target in candidates]
            return result

        connection.execute("BEGIN IMMEDIATE")
        moved: list[tuple[Path, Path]] = []
        try:
            now = datetime.now(timezone.utc).isoformat()
            for asset_id, month, source, target in candidates:
                target.parent.mkdir(parents=True, exist_ok=True)
                source.rename(target)
                moved.append((source, target))
                connection.execute(
                    """UPDATE files SET destination_path=?,event_period=?,updated_at=? WHERE id=?""",
                    (str(target), month, now, asset_id),
                )
                connection.execute(
                    """UPDATE asset_files SET path=?,updated_at=?
                    WHERE asset_id=? AND path=?""",
                    (str(target), now, asset_id, str(source)),
                )
            connection.commit()
            result.moved = moved
        except Exception:
            connection.rollback()
            for source, target in reversed(moved):
                if target.exists() and not source.exists():
                    source.parent.mkdir(parents=True, exist_ok=True)
                    target.rename(source)
            raise

        for top_name in sorted({source.relative_to(root).parts[0] for source, _ in moved}):
            top = root / top_name
            for folder in sorted((path for path in top.rglob("*") if path.is_dir()), reverse=True):
                try:
                    folder.rmdir()
                except OSError:
                    pass
            try:
                top.rmdir()
            except OSError:
                pass
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return result
    finally:
        connection.close()


def reprocess_heic_files(
    destination: Path, dry_run: bool = True, allow_unknown: bool = False,
) -> HeicRepairResult:
    """Re-read HEIC metadata, move originals, and retain stable catalog IDs."""
    root = destination.expanduser().resolve()
    database_path = root / ".shuttersync" / "shuttersync.db"
    if not root.is_dir():
        raise ValueError(f"Destination does not exist: {root}")
    if not database_path.is_file():
        raise ValueError(f"ShutterSync catalog does not exist: {database_path}")

    connection = sqlite3.connect(database_path, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(
            """SELECT id,file_name,destination_path,metadata_json FROM files
            WHERE deleted_at IS NULL AND (
                LOWER(file_name) LIKE '%.heic' OR LOWER(file_name) LIKE '%.heif'
                OR LOWER(file_name) LIKE '%.hif'
            ) ORDER BY id"""
        ).fetchall()
        plans: list[dict[str, object]] = []
        conflicts: list[str] = []
        for row in rows:
            source = Path(str(row["destination_path"])).expanduser().resolve()
            try:
                source.relative_to(root)
            except ValueError:
                conflicts.append(f"Catalog path is outside destination: {source}")
                continue
            if not source.is_file():
                conflicts.append(f"Original is missing: {source}")
                continue
            metadata, captured_at, camera = extract_metadata(source)
            if camera == "Unknown camera" and not allow_unknown:
                conflicts.append(f"Camera EXIF is still unavailable: {source}")
                continue
            month = captured_at.strftime("%Y-%m")
            target = root / month / captured_at.strftime("%Y-%m-%d") / safe_segment(camera) / safe_segment(str(row["file_name"]))
            digest = hash_file(source)
            if target != source and target.exists():
                target = target.with_name(f"{target.stem}-{digest[:8]}{target.suffix}")
            if target != source and target.exists():
                conflicts.append(f"Target already exists: {target}")
                continue
            thumbnails = connection.execute(
                """SELECT path FROM asset_files WHERE asset_id=? AND file_type='thumbnail'
                AND deleted_at IS NULL""", (row["id"],),
            ).fetchall()
            plans.append({
                "id": int(row["id"]), "source": source, "target": target,
                "digest": digest, "camera": camera, "captured_at": captured_at,
                "month": month, "mime_type": metadata.get("mime_type") or "image/heic",
                "metadata": {**json.loads(str(row["metadata_json"] or "{}")), **metadata},
                "thumbnails": [Path(str(item["path"])) for item in thumbnails],
            })

        if conflicts:
            preview = "\n".join(conflicts[:20])
            suffix = f"\n…and {len(conflicts) - 20} more" if len(conflicts) > 20 else ""
            raise RuntimeError(f"HEIC repair preflight found {len(conflicts)} conflict(s):\n{preview}{suffix}")

        result = HeicRepairResult(
            assets=len(plans), moved=[(plan["source"], plan["target"]) for plan in plans],  # type: ignore[misc]
        )
        if dry_run or not plans:
            return result

        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup_path = database_path.with_name(f"shuttersync-before-heic-{timestamp}.db")
        with sqlite3.connect(backup_path) as backup:
            connection.backup(backup)
        result.backup = backup_path

        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN IMMEDIATE")
        moved: list[tuple[Path, Path]] = []
        try:
            for plan in plans:
                asset_id = int(plan["id"])
                source = plan["source"]
                target = plan["target"]
                if source != target:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    source.rename(target)
                    moved.append((source, target))
                    if hash_file(target) != plan["digest"]:
                        raise OSError(f"Checksum changed while moving {source.name}")
                connection.execute(
                    """UPDATE files SET destination_path=?,camera=?,captured_at=?,event_period=?,
                    mime_type=?,metadata_json=?,updated_at=? WHERE id=?""",
                    (
                        str(target), plan["camera"], plan["captured_at"].isoformat(), plan["month"],
                        plan["mime_type"], json.dumps(plan["metadata"], default=str), utc_now(), asset_id,
                    ),
                )
                connection.execute(
                    """UPDATE asset_files SET path=?,mime_type=?,updated_at=?
                    WHERE asset_id=? AND path=? AND file_type!='thumbnail'""",
                    (str(target), plan["mime_type"], utc_now(), asset_id, str(source)),
                )
                connection.execute("DELETE FROM asset_files WHERE asset_id=? AND file_type='thumbnail'", (asset_id,))
                connection.execute(
                    """INSERT INTO thumbnail_jobs(asset_id,status,error,queued_at,updated_at)
                    VALUES(?,'queued',NULL,?,?) ON CONFLICT(asset_id) DO UPDATE SET
                    status='queued',error=NULL,queued_at=excluded.queued_at,started_at=NULL,
                    completed_at=NULL,updated_at=excluded.updated_at""",
                    (asset_id, utc_now(), utc_now()),
                )
            connection.commit()
        except Exception:
            connection.rollback()
            for source, target in reversed(moved):
                if target.exists() and not source.exists():
                    source.parent.mkdir(parents=True, exist_ok=True)
                    target.rename(source)
            raise

        database = SyncDatabase(database_path)
        for plan in plans:
            database.upsert_exif(int(plan["id"]), plan["metadata"])  # type: ignore[arg-type]
            for thumbnail in plan["thumbnails"]:  # type: ignore[union-attr]
                try:
                    thumbnail.unlink(missing_ok=True)
                except OSError:
                    pass
        for source, _ in moved:
            folder = source.parent
            while folder != root:
                try:
                    folder.rmdir()
                except OSError:
                    break
                folder = folder.parent
        database.checkpoint()
        return result
    finally:
        connection.close()
