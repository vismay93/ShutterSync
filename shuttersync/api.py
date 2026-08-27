from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Literal, Optional

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from .config import allowed_local_roots, save_allowed_local_roots
from .database import SyncDatabase
from .engine import SyncControl, destination_database, rebuild_event_suggestions, sync
from .local_network import (
    ACCESS_COOKIE, ACCESS_TTL_SECONDS, LanSessionMiddleware,
    LocalNetworkOnlyMiddleware, is_host_address, lan_access,
    local_ipv4_addresses,
)
from .network_uploads import MAX_CHUNK_SIZE, MAX_FILES_PER_SESSION, NetworkUploadStore
from .thumbnails import process_thumbnails

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "static"
REACT_FRONTEND = STATIC / "react" / "index.html"
app = FastAPI(title="ShutterSync", version="1.0.0")
app.add_middleware(LanSessionMiddleware)
app.add_middleware(LocalNetworkOnlyMiddleware)
jobs: dict[str, dict[str, object]] = {}
jobs_lock = threading.Lock()
sync_controls: dict[str, SyncControl] = {}
local_network_upload_stores: dict[Path, NetworkUploadStore] = {}
network_upload_stores_lock = threading.Lock()
logger = logging.getLogger("shuttersync.uploads")


class SyncRequest(BaseModel):
    source_type: Literal["local"] = "local"
    source_location: str = Field(min_length=1)
    destination_type: Literal["local"] = "local"
    destination_location: str = Field(min_length=1)
    camera_override: str = Field(default="", max_length=100)


class SetupRequest(BaseModel):
    volumes: list[str] = Field(min_length=1, max_length=50)


class DestinationRequest(BaseModel):
    destination_type: Literal["local"]
    destination_location: str = Field(min_length=1)


class EventCreateRequest(DestinationRequest):
    name: str = Field(min_length=1, max_length=120)
    asset_ids: list[int] = Field(min_length=1, max_length=5000)


class EventRenameRequest(DestinationRequest):
    name: str = Field(min_length=1, max_length=120)


class EventAssetsRequest(DestinationRequest):
    asset_ids: list[int] = Field(min_length=1, max_length=5000)


class SuggestionApproveRequest(EventCreateRequest):
    pass


class ArchiveRequest(DestinationRequest):
    archived: bool = True


class ThumbnailRequest(DestinationRequest):
    asset_ids: Optional[List[int]] = None
    limit: int = Field(default=500, ge=1, le=5000)


class NetworkUploadFile(BaseModel):
    path: str = Field(min_length=1, max_length=700)
    size: int = Field(gt=0)
    last_modified: int = Field(default=0, ge=0)
    mime_type: str = Field(default="application/octet-stream", max_length=200)


class NetworkUploadCreate(DestinationRequest):
    files: list[NetworkUploadFile] = Field(min_length=1, max_length=MAX_FILES_PER_SESSION)
    camera_override: str = Field(default="", max_length=100)


class NetworkUploadComplete(DestinationRequest):
    camera_override: str = Field(default="", max_length=100)


def update_job(job_id: str, values: dict[str, object]) -> None:
    with jobs_lock:
        values.setdefault("updated_at", datetime.now(timezone.utc).isoformat())
        jobs[job_id].update(values)


def job_state(job_id: str, kind: str, **values: object) -> dict[str, object]:
    now = datetime.now(timezone.utc).isoformat()
    return {
        "id": job_id, "kind": kind, "status": "queued", "stage": "queued",
        "current": 0, "total": 0, "created_at": now, "updated_at": now, **values,
    }


def allowed_local_path(value: str) -> Path:
    path = Path(value).expanduser().resolve()
    roots = allowed_local_roots()
    if not roots:
        raise ValueError("Complete first-time setup before choosing storage")
    if not any(path == root or root in path.parents for root in roots):
        raise ValueError("Folder is outside the allowed ShutterSync locations")
    return path


