from __future__ import annotations

import subprocess
from io import BytesIO
from pathlib import Path
from typing import Callable

from PIL import Image, ImageOps

from .database import SyncDatabase
from .engine import SyncCancelled, SyncControl
from .metadata import HEIF_EXTENSIONS, RAW_EXTENSIONS, VIDEO_EXTENSIONS, extract_metadata

ThumbnailProgress = Callable[[dict[str, object]], None]


def render_thumbnail(source: Path, target: Path, max_size: int = 640) -> None:
    """Render a browser-friendly JPEG for an image, RAW file, or video."""
    target.parent.mkdir(parents=True, exist_ok=True)
    suffix = source.suffix.lower()
    if suffix in RAW_EXTENSIONS:
        try:
            import rawpy
        except ImportError as exc:
            raise RuntimeError("RAW thumbnails require the rawpy package") from exc
        with rawpy.imread(str(source)) as raw:
            try:
                embedded = raw.extract_thumb()
                if embedded.format == rawpy.ThumbFormat.JPEG:
                    with Image.open(BytesIO(embedded.data)) as preview:
                        image = preview.convert("RGB")
                else:
                    image = Image.fromarray(embedded.data).convert("RGB")
            except (rawpy.LibRawNoThumbnailError, rawpy.LibRawUnsupportedThumbnailError):
                pixels = raw.postprocess(
                    use_camera_wb=True, half_size=True, no_auto_bright=True,
                    output_bps=8, demosaic_algorithm=rawpy.DemosaicAlgorithm.LINEAR,
                )
                image = Image.fromarray(pixels).convert("RGB")
    elif suffix in VIDEO_EXTENSIONS:
        subprocess.run(
            [
                "ffmpeg", "-loglevel", "error", "-y", "-ss", "00:00:01",
                "-i", str(source), "-frames:v", "1",
                "-vf", f"scale='min({max_size},iw)':-2", str(target),
            ],
            capture_output=True, text=True, timeout=120, check=True,
        )
        return
    else:
        with Image.open(source) as opened:
            # JPEG decoders can discard unneeded DCT levels before allocating pixels.
            # This avoids decoding a 24–60 MP image just to produce a 640 px tile.
            if suffix in {".jpg", ".jpeg"}:
                opened.draft("RGB", (max_size, max_size))
            image = ImageOps.exif_transpose(opened)
            image.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
            if image.mode != "RGB":
                converted = image.convert("RGB")
                if image is not opened:
                    image.close()
                image = converted
            image.save(target, "JPEG", quality=82, subsampling="4:2:0")
            if image is not opened:
                image.close()
            return

    image = ImageOps.exif_transpose(image).convert("RGB")
    image.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
    image.save(target, "JPEG", quality=84, optimize=True)
    image.close()


def process_thumbnails(
    database: SyncDatabase, destination_location: str, limit: int = 500,
    progress: ThumbnailProgress | None = None,
    control: SyncControl | None = None,
) -> dict[str, int]:
    control = control or SyncControl()
    database.recover_interrupted_thumbnails()
    jobs = database.pending_thumbnails(limit)
    complete = failed = 0
    local_thumbnail_dir = Path(destination_location).expanduser().resolve() / ".shuttersync" / "thumbnails"
    try:
        for index, job in enumerate(jobs):
            control.checkpoint()
            asset_id = int(job["asset_id"])
            database.mark_thumbnail_running(asset_id)
            try:
                destination_path = str(job["destination_path"])
                source = Path(destination_path)
                rendered = local_thumbnail_dir / f"{asset_id}.jpg"
                render_thumbnail(source, rendered)
                if source.suffix.lower() in HEIF_EXTENSIONS and str(job.get("camera") or "").casefold() == "unknown camera":
                    metadata, captured_at, camera = extract_metadata(source)
                    database.repair_asset_metadata(
                        asset_id, camera, captured_at.isoformat(), metadata,
                        str(metadata.get("mime_type") or "image/heic"),
                    )
                    database.upsert_exif(asset_id, metadata)
                stored_path = str(rendered)
                database.record_asset_file(
                    asset_id, "thumbnail", stored_path, "local", "image/jpeg",
                    rendered.stat().st_size, "", None,
                )
                database.finish_thumbnail(asset_id)
                complete += 1
            except Exception as exc:
                database.finish_thumbnail(asset_id, str(exc))
                failed += 1
            if progress:
                progress({
                    "stage": "thumbnails", "current": index + 1, "total": len(jobs),
                    "file": job["file_name"], "complete": complete, "failed": failed,
                })
    except SyncCancelled:
        database.recover_interrupted_thumbnails()
        return {"total": len(jobs), "complete": complete, "failed": failed, "cancelled": 1}
    return {"total": len(jobs), "complete": complete, "failed": failed, "cancelled": 0}
