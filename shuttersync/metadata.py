from __future__ import annotations

import json
import mimetypes
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import ExifTags, Image

RAW_EXTENSIONS = {".arw", ".nef", ".dng"}
HEIF_EXTENSIONS = {".heic", ".heif", ".hif"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".gif"} | HEIF_EXTENSIONS | RAW_EXTENSIONS
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm", ".3gp"}
MEDIA_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS
RAW_MIME_TYPES = {
    ".arw": "image/x-sony-arw", ".nef": "image/x-nikon-nef",
    ".dng": "image/x-adobe-dng",
}
HEIF_MIME_TYPES = {".heic": "image/heic", ".heif": "image/heif", ".hif": "image/heif"}
IMAGE_MIME_TYPES = {**RAW_MIME_TYPES, **HEIF_MIME_TYPES}


def _parse_exif_date(value: object) -> datetime | None:
    if not value:
        return None
    text = str(value)
    for pattern in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, pattern).replace(tzinfo=None)
        except ValueError:
            continue
    return None


def _extract_with_exiftool(path: Path) -> dict[str, Any]:
    process = subprocess.run(
        [
            "exiftool", "-json", "-n", "-Make", "-Model", "-LensModel",
            "-DateTimeOriginal", "-ModifyDate", "-Orientation", "-ImageWidth",
            "-ImageHeight", "-GPSLatitude", "-GPSLongitude", "-FileType",
            "-FNumber", "-ExposureTime", "-ISO", "-FocalLength", str(path),
        ],
        capture_output=True, text=True, timeout=20, check=True,
    )
    values = json.loads(process.stdout)
    return values[0] if values else {}


def _extract_raw_with_exifread(path: Path) -> dict[str, Any]:
    import exifread

    with path.open("rb") as stream:
        tags = exifread.process_file(stream, details=False)

    def text(name: str) -> str | None:
        value = tags.get(name)
        return str(value).strip() if value is not None else None

    def number(name: str) -> int | None:
        value = tags.get(name)
        if value is None:
            return None
        values = getattr(value, "values", None)
        candidate = values[0] if values else value
        try:
            return int(candidate)
        except (TypeError, ValueError):
            return None

    return {
        key: value for key, value in {
            "Make": text("Image Make"),
            "Model": text("Image Model"),
            "LensModel": text("EXIF LensModel"),
            "DateTimeOriginal": text("EXIF DateTimeOriginal"),
            "DateTime": text("Image DateTime"),
            "Orientation": text("Image Orientation"),
            "width": number("EXIF ExifImageWidth") or number("Image ImageWidth"),
            "height": number("EXIF ExifImageLength") or number("Image ImageLength"),
            "FNumber": text("EXIF FNumber"),
            "ExposureTime": text("EXIF ExposureTime"),
            "ISO": number("EXIF ISOSpeedRatings") or number("EXIF PhotographicSensitivity"),
            "FocalLength": text("EXIF FocalLength"),
            "format": path.suffix[1:].upper(),
        }.items() if value is not None
    }


def _clean_text(value: object) -> str:
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    return str(value or "").replace("\x00", "").strip()


def _camera_label(metadata: dict[str, Any]) -> str:
    make = _clean_text(metadata.get("Make") or metadata.get("DeviceManufacturer"))
    model = _clean_text(metadata.get("Model") or metadata.get("DeviceModelName"))
    if make and model and model.casefold().startswith(make.casefold()):
        return model
    return " ".join(value for value in (make, model) if value) or "Unknown camera"


def _extract_with_pillow(path: Path) -> dict[str, Any]:
    with Image.open(path) as image:
        metadata: dict[str, Any] = {"width": image.width, "height": image.height, "format": image.format}
        exif = image.getexif()
        readable = {ExifTags.TAGS.get(key, str(key)): value for key, value in exif.items()}
        # Date/lens fields often live in the nested Exif IFD rather than the top-level IFD.
        try:
            exif_ifd = exif.get_ifd(ExifTags.IFD.Exif)
            readable.update({ExifTags.TAGS.get(key, str(key)): value for key, value in exif_ifd.items()})
        except (AttributeError, KeyError, TypeError):
            pass
        for key in (
            "Make", "Model", "LensModel", "DateTime", "DateTimeOriginal", "ModifyDate", "Orientation",
            "FNumber", "ExposureTime", "ISOSpeedRatings", "PhotographicSensitivity", "FocalLength",
        ):
            if key in readable:
                metadata[key] = readable[key]
        if "ISO" not in metadata:
            metadata["ISO"] = metadata.get("ISOSpeedRatings") or metadata.get("PhotographicSensitivity")
        return metadata


def extract_metadata(path: Path) -> tuple[dict[str, Any], datetime, str]:
    fallback_date = datetime.fromtimestamp(path.stat().st_mtime)
    mime_type = IMAGE_MIME_TYPES.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    metadata: dict[str, Any] = {}
    captured_at: datetime | None = None
    camera = "Unknown camera"

    if path.suffix.lower() in IMAGE_EXTENSIONS:
        pillow_error = False
        try:
            metadata.update(_extract_with_pillow(path))
        except (OSError, ValueError):
            pillow_error = True

        if path.suffix.lower() in RAW_EXTENSIONS:
            try:
                metadata.update(_extract_raw_with_exifread(path))
            except (ImportError, OSError, ValueError):
                pass

        # ExifTool is preferred for RAW and is a fallback when Pillow cannot expose camera tags.
        if path.suffix.lower() in RAW_EXTENSIONS or _camera_label(metadata) == "Unknown camera":
            try:
                external = _extract_with_exiftool(path)
                metadata.update({key: value for key, value in external.items() if key != "SourceFile"})
                metadata["width"] = external.get("ImageWidth") or metadata.get("width")
                metadata["height"] = external.get("ImageHeight") or metadata.get("height")
                metadata["format"] = external.get("FileType") or metadata.get("format") or path.suffix[1:].upper()
            except (FileNotFoundError, subprocess.SubprocessError, json.JSONDecodeError, IndexError):
                if path.suffix.lower() in RAW_EXTENSIONS and _camera_label(metadata) == "Unknown camera":
                    metadata["metadata_warning"] = "Install ExifTool for complete RAW metadata extraction"

        if pillow_error and not metadata:
            metadata["metadata_warning"] = "Image metadata could not be decoded"
        captured_at = _parse_exif_date(
            metadata.get("DateTimeOriginal") or metadata.get("DateTime") or metadata.get("ModifyDate")
        )
        camera = _camera_label(metadata)
    elif path.suffix.lower() in VIDEO_EXTENSIONS:
        try:
            process = subprocess.run(
                ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", str(path)],
                capture_output=True, text=True, timeout=20, check=True,
            )
            probe = json.loads(process.stdout)
            video = next((stream for stream in probe.get("streams", []) if stream.get("codec_type") == "video"), {})
            tags = probe.get("format", {}).get("tags", {})
            metadata.update({
                "width": video.get("width"), "height": video.get("height"),
                "duration": probe.get("format", {}).get("duration"),
                "codec": video.get("codec_name"),
            })
            captured_at = _parse_exif_date(tags.get("creation_time"))
            camera = tags.get("com.apple.quicktime.model", camera)
        except (FileNotFoundError, subprocess.SubprocessError, json.JSONDecodeError):
            metadata["metadata_warning"] = "Install ffprobe for complete video metadata"

    metadata["mime_type"] = mime_type
    return metadata, captured_at or fallback_date, camera