def network_upload_store(
    destination_type: str, destination_location: str,
) -> NetworkUploadStore:
    if destination_type != "local":
        raise ValueError("Only local and mounted storage is supported")
    destination = allowed_local_path(destination_location)
    if not destination.is_dir():
        raise ValueError(f"Destination folder does not exist: {destination}")
    root = destination / ".shuttersync" / "network-uploads"
    # Reuse one store so its per-session locks coordinate concurrent requests.
    with network_upload_stores_lock:
        store = local_network_upload_stores.get(root)
        if store is None:
            store = NetworkUploadStore(root)
            local_network_upload_stores[root] = store
        return store


def run_sync(job_id: str, request: SyncRequest) -> None:
    try:
        update_job(job_id, {"status": "running"})
        result, db_path = sync(
            **request.model_dump(), progress=lambda values: update_job(job_id, values),
            control=sync_controls[job_id],
        )
        if result.cancelled:
            update_job(job_id, {
                "status": "cancelled", "stage": "cancelled", "database": str(db_path),
                "result": result.__dict__,
            })
            return
        database = SyncDatabase(db_path)
        queued = database.enqueue_thumbnails()
        if queued:
            update_job(job_id, {"stage": "thumbnails", "current": 0, "total": queued})
            thumbnail_result = process_thumbnails(
                database, request.destination_location,
                progress=lambda values: update_job(job_id, values),
                control=sync_controls[job_id],
            )
            if thumbnail_result.get("cancelled"):
                update_job(job_id, {
                    "status": "cancelled", "stage": "cancelled", "database": str(db_path),
                    "result": result.__dict__, "thumbnail_result": thumbnail_result,
                })
                return
        update_job(job_id, {
            "status": "complete", "result": result.__dict__ if hasattr(result, "__dict__") else {
                "discovered": result.discovered, "copied": result.copied,
                "duplicates": result.duplicates, "failed": result.failed,
                "bytes_copied": result.bytes_copied, "errors": result.errors,
            }, "database": str(db_path), "stage": "complete"
        })
    except Exception as exc:
        update_job(job_id, {"status": "failed", "stage": "failed", "error": str(exc)})


def run_network_upload(
    job_id: str, session_id: str, request: NetworkUploadComplete,
    upload_store: NetworkUploadStore,
) -> None:
    try:
        update_job(job_id, {"status": "running", "stage": "assembling"})
        source_root = upload_store.assemble(
            session_id, progress=lambda values: update_job(job_id, values),
        )
        sync_request = SyncRequest(
            source_type="local", source_location=str(source_root),
            destination_type=request.destination_type,
            destination_location=request.destination_location,
            camera_override=request.camera_override,
        )
        run_sync(job_id, sync_request)
        result = jobs[job_id].get("result") or {}
        if (
            jobs[job_id].get("status") == "complete"
            and not result.get("failed")  # type: ignore[union-attr]
        ):
            upload_store.remove(session_id)
    except OSError as exc:
        logger.error("Disk error in network upload %s", job_id, exc_info=True)
        update_job(job_id, {
            "status": "failed", "stage": "failed", "error": str(exc),
            "error_type": "disk_error", "recoverable": True,
        })
    except Exception as exc:
        logger.error("Unexpected error in network upload %s", job_id, exc_info=True)
        update_job(job_id, {
            "status": "failed", "stage": "failed", "error": str(exc),
            "error_type": "internal_error", "recoverable": False,
        })


def open_database(
    destination_type: str, destination_location: str,
) -> SyncDatabase | None:
    if destination_type != "local":
        raise ValueError("Only local and mounted storage is supported")
    allowed_local_path(destination_location)
    path = destination_database(destination_type, destination_location)
    if not path.exists():
        return None
    return SyncDatabase(path)


