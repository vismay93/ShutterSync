from __future__ import annotations

import json
import os
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = Path(os.environ.get("SHUTTERSYNC_ENV_FILE", ROOT / ".env")).expanduser()
ALLOWED_VOLUMES_KEY = "SHUTTERSYNC_ALLOWED_VOLUMES"


def _env_file_value(key: str) -> str:
    try:
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return ""
    prefix = f"{key}="
    for line in lines:
        if line.startswith(prefix):
            return line[len(prefix):].strip()
    return ""


def allowed_local_roots() -> tuple[Path, ...]:
    """Return configured storage roots without shipping machine-specific defaults."""
    raw = os.environ.get(ALLOWED_VOLUMES_KEY) or _env_file_value(ALLOWED_VOLUMES_KEY)
    if not raw:
        return ()
    try:
        values = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{ALLOWED_VOLUMES_KEY} must be a JSON list of paths") from exc
    if not isinstance(values, list):
        raise ValueError(f"{ALLOWED_VOLUMES_KEY} must be a JSON list of paths")
    return tuple(Path(str(value)).expanduser().resolve() for value in values if str(value).strip())


def save_allowed_local_roots(values: list[str]) -> tuple[Path, ...]:
    roots: list[Path] = []
    for value in values:
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise ValueError(f"Use an absolute path: {value}")
        resolved = path.resolve()
        if not resolved.is_dir():
            raise ValueError(f"Folder does not exist: {value}")
        if resolved not in roots:
            roots.append(resolved)
    if not roots:
        raise ValueError("Add at least one folder or mounted volume")

    try:
        existing = ENV_FILE.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        existing = []
    prefix = f"{ALLOWED_VOLUMES_KEY}="
    lines = [line for line in existing if not line.startswith(prefix)]
    lines.append(f"{prefix}{json.dumps([str(path) for path in roots])}")
    ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        ENV_FILE.chmod(0o600)
    except OSError:
        pass
    os.environ[ALLOWED_VOLUMES_KEY] = json.dumps([str(path) for path in roots])
    return tuple(roots)
