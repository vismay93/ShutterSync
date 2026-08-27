from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

LocationType = Literal["local"]


@dataclass
class MediaItem:
    id: str
    name: str
    size: int
    modified_at: datetime
    source_path: str
    local_path: Path | None = None
    mime_type: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    captured_at: datetime | None = None
    camera: str | None = None
    live_photo_pair_id: str | None = None
    media_role: str = "original"


@dataclass
class SyncResult:
    discovered: int = 0
    copied: int = 0
    duplicates: int = 0
    failed: int = 0
    bytes_copied: int = 0
    errors: list[str] = field(default_factory=list)
    cancelled: bool = False