def run_thumbnail_job(job_id: str, request: ThumbnailRequest) -> None:
    try:
        database = open_database(request.destination_type, request.destination_location)
        if database is None:
            raise ValueError("This destination does not have a ShutterSync catalog yet")
        queued = database.enqueue_thumbnails(request.asset_ids, retry_failed=True)
        update_job(job_id, {"status": "running", "stage": "thumbnails", "queued": queued, "total": queued})
        result = process_thumbnails(
            database, request.destination_location, request.limit,
            progress=lambda values: update_job(job_id, values),
            control=sync_controls[job_id],
        )
        database.checkpoint()
        status = "cancelled" if result.get("cancelled") else "complete"
        update_job(job_id, {"status": status, "stage": status, "result": result})
    except Exception as exc:
        update_job(job_id, {"status": "failed", "stage": "failed", "error": str(exc)})


@app.get("/api/health")
def health() -> dict[str, object]:
    return {"status": "ok", "version": app.version, "local_network": True}


@app.get("/api/setup")
def setup_status(request: Request) -> dict[str, object]:
    client_address = request.client.host if request.client else ""
    if not is_host_address(client_address):
        raise HTTPException(403, "Setup is available only on the host machine")
    roots = allowed_local_roots()
    return {"configured": bool(roots), "volumes": [str(root) for root in roots]}


@app.post("/api/setup")
def configure_setup(payload: SetupRequest, request: Request) -> dict[str, object]:
    client_address = request.client.host if request.client else ""
    if not is_host_address(client_address):
        raise HTTPException(403, "Setup is available only on the host machine")
    try:
        roots = save_allowed_local_roots(payload.volumes)
    except (OSError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"configured": True, "volumes": [str(root) for root in roots]}


@app.post("/api/access/invite")
def create_lan_invite(request: Request) -> dict[str, object]:
    """Create a one-use, 12-hour LAN invitation from the host machine only."""
    client_address = request.client.host if request.client else ""
    if not is_host_address(client_address):
        raise HTTPException(403, "LAN invitations can only be created on the host machine")
    addresses = local_ipv4_addresses()
    if not addresses:
        raise HTTPException(503, "No local-network address is currently available")
    token, expires_at = lan_access.issue_invite()
    port = request.url.port or int(os.environ.get("SHUTTERSYNC_PORT", "8765"))
    scheme = request.url.scheme if request.url.scheme in {"http", "https"} else "http"
    urls = [f"{scheme}://{address}:{port}/access?token={token}" for address in addresses]
    return {
        "url": urls[0], "urls": urls,
        "expires_at": datetime.fromtimestamp(expires_at, timezone.utc).isoformat(),
        "expires_in_seconds": ACCESS_TTL_SECONDS,
        "one_time": True,
    }


@app.get("/api/access/status")
def lan_access_status(request: Request) -> dict[str, object]:
    client_address = request.client.host if request.client else ""
    host = is_host_address(client_address)
    return {
        "host": host,
        "sync_source": "local" if host else "device",
        "invite_ttl_seconds": ACCESS_TTL_SECONDS,
    }


@app.get("/access")
def claim_lan_invite(
    request: Request, token: str = Query(min_length=20, max_length=200),
) -> HTMLResponse:
    """Exchange a QR invitation for an HttpOnly LAN browser session."""
    claimed = lan_access.claim(token)
    if claimed is None:
        raise HTTPException(401, "This ShutterSync invitation is invalid, expired, or already used")
    session, expires_at = claimed
    # Camera apps open the invitation as a cross-site top-level navigation.
    # A normal 303 can continue before a newly set Strict cookie is eligible,
    # producing a transient 401. Commit a tiny same-origin page first, then
    # replace it with `/` after the browser has stored the Lax session cookie.
    response = HTMLResponse(
        """<!doctype html><html><head><meta charset="utf-8">
        <meta name="viewport" content="width=device-width,initial-scale=1">
        <meta http-equiv="refresh" content="0.1;url=/">
        <title>Connecting to ShutterSync</title></head>
        <body><p>Connecting securely to ShutterSync…</p>
        <p><a href="/">Continue</a></p></body></html>""",
        status_code=200,
    )
    response.set_cookie(
        ACCESS_COOKIE, session,
        max_age=max(1, int(expires_at - time.time())),
        httponly=True, samesite="lax", secure=request.url.scheme == "https", path="/",
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'"
    return response


@app.post("/api/network-uploads", status_code=201)
async def create_network_upload(request: NetworkUploadCreate) -> dict[str, object]:
    try:
        upload_store = network_upload_store(request.destination_type, request.destination_location)
        manifest = await run_in_threadpool(
            upload_store.create_or_resume,
            [item.model_dump() for item in request.files],
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return manifest


@app.get("/api/network-uploads/{session_id}")
def network_upload_status(
    session_id: str, destination_type: str, destination_location: str,
) -> dict[str, object]:
    try:
        return network_upload_store(destination_type, destination_location).load(session_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.put("/api/network-uploads/{session_id}/files/{file_id}/chunks/{chunk_index}")
async def upload_network_chunk(
    session_id: str, file_id: str, chunk_index: int, request: Request,
    destination_type: str, destination_location: str,
) -> dict[str, object]:
    try:
        content_length = int(request.headers.get("content-length", "0") or 0)
    except ValueError as exc:
        raise HTTPException(400, "Invalid Content-Length") from exc
    if content_length > MAX_CHUNK_SIZE:
        raise HTTPException(413, "Upload chunk is too large")
    content = await request.body()
    if len(content) > MAX_CHUNK_SIZE:
        raise HTTPException(413, "Upload chunk is too large")
    started = time.monotonic()
    try:
        result = await run_in_threadpool(
            network_upload_store(destination_type, destination_location).put_chunk,
            session_id, file_id, chunk_index, content,
            request.headers.get("X-Chunk-Checksum", request.headers.get("X-Chunk-SHA256", "")),
        )
        elapsed = max(time.monotonic() - started, 0.001)
        logger.info(
            "Upload chunk complete: session=%s file=%s chunk=%s size=%s elapsed=%.2fs rate=%.1f MB/s",
            session_id, file_id, chunk_index, len(content), elapsed,
            len(content) / (1024 * 1024) / elapsed,
        )
        return result
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception:
        logger.warning(
            "Upload chunk failed: session=%s file=%s chunk=%s size=%s",
            session_id, file_id, chunk_index, len(content), exc_info=True,
        )
        raise


@app.get("/api/network-uploads/{session_id}/files/{file_id}/chunks/{chunk_index}")
def network_upload_chunk_status(
    session_id: str, file_id: str, chunk_index: int,
    destination_type: str, destination_location: str,
) -> dict[str, object]:
    try:
        return network_upload_store(destination_type, destination_location).chunk_status(
            session_id, file_id, chunk_index,
        )
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.get("/api/network-uploads/{session_id}/files/{file_id}/status")
def network_upload_file_status(
    session_id: str, file_id: str,
    destination_type: str, destination_location: str,
) -> dict[str, object]:
    try:
        return network_upload_store(destination_type, destination_location).file_status(
            session_id, file_id,
        )
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.post("/api/network-uploads/{session_id}/complete", status_code=202)
def complete_network_upload(
    session_id: str, request: NetworkUploadComplete, background_tasks: BackgroundTasks,
) -> dict[str, str]:
    try:
        upload_store = network_upload_store(request.destination_type, request.destination_location)
        # Disk I/O and receipt scanning happen outside the process-wide job lock.
        manifest = upload_store.load(session_id)
        existing = str(manifest.get("job_id") or "")
        with jobs_lock:
            if existing and existing in jobs and jobs[existing].get("status") not in {"failed", "cancelled"}:
                return {"job_id": existing}
        job_id = uuid.uuid4().hex
        claim = upload_store.claim_completion(
            session_id, job_id, reclaim_from=existing or None,
        )
        if not claim["claimed"]:
            return {"job_id": str(claim["job_id"])}
        with jobs_lock:
            jobs[job_id] = job_state(
                job_id, "network_sync", stage="assembling",
                destination_type=request.destination_type,
                destination_location=request.destination_location,
            )
            sync_controls[job_id] = SyncControl()
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    background_tasks.add_task(run_network_upload, job_id, session_id, request, upload_store)
    return {"job_id": job_id}


@app.delete("/api/network-uploads/{session_id}", status_code=204, response_class=Response)
def delete_network_upload(
    session_id: str, destination_type: str, destination_location: str,
) -> Response:
    try:
        network_upload_store(destination_type, destination_location).remove(session_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return Response(status_code=204)


@app.get("/api/browse")
def browse(path: str = Query(default="")) -> dict[str, object]:
    if not path:
        return {
            "path": "Allowed locations", "parent": "",
            "folders": [
                {"name": root.name or str(root), "path": str(root), "type": "folder"}
                for root in allowed_local_roots() if root.is_dir()
            ],
        }
    try:
        folder = allowed_local_path(path)
    except ValueError as exc:
        raise HTTPException(403, str(exc)) from exc
    if not folder.is_dir():
        raise HTTPException(404, "Folder not found")
    try:
        children = [
            {"name": child.name, "path": str(child), "type": "folder"}
            for child in sorted(folder.iterdir(), key=lambda item: item.name.lower())
            if child.is_dir() and not child.name.startswith(".")
        ]
    except PermissionError as exc:
        raise HTTPException(403, "This folder is not readable") from exc
    parent = folder.parent
    if not any(parent == root or root in parent.parents for root in allowed_local_roots()):
        parent_value = ""
    else:
        parent_value = str(parent)
    return {"path": str(folder), "parent": parent_value, "folders": children[:200]}


@app.post("/api/sync", status_code=202)
def start_sync(
    request: SyncRequest, background_tasks: BackgroundTasks, http_request: Request,
) -> dict[str, str]:
    client_address = http_request.client.host if http_request.client else ""
    if not is_host_address(client_address):
        raise HTTPException(
            403, "QR-connected devices can upload only from This device",
        )
    if request.destination_type == "local":
        try:
            allowed_local_path(request.destination_location)
            allowed_local_path(request.source_location)
        except ValueError as exc:
            raise HTTPException(403, str(exc)) from exc
    if request.source_type == "local" and request.destination_type == "local":
        source = Path(request.source_location).expanduser().resolve()
        destination = Path(request.destination_location).expanduser().resolve()
        if source == destination or source in destination.parents:
            raise HTTPException(400, "Destination must not be inside the source folder")
    job_id = uuid.uuid4().hex
    jobs[job_id] = job_state(
        job_id, "sync", destination_type=request.destination_type,
        destination_location=request.destination_location,
    )
    sync_controls[job_id] = SyncControl()
    background_tasks.add_task(run_sync, job_id, request)
    return {"job_id": job_id}


@app.get("/api/jobs/{job_id}")
def job(job_id: str) -> dict[str, object]:
    if job_id not in jobs:
        raise HTTPException(404, "Sync job not found")
    return jobs[job_id]


def visible_activity_runs(
    runs: list[dict[str, object]], limit: int = 30,
) -> list[dict[str, object]]:
    """Keep real bulk uploads while hiding legacy per-file staging runs."""
    visible: list[dict[str, object]] = []
    marker = "/.shuttersync/network-uploads/"
    for source in runs:
        item = dict(source)
        location = str(item.get("source_location") or "").replace("\\", "/")
        if marker in location:
            staging_path = location.split(marker, 1)[1]
            # Older upload code synchronized each received file from a private
            # processing/<file-id> directory. Those are implementation details,
            # but a session's files directory is the genuine completed bulk run.
            if "/processing/" in f"/{staging_path}":
                continue
            if staging_path.endswith("/files"):
                item["source_type"] = "device"
        visible.append(item)
        if len(visible) >= limit:
            break
    return visible


@app.get("/api/activity")
def activity(
    destination_type: str, destination_location: str,
) -> dict[str, object]:
    try:
        database = open_database(destination_type, destination_location)
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc
    with jobs_lock:
        matching_jobs = (
            dict(item) for item in jobs.values()
            if item.get("destination_type") == destination_type
            and item.get("destination_location") == destination_location
        )
        active_and_recent = sorted(
            matching_jobs,
            key=lambda item: str(item.get("created_at") or item.get("updated_at") or ""),
            reverse=True,
        )
        # A completed network job is represented durably by its aggregate
        # device sync_run. Keep active/failed jobs, but avoid showing the same
        # completed bulk upload twice in Activity.
        active_and_recent = [
            item for item in active_and_recent
            if not (item.get("kind") == "network_sync" and item.get("status") == "complete")
        ][:30]
    runs = database.recent_runs(limit=200) if database else []
    # Hide only legacy per-file processing records. The previous blanket
    # network-uploads filter also removed real completed bulk runs, making the
    # durable history appear frozen at the last ordinary folder sync.
    bulk_runs = visible_activity_runs(runs)
    return {"jobs": active_and_recent, "sync_runs": bulk_runs}


@app.post("/api/jobs/{job_id}/pause")
def pause_job(job_id: str) -> dict[str, object]:
    if job_id not in jobs or job_id not in sync_controls:
        raise HTTPException(404, "Sync job not found")
    if jobs[job_id].get("status") not in {"queued", "running"}:
        raise HTTPException(409, "Only an active sync can be paused")
    sync_controls[job_id].pause()
    update_job(job_id, {"status": "paused"})
    return jobs[job_id]


@app.post("/api/jobs/{job_id}/resume")
def resume_job(job_id: str) -> dict[str, object]:
    if job_id not in jobs or job_id not in sync_controls:
        raise HTTPException(404, "Sync job not found")
    if jobs[job_id].get("status") != "paused":
        raise HTTPException(409, "This sync is not paused")
    sync_controls[job_id].resume()
    update_job(job_id, {"status": "running"})
    return jobs[job_id]


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str) -> dict[str, object]:
    if job_id not in jobs or job_id not in sync_controls:
        raise HTTPException(404, "Sync job not found")
    if jobs[job_id].get("status") not in {"queued", "running", "paused"}:
        raise HTTPException(409, "This sync is no longer active")
    sync_controls[job_id].cancel()
    update_job(job_id, {"status": "cancelling", "stage": "cancelling"})
    return jobs[job_id]


@app.get("/api/library")
def library(destination_type: str, destination_location: str) -> dict[str, object]:
    try:
        database = open_database(destination_type, destination_location)
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc
    if database is None:
        return {"summary": {"files": 0, "bytes": 0, "runs": 0}, "files": []}
    return {
        "summary": database.summary(), "files": database.recent_files(),
    }


@app.get("/api/gallery")
def gallery(
    destination_type: str, destination_location: str,
    query: str = "", camera: list[str] = Query(default=[]), date_from: str = "", date_to: str = "",
    media_kind: Literal["", "raw", "processed", "video"] = "",
    archived: bool = False, limit: int = Query(default=250, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict[str, object]:
    try:
        database = open_database(destination_type, destination_location)
    except Exception as exc:
        raise HTTPException(400, str(exc)) from exc
    if database is None:
        return {"summary": {"files": 0, "bytes": 0, "runs": 0}, "sections": [], "cameras": []}
    files = database.gallery_files(
        query, camera, date_from, date_to, archived, limit + 1, offset, media_kind,
    )
    has_more = len(files) > limit
    files = files[:limit]
    sections: dict[str, dict[str, object]] = {}
    for item in files:
        if item.get("event_id"):
            key = f"event:{item['event_id']}"
            title = str(item["event_name"])
            section = {
                "id": key, "kind": "event", "event_id": item["event_id"], "title": title,
                "date_label": f"{item['event_start_date']} – {item['event_end_date']}", "assets": [],
            }
        else:
            month = str(item.get("captured_at") or "Unknown")[:7]
            key = f"month:{month}"
            section = {"id": key, "kind": "month", "title": month, "date_label": month, "assets": []}
        sections.setdefault(key, section)["assets"].append(item)  # type: ignore[union-attr]
    return {
        "summary": database.summary(), "sections": list(sections.values()),
        "cameras": database.cameras(), "thumbnails": database.thumbnail_summary(),
        "offset": offset, "next_offset": offset + len(files), "has_more": has_more,
    }


@app.get("/api/event-suggestions")
def event_suggestions(
    destination_type: str, destination_location: str,
) -> dict[str, object]:
    database = open_database(destination_type, destination_location)
    if database:
        rebuild_event_suggestions(database)
        database.checkpoint()
    return {"suggestions": database.event_suggestions() if database else []}


@app.post("/api/event-suggestions/{suggestion_id}/approve", status_code=201)
def approve_event_suggestion(
    suggestion_id: str, request: SuggestionApproveRequest,
) -> dict[str, object]:
    database = open_database(request.destination_type, request.destination_location)
    if database is None:
        raise HTTPException(404, "ShutterSync catalog not found")
    try:
        event = database.approve_event_suggestion(
            suggestion_id, uuid.uuid4().hex, request.name.strip(), request.asset_ids,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if event is None:
        raise HTTPException(404, "Pending event suggestion not found")
    database.checkpoint()
    return event


@app.post("/api/event-suggestions/{suggestion_id}/dismiss")
def dismiss_event_suggestion(
    suggestion_id: str, request: DestinationRequest,
) -> dict[str, object]:
    database = open_database(request.destination_type, request.destination_location)
    if database is None or not database.dismiss_event_suggestion(suggestion_id):
        raise HTTPException(404, "Pending event suggestion not found")
    database.checkpoint()
    return {"id": suggestion_id, "status": "dismissed"}


@app.post("/api/events", status_code=201)
def create_event(request: EventCreateRequest) -> dict[str, object]:
    database = open_database(request.destination_type, request.destination_location)
    if database is None:
        raise HTTPException(404, "ShutterSync catalog not found")
    assets = [database.asset(asset_id) for asset_id in request.asset_ids]
    if any(asset is None for asset in assets):
        raise HTTPException(404, "One or more assets were not found")
    dates = sorted(str(asset["captured_at"])[:10] for asset in assets if asset)  # type: ignore[index]
    event_id = uuid.uuid4().hex
    database.create_event(event_id, request.name.strip(), dates[0], dates[-1], request.asset_ids)
    database.checkpoint()
    return {"id": event_id, "name": request.name.strip(), "start_date": dates[0], "end_date": dates[-1]}


@app.get("/api/events")
def list_events(
    destination_type: str, destination_location: str,
) -> dict[str, object]:
    database = open_database(destination_type, destination_location)
    return {"events": database.events() if database else []}


@app.post("/api/events/{event_id}/assets")
def move_event_assets(event_id: str, request: EventAssetsRequest) -> dict[str, object]:
    database = open_database(request.destination_type, request.destination_location)
    if database is None:
        raise HTTPException(404, "ShutterSync catalog not found")
    try:
        event = database.move_assets_to_event(event_id, request.asset_ids)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if event is None:
        raise HTTPException(404, "Event not found")
    database.checkpoint()
    return event


@app.patch("/api/events/{event_id}")
def rename_event(event_id: str, request: EventRenameRequest) -> dict[str, object]:
    database = open_database(request.destination_type, request.destination_location)
    if database is None or not database.rename_event(event_id, request.name.strip()):
        raise HTTPException(404, "Event not found")
    database.checkpoint()
    return {"id": event_id, "name": request.name.strip()}


@app.patch("/api/assets/{asset_id}/archive")
def archive_asset(asset_id: int, request: ArchiveRequest) -> dict[str, object]:
    database = open_database(request.destination_type, request.destination_location)
    if database is None or not database.set_archived(asset_id, request.archived):
        raise HTTPException(404, "Asset not found")
    database.checkpoint()
    return {"id": asset_id, "archived": request.archived}


@app.post("/api/thumbnails/start", status_code=202)
def start_thumbnails(request: ThumbnailRequest, background_tasks: BackgroundTasks) -> dict[str, str]:
    job_id = uuid.uuid4().hex
    jobs[job_id] = job_state(
        job_id, "thumbnails", destination_type=request.destination_type,
        destination_location=request.destination_location,
    )
    sync_controls[job_id] = SyncControl()
    background_tasks.add_task(run_thumbnail_job, job_id, request)
    return {"job_id": job_id}


def asset_response(
    asset_id: int, file_type: str, destination_type: str, destination_location: str,
) -> FileResponse:
    database = open_database(destination_type, destination_location)
    if database is None:
        raise HTTPException(404, "ShutterSync catalog not found")
    asset = database.asset(asset_id)
    if asset is None:
        raise HTTPException(404, "Asset not found")
    if file_type == "thumbnail":
        path_value = asset.get("thumbnail_path")
        media_type = "image/jpeg"
        filename = f"{asset_id}.jpg"
    else:
        path_value = asset.get("destination_path")
        media_type = str(asset.get("mime_type") or "application/octet-stream")
        filename = str(asset.get("file_name") or asset_id)
    if not path_value:
        raise HTTPException(404, "Thumbnail has not been generated yet")
    local_path = Path(str(path_value))
    if not local_path.is_file():
        raise HTTPException(404, "Media file is unavailable")
    return FileResponse(local_path, media_type=media_type, filename=None)


@app.get("/api/assets/{asset_id}/thumbnail")
def asset_thumbnail(
    asset_id: int, destination_type: str, destination_location: str,
) -> FileResponse:
    return asset_response(asset_id, "thumbnail", destination_type, destination_location)


@app.get("/api/assets/{asset_id}/content")
def asset_content(
    asset_id: int, destination_type: str, destination_location: str,
) -> FileResponse:
    return asset_response(asset_id, "content", destination_type, destination_location)


@app.get("/api/assets/{asset_id}/metadata")
def asset_metadata(
    asset_id: int, destination_type: str, destination_location: str,
) -> dict[str, object]:
    database = open_database(destination_type, destination_location)
    metadata = database.asset_metadata(asset_id) if database else None
    if metadata is None:
        raise HTTPException(404, "Asset not found")
    return metadata


@app.get("/api/library/search")
def library_search(
    destination_type: str, destination_location: str, query: str = "", camera: str = "",
    file_format: str = "", media_role: str = "", date_from: str = "", date_to: str = "",
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, object]:
    try:
        allowed_local_path(destination_location)
    except ValueError as exc:
        raise HTTPException(403, str(exc)) from exc
    path = destination_database(destination_type, destination_location)
    if not path.exists():
        return {"files": []}
    return {"files": SyncDatabase(path).search_files(
        query=query, camera=camera, file_format=file_format, media_role=media_role,
        date_from=date_from, date_to=date_to, limit=limit,
    )}


@app.get("/")
def index() -> FileResponse:
    if not REACT_FRONTEND.is_file():
        raise HTTPException(503, "Frontend is not built. Run `npm run build` in frontend/.")
    return FileResponse(REACT_FRONTEND)


app.mount("/static", StaticFiles(directory=STATIC), name="static")
