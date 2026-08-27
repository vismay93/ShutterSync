from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import asyncio
import hashlib
import os
import sqlite3
import threading
import time

from PIL import Image

from shuttersync.database import SyncDatabase
from shuttersync.engine import (
    SyncControl, build_event_periods, harmonize_live_photo_metadata,
    rebuild_event_suggestions, sync,
)
from shuttersync.models import MediaItem
from shuttersync.local_network import (
    ACCESS_COOKIE, LanAccessManager, LanSessionMiddleware,
    LocalNetworkOnlyMiddleware, is_local_network_address,
)
from shuttersync.network_uploads import CHUNK_SIZE, NetworkUploadStore, safe_relative_path
from shuttersync.metadata import extract_metadata
from shuttersync.repair import repair_single_day_events, reprocess_heic_files
from shuttersync.storage import LocalStorage, hash_file
from shuttersync.thumbnails import process_thumbnails, render_thumbnail
from run import access_urls


class SyncEngineTests(TestCase):
    def test_local_env_stores_first_run_volume_allowlist(self):
        from shuttersync import config

        with TemporaryDirectory() as temporary, patch.dict(os.environ, {}, clear=False):
            root = Path(temporary)
            env_file = root / ".env"
            os.environ.pop(config.ALLOWED_VOLUMES_KEY, None)
            with patch.object(config, "ENV_FILE", env_file):
                saved = config.save_allowed_local_roots([str(root), str(root)])

                self.assertEqual(saved, (root.resolve(),))
                self.assertEqual(config.allowed_local_roots(), saved)
                self.assertIn(config.ALLOWED_VOLUMES_KEY, env_file.read_text())
                self.assertEqual(env_file.stat().st_mode & 0o777, 0o600)

    def test_retired_cloud_and_ai_routes_are_not_exposed(self):
        from shuttersync.api import app

        routes = {getattr(route, "path", "") for route in app.routes}
        self.assertFalse(any(path.startswith("/api/google") for path in routes))
        self.assertFalse(any(path.startswith("/api/processing") for path in routes))

    def test_activity_history_keeps_bulk_device_runs_and_hides_legacy_per_file_runs(self):
        from shuttersync.api import visible_activity_runs

        runs = [
            {
                "id": 47,
                "source_type": "local",
                "source_location": "/Photos/.shuttersync/network-uploads/session-new/files",
                "finished_at": "2026-08-13T08:52:43+00:00",
            },
            {
                "id": 46,
                "source_type": "local",
                "source_location": "/Photos/.shuttersync/network-uploads/session-old/processing/file-id",
                "finished_at": "2026-08-12T14:54:40+00:00",
            },
            {
                "id": 10,
                "source_type": "local",
                "source_location": "/Photos/downloads/Tokyo",
                "finished_at": "2026-08-07T10:38:58+00:00",
            },
        ]

        visible = visible_activity_runs(runs)

        self.assertEqual([item["id"] for item in visible], [47, 10])
        self.assertEqual(visible[0]["source_type"], "device")

    def test_server_accepts_only_loopback_and_local_network_peers(self):
        for address in (
            "127.0.0.1", "10.20.30.40", "172.16.0.1", "172.31.255.254",
            "192.168.1.11", "169.254.20.1", "::1", "fd12:3456::1", "fe80::1%en0",
            "::ffff:192.168.1.11",
        ):
            with self.subTest(address=address):
                self.assertTrue(is_local_network_address(address))
        for address in (
            "8.8.8.8", "1.1.1.1", "172.15.255.255", "172.32.0.1",
            "100.64.0.1", "203.0.113.5", "2001:4860:4860::8888", "testclient", "",
        ):
            with self.subTest(address=address):
                self.assertFalse(is_local_network_address(address))

    def test_local_network_middleware_rejects_public_peer_before_routing(self):
        routed: list[str] = []

        async def downstream(scope, receive, send):
            routed.append(str(scope["client"][0]))

        async def request_from(address: str):
            messages = []

            async def receive():
                return {"type": "http.request", "body": b""}

            async def send(message):
                messages.append(message)

            await LocalNetworkOnlyMiddleware(downstream)(
                {"type": "http", "client": (address, 50000)}, receive, send,
            )
            return messages

        public_messages = asyncio.run(request_from("8.8.8.8"))
        local_messages = asyncio.run(request_from("192.168.1.11"))
        self.assertEqual(public_messages[0]["status"], 403)
        self.assertEqual(local_messages, [])
        self.assertEqual(routed, ["192.168.1.11"])

    def test_lan_invitation_is_one_use_and_session_expires_at_twelve_hours(self):
        manager = LanAccessManager(ttl_seconds=12 * 60 * 60)
        token, expiry = manager.issue_invite(now=1000)

        claimed = manager.claim(token, now=1001)

        self.assertIsNotNone(claimed)
        session, session_expiry = claimed
        self.assertEqual(expiry, 1000 + 12 * 60 * 60)
        self.assertEqual(session_expiry, expiry)
        self.assertTrue(manager.valid_session(session, now=expiry - 1))
        self.assertFalse(manager.valid_session(session, now=expiry))
        self.assertIsNone(manager.claim(token, now=1002))

    def test_lan_claim_commits_lax_httponly_cookie_before_same_origin_handoff(self):
        from starlette.requests import Request
        from shuttersync.api import claim_lan_invite
        from shuttersync.local_network import lan_access

        token, _ = lan_access.issue_invite()
        request = Request({
            "type": "http", "method": "GET", "scheme": "http",
            "path": "/access", "query_string": b"", "headers": [],
            "server": ("192.168.1.10", 8765), "client": ("192.168.1.11", 50000),
        })

        response = claim_lan_invite(request, token)
        cookie = response.headers["set-cookie"]

        self.assertEqual(response.status_code, 200)
        self.assertIn('http-equiv="refresh"', response.body.decode("utf-8"))
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=lax", cookie)
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_qr_connected_peer_cannot_start_a_server_source_sync(self):
        from fastapi import BackgroundTasks, HTTPException
        from starlette.requests import Request
        from shuttersync.api import SyncRequest, start_sync

        http_request = Request({
            "type": "http", "method": "POST", "scheme": "http",
            "path": "/api/sync", "query_string": b"", "headers": [],
            "server": ("192.168.1.10", 8765), "client": ("192.168.1.11", 50000),
        })
        payload = SyncRequest(
            source_type="local", source_location="/server/photos",
            destination_type="local", destination_location="/server/archive",
        )

        with patch("shuttersync.api.is_host_address", return_value=False):
            with self.assertRaises(HTTPException) as raised:
                start_sync(payload, BackgroundTasks(), http_request)

        self.assertEqual(raised.exception.status_code, 403)
        self.assertIn("This device", raised.exception.detail)

    def test_lan_session_middleware_requires_cookie_but_bypasses_loopback_and_claim(self):
        manager = LanAccessManager()
        token, _ = manager.issue_invite(now=1000)
        session, _ = manager.claim(token, now=1001)
        routed: list[str] = []

        async def downstream(scope, receive, send):
            routed.append(str(scope["path"]))

        async def request_from(address: str, path: str = "/", cookie: str = ""):
            messages = []

            async def receive():
                return {"type": "http.request", "body": b""}

            async def send(message):
                messages.append(message)

            headers = [(b"cookie", cookie.encode("ascii"))] if cookie else []
            with patch("shuttersync.local_network.time.time", return_value=1002):
                await LanSessionMiddleware(downstream, manager)(
                    {"type": "http", "path": path, "headers": headers, "client": (address, 50000)},
                    receive, send,
                )
            return messages

        denied = asyncio.run(request_from("192.168.1.11"))
        allowed = asyncio.run(request_from("192.168.1.11", cookie=f"{ACCESS_COOKIE}={session}"))
        claim = asyncio.run(request_from("192.168.1.11", path="/access"))
        host = asyncio.run(request_from("127.0.0.1"))
        self.assertEqual(denied[0]["status"], 401)
        self.assertEqual(allowed, [])
        self.assertEqual(claim, [])
        self.assertEqual(host, [])
        self.assertEqual(routed, ["/", "/access", "/"])

    def test_server_startup_urls_include_localhost_and_lan_addresses(self):
        self.assertEqual(
            access_urls("0.0.0.0", 8765, ["192.168.1.20", "10.0.0.5"]),
            [
                "http://127.0.0.1:8765",
                "http://192.168.1.20:8765",
                "http://10.0.0.5:8765",
            ],
        )
        self.assertEqual(access_urls("127.0.0.1", 9000), ["http://127.0.0.1:9000"])
    def test_api_imports_with_no_content_upload_cleanup_route(self):
        from shuttersync.api import allowed_local_path, app, network_upload_store

        cleanup = next(
            route for route in app.routes
            if getattr(route, "path", "") == "/api/network-uploads/{session_id}"
            and "DELETE" in getattr(route, "methods", set())
        )

        self.assertEqual(cleanup.status_code, 204)
        with TemporaryDirectory() as temporary:
            destination = Path(temporary)
            with patch("shuttersync.api.allowed_local_roots", return_value=(destination.resolve(),)):
                self.assertEqual(
                    network_upload_store("local", str(destination)).root,
                    destination.resolve() / ".shuttersync" / "network-uploads",
                )
                self.assertIs(
                    network_upload_store("local", str(destination)),
                    network_upload_store("local", str(destination)),
                )
                self.assertEqual(
                    allowed_local_path(str(destination / "album")),
                    (destination / "album").resolve(),
                )
                with self.assertRaises(ValueError):
                    allowed_local_path(str(destination.parent / "outside"))

    def test_network_upload_rejects_paths_outside_its_staging_folder(self):
        for path in ("../photo.jpg", "/photo.jpg", "folder/../../photo.jpg", "", ".", "C:/photo.jpg"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                safe_relative_path(path)

    def test_network_upload_accepts_more_than_one_hundred_files(self):
        with TemporaryDirectory() as temporary:
            store = NetworkUploadStore(Path(temporary) / "uploads")
            files = [
                {
                    "path": f"DCIM/photo-{index:03}.jpg", "size": 1,
                    "last_modified": 1_690_000_000_000, "mime_type": "image/jpeg",
                }
                for index in range(101)
            ]

            manifest = store.create(files)

            self.assertEqual(len(manifest["files"]), 101)

    def test_network_upload_manifest_uses_four_megabyte_chunks(self):
        with TemporaryDirectory() as temporary:
            store = NetworkUploadStore(Path(temporary) / "uploads")
            manifest = store.create([
                {"path": "DCIM/photo.jpg", "size": 8 * 1024 * 1024, "mime_type": "image/jpeg"},
                {"path": "DCIM/video.mov", "size": 8 * 1024 * 1024, "mime_type": "video/quicktime"},
            ])

            photo, video = manifest["files"]
            self.assertEqual(photo["chunk_size"], 4 * 1024 * 1024)
            self.assertEqual(photo["chunks"], 2)
            self.assertEqual(video["chunk_size"], 4 * 1024 * 1024)
            self.assertEqual(video["chunks"], 2)

    def test_network_upload_does_not_resume_an_incompatible_chunk_profile(self):
        with TemporaryDirectory() as temporary:
            store = NetworkUploadStore(Path(temporary) / "uploads")
            files = [{
                "path": "DCIM/video.mov", "size": 2 * 1024 * 1024,
                "last_modified": 1_690_000_000_000, "mime_type": "video/quicktime",
            }]
            old = store.create(files)
            old.pop("upload_profile")
            old["chunk_size"] = 8 * 1024 * 1024
            old["files"][0]["chunk_size"] = 8 * 1024 * 1024
            old["files"][0]["chunks"] = 1
            store._save(old["id"], old)

            current = store.create_or_resume(files)

            self.assertNotEqual(current["id"], old["id"])
            self.assertEqual(current["upload_profile"], "resumable-chunks-v3")
            self.assertEqual(current["files"][0]["chunk_size"], 4 * 1024 * 1024)

    def test_network_upload_treats_unknown_mobile_timestamp_as_a_resume_wildcard(self):
        with TemporaryDirectory() as temporary:
            store = NetworkUploadStore(Path(temporary) / "uploads")
            files = [{
                "path": "DCIM/photo.jpg", "size": 2 * 1024 * 1024,
                "last_modified": 1_690_000_000_000, "mime_type": "image/jpeg",
            }]
            old = store.create(files)
            reselected = [{**files[0], "last_modified": 0}]

            resumed = store.create_or_resume(reselected)

            self.assertEqual(resumed["id"], old["id"])
            self.assertEqual(resumed["files"][0]["last_modified"], 1_690_000_000_000)

    def test_network_upload_creation_rediscovers_identical_interrupted_session(self):
        with TemporaryDirectory() as temporary:
            store = NetworkUploadStore(Path(temporary) / "uploads")
            files = [{
                "path": "DCIM/mobile.jpg", "size": 17,
                "last_modified": 1_690_000_000_000, "mime_type": "image/jpeg",
            }]
            original = store.create_or_resume(files)
            item = original["files"][0]
            content = b"interrupted phone"
            store.put_chunk(
                original["id"], item["id"], 0, content,
                hashlib.sha256(content).hexdigest(),
            )

            resumed = store.create_or_resume(files)

            self.assertEqual(resumed["id"], original["id"])
            self.assertEqual(resumed["files"][0]["received"], [0])

    def test_network_upload_rediscovers_completed_transfer_after_server_restart(self):
        with TemporaryDirectory() as temporary:
            store = NetworkUploadStore(Path(temporary) / "uploads")
            files = [{
                "path": "DCIM/mobile.jpg", "size": 5,
                "last_modified": 1_690_000_000_000, "mime_type": "image/jpeg",
            }]
            original = store.create(files)
            item = original["files"][0]
            store.put_chunk(original["id"], item["id"], 0, b"photo")
            store.claim_completion(original["id"], "job-from-stopped-process")

            resumed = NetworkUploadStore(store.root).create_or_resume(files)

            self.assertEqual(resumed["id"], original["id"])
            self.assertEqual(resumed["status"], "queued")
            self.assertEqual(resumed["files"][0]["received"], [0])

    def test_network_upload_recovers_chunk_receipts_after_server_restart(self):
        with TemporaryDirectory() as temporary:
            store = NetworkUploadStore(Path(temporary) / "uploads")
            content = b"a" * CHUNK_SIZE + b"tail"
            manifest = store.create([{
                "path": "DCIM/video.mp4", "size": len(content),
                "last_modified": 1_690_000_000_000, "mime_type": "video/mp4",
            }])
            item = manifest["files"][0]
            for index, chunk in enumerate((content[:CHUNK_SIZE], content[CHUNK_SIZE:])):
                store.put_chunk(
                    manifest["id"], item["id"], index, chunk,
                    hashlib.sha256(chunk).hexdigest(),
                )

            restarted = NetworkUploadStore(store.root)
            recovered = restarted.load(manifest["id"])
            source = restarted.assemble(manifest["id"])

            self.assertEqual(recovered["files"][0]["received"], [0, 1])
            self.assertEqual((source / "DCIM" / "video.mp4").read_bytes(), content)

    def test_network_upload_is_resumable_verified_and_assembled(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = NetworkUploadStore(root / "uploads")
            content = b"a" * CHUNK_SIZE + b"last"
            modified = 1_690_000_000_000
            manifest = store.create([{
                "path": "DCIM/Camera/photo.jpg", "size": len(content),
                "last_modified": modified, "mime_type": "image/jpeg",
            }])
            first = manifest["files"][0]
            first_chunk = content[:CHUNK_SIZE]
            store.put_chunk(
                manifest["id"], first["id"], 0, first_chunk,
                hashlib.sha256(first_chunk).hexdigest(),
            )

            resumed = store.load(manifest["id"])
            self.assertEqual(resumed["files"][0]["received"], [0])
            with self.assertRaisesRegex(ValueError, "checksum"):
                store.put_chunk(manifest["id"], first["id"], 1, b"last", "wrong")
            store.put_chunk(
                manifest["id"], first["id"], 1, b"last",
                hashlib.sha256(b"last").hexdigest(),
            )
            source = store.assemble(manifest["id"])

            assembled = source / "DCIM" / "Camera" / "photo.jpg"
            self.assertEqual(assembled.read_bytes(), content)
            self.assertAlmostEqual(assembled.stat().st_mtime, modified / 1000, delta=1)
            self.assertEqual(store.load(manifest["id"])["status"], "ready")
            self.assertFalse((root / "uploads" / manifest["id"] / "parts").exists())
            self.assertEqual(store.assemble(manifest["id"]), source)

    def test_network_upload_rejects_empty_media_during_session_creation(self):
        with TemporaryDirectory() as temporary:
            store = NetworkUploadStore(Path(temporary) / "uploads")
            with self.assertRaisesRegex(ValueError, "Empty or invalid file"):
                store.create([{
                    "path": "DCIM/empty.mov", "size": 0,
                    "last_modified": 1_690_000_000_000,
                    "mime_type": "video/quicktime",
                }])

    def test_network_upload_hashes_streamed_chunk_when_client_omits_checksum(self):
        with TemporaryDirectory() as temporary:
            store = NetworkUploadStore(Path(temporary) / "uploads")
            content = b"streamed directly by the browser"
            manifest = store.create([{
                "path": "DCIM/streamed.jpg", "size": len(content),
                "last_modified": 1_690_000_000_000, "mime_type": "image/jpeg",
            }])
            item = manifest["files"][0]

            result = store.put_chunk(manifest["id"], item["id"], 0, content)

            self.assertEqual(result["receipt_checksum"], hashlib.sha256(content).hexdigest())
            self.assertEqual(store.load(manifest["id"])["files"][0]["received"], [0])
            self.assertEqual(
                (store.assemble(manifest["id"]) / "DCIM" / "streamed.jpg").read_bytes(),
                content,
            )

    def test_network_upload_assembles_offset_staging_without_copying_the_file(self):
        with TemporaryDirectory() as temporary:
            store = NetworkUploadStore(Path(temporary) / "uploads")
            content = b"a" * CHUNK_SIZE + b"video-tail"
            manifest = store.create([{
                "path": "DCIM/video.mp4", "size": len(content),
                "last_modified": 1_690_000_000_000, "mime_type": "video/mp4",
            }])
            item = manifest["files"][0]
            store.put_chunk(manifest["id"], item["id"], 0, content[:CHUNK_SIZE])
            store.put_chunk(manifest["id"], item["id"], 1, content[CHUNK_SIZE:])
            staged = store.root / manifest["id"] / "parts" / item["id"] / "data.upload"
            staged_inode = staged.stat().st_ino

            source = store.assemble(manifest["id"])
            assembled = source / "DCIM" / "video.mp4"

            self.assertEqual(assembled.read_bytes(), content)
            self.assertEqual(assembled.stat().st_ino, staged_inode)

    def test_network_upload_file_status_reports_partial_and_complete_receipts(self):
        with TemporaryDirectory() as temporary:
            store = NetworkUploadStore(Path(temporary) / "uploads")
            content = b"a" * CHUNK_SIZE + b"tail"
            manifest = store.create([{
                "path": "DCIM/video.mp4", "size": len(content),
                "last_modified": 1_690_000_000_000, "mime_type": "video/mp4",
            }])
            item = manifest["files"][0]
            store.put_chunk(manifest["id"], item["id"], 0, content[:CHUNK_SIZE])
            partial = store.file_status(manifest["id"], item["id"])
            store.put_chunk(manifest["id"], item["id"], 1, content[CHUNK_SIZE:])
            complete = store.file_status(manifest["id"], item["id"])

            self.assertFalse(partial["complete"])
            self.assertEqual(partial["received"], [0])
            self.assertTrue(complete["complete"])
            self.assertEqual(complete["received"], [0, 1])

    def test_concurrent_chunks_for_one_file_are_serialized_without_corruption(self):
        with TemporaryDirectory() as temporary:
            store = NetworkUploadStore(Path(temporary) / "uploads")
            chunks = (b"a" * CHUNK_SIZE, b"tail")
            manifest = store.create([{
                "path": "DCIM/video.mp4", "size": sum(map(len, chunks)),
                "mime_type": "video/mp4",
            }])
            item = manifest["files"][0]
            errors = []

            def upload(index):
                try:
                    store.put_chunk(manifest["id"], item["id"], index, chunks[index])
                except Exception as exc:
                    errors.append(exc)

            workers = [threading.Thread(target=upload, args=(index,)) for index in range(2)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()

            self.assertEqual(errors, [])
            source = store.assemble(manifest["id"])
            self.assertEqual((source / "DCIM" / "video.mp4").read_bytes(), b"".join(chunks))

    def test_network_upload_chunk_files_are_resume_records_without_manifest_rewrites(self):
        with TemporaryDirectory() as temporary:
            store = NetworkUploadStore(Path(temporary) / "uploads")
            content = b"mobile upload chunk"
            manifest = store.create([{
                "path": "DCIM/mobile.jpg", "size": len(content),
                "last_modified": 1_690_000_000_000, "mime_type": "image/jpeg",
            }])
            item = manifest["files"][0]

            with patch.object(store, "_save", wraps=store._save) as save:
                store.put_chunk(
                    manifest["id"], item["id"], 0, content,
                    hashlib.sha256(content).hexdigest(),
                )

            self.assertEqual(save.call_count, 0)
            self.assertEqual(store.load(manifest["id"], refresh_received=False)["files"][0]["received"], [])
            self.assertEqual(store.load(manifest["id"])["files"][0]["received"], [0])
            self.assertTrue(store.chunk_status(manifest["id"], item["id"], 0)["received"])

    def test_network_upload_scans_receipts_once_after_a_cold_restart(self):
        with TemporaryDirectory() as temporary:
            store = NetworkUploadStore(Path(temporary) / "uploads")
            content = b"cached receipt"
            manifest = store.create([{
                "path": "DCIM/mobile.jpg", "size": len(content),
                "mime_type": "image/jpeg",
            }])
            item = manifest["files"][0]
            store.put_chunk(manifest["id"], item["id"], 0, content)

            restarted = NetworkUploadStore(store.root)
            with patch.object(restarted, "_scan_received", wraps=restarted._scan_received) as scan:
                self.assertEqual(restarted.load(manifest["id"])["files"][0]["received"], [0])
                self.assertEqual(restarted.load(manifest["id"])["files"][0]["received"], [0])

            self.assertEqual(scan.call_count, 1)

    def test_network_upload_completion_is_idempotent_reclaimable_and_reports_progress(self):
        with TemporaryDirectory() as temporary:
            store = NetworkUploadStore(Path(temporary) / "uploads")
            content = b"ready for assembly"
            manifest = store.create([{
                "path": "DCIM/mobile.jpg", "size": len(content),
                "last_modified": 1_690_000_000_000, "mime_type": "image/jpeg",
            }])
            item = manifest["files"][0]
            store.put_chunk(
                manifest["id"], item["id"], 0, content,
                hashlib.sha256(content).hexdigest(),
            )

            first = store.claim_completion(manifest["id"], "job-one")
            with self.assertRaisesRegex(ValueError, "not accepting chunks"):
                store.put_chunk(manifest["id"], item["id"], 0, content)
            repeated = store.claim_completion(manifest["id"], "job-two")
            reclaimed = store.claim_completion(manifest["id"], "job-two", reclaim_from="job-one")
            progress = []
            source = store.assemble(manifest["id"], progress.append)

            self.assertEqual(first, {"job_id": "job-one", "claimed": True})
            self.assertEqual(repeated, {"job_id": "job-one", "claimed": False})
            self.assertEqual(reclaimed, {"job_id": "job-two", "claimed": True})
            self.assertEqual((source / "DCIM" / "mobile.jpg").read_bytes(), content)
            self.assertEqual(progress[-1]["current"], len(content))
            self.assertEqual(progress[-1]["total"], len(content))

    def test_network_staging_below_shuttersync_config_is_discovered_and_synced(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = NetworkUploadStore(root / ".shuttersync" / "network-uploads")
            content = b"staged mobile photo"
            manifest = store.create([{
                "path": "DCIM/mobile.jpg", "size": len(content),
                "last_modified": 1_690_000_000_000, "mime_type": "image/jpeg",
            }])
            item = manifest["files"][0]
            store.put_chunk(
                manifest["id"], item["id"], 0, content,
                hashlib.sha256(content).hexdigest(),
            )
            staged_source = store.assemble(manifest["id"])

            with patch("shuttersync.engine.extract_metadata", return_value=(
                {"format": "JPEG"}, datetime(2023, 7, 21, 12), "Phone camera",
            )):
                result, database_path = sync(
                    "local", str(staged_source), "local", str(root / "destination"),
                )

            self.assertEqual(result.discovered, 1)
            self.assertEqual(result.copied, 1)
            self.assertEqual(SyncDatabase(database_path).gallery_files()[0]["file_name"], "mobile.jpg")

    def test_local_store_is_atomic_verified_and_idempotent(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.jpg"
            destination = root / "destination"
            destination.mkdir()
            source.write_bytes(b"verified-photo-content" * 1000)
            storage = LocalStorage(str(destination))

            first = storage.store(source, Path("2026-08/2026-08-07/Camera/source.jpg"), "image/jpeg")
            second = storage.store(source, Path("2026-08/2026-08-07/Camera/source.jpg"), "image/jpeg")

            self.assertEqual(first, second)
            self.assertEqual(hash_file(Path(first)), hash_file(source))
            self.assertFalse(list(destination.rglob("*.shuttersync-part-*")))

    def test_local_sync_retries_after_destination_reconnect(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            destination = root / "destination"
            source.mkdir()
            Image.new("RGB", (16, 16), "#4250c7").save(source / "resume.jpg")
            original_store = LocalStorage.store
            calls = 0

            def disconnected_once(storage, *args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise OSError("external disk disconnected")
                return original_store(storage, *args, **kwargs)

            control = SyncControl()
            with patch.object(LocalStorage, "store", disconnected_once), patch.object(control, "wait"):
                result, _ = sync("local", str(source), "local", str(destination), control=control)

            self.assertEqual(result.copied, 1)
            self.assertEqual(result.failed, 0)
            self.assertEqual(calls, 2)

    def test_local_sync_uses_concurrent_copy_workers(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            destination = root / "destination"
            source.mkdir()
            for index in range(6):
                Image.new("RGB", (32, 32), (index * 20, 50, 90)).save(source / f"{index}.jpg")
            original_store = LocalStorage.store
            lock = threading.Lock()
            active = maximum = 0

            def observed_store(storage, *args, **kwargs):
                nonlocal active, maximum
                with lock:
                    active += 1
                    maximum = max(maximum, active)
                try:
                    time.sleep(0.02)
                    return original_store(storage, *args, **kwargs)
                finally:
                    with lock:
                        active -= 1

            with patch.object(LocalStorage, "store", observed_store):
                result, _ = sync("local", str(source), "local", str(destination))

            self.assertEqual(result.copied, 6)
            self.assertGreater(maximum, 1)

    def test_cancelled_thumbnail_batch_returns_running_item_to_queue(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            destination = root / "destination"
            source.mkdir()
            Image.new("RGB", (32, 32), "white").save(source / "thumb.jpg")
            _, database_path = sync("local", str(source), "local", str(destination))
            database = SyncDatabase(database_path)
            database.enqueue_thumbnails()
            control = SyncControl()
            control.cancel()

            result = process_thumbnails(database, str(destination), control=control)

            self.assertEqual(result["cancelled"], 1)
            self.assertEqual(database.thumbnail_summary()["queued"], 1)

    def test_local_sync_copies_once_and_deduplicates_next_run(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            destination = root / "destination"
            source.mkdir()
            Image.new("RGB", (32, 24), "#4351c7").save(source / "memory.jpg")

            first, database = sync("local", str(source), "local", str(destination))
            second, _ = sync("local", str(source), "local", str(destination))

            self.assertEqual(first.copied, 1)
            self.assertEqual(first.failed, 0)
            self.assertEqual(second.copied, 0)
            self.assertEqual(second.duplicates, 1)
            self.assertTrue(database.exists())
            self.assertEqual(len(list(destination.rglob("memory.jpg"))), 1)

    def test_internal_per_file_sync_does_not_create_visible_activity_run(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            destination = root / "destination"
            source.mkdir()
            destination.mkdir()
            image = Image.new("RGB", (8, 8), "blue")
            image.save(source / "photo.jpg")

            result, database_path = sync(
                "local", str(source), "local", str(destination), record_run=False,
            )

            self.assertEqual(result.copied, 1)
            self.assertEqual(SyncDatabase(database_path).recent_runs(), [])

    def test_consecutive_busy_days_form_an_event_period(self):
        items = []
        for day in (10, 11):
            captured = datetime(2026, 7, day, 12)
            items.extend(
                MediaItem(str(index), f"{day}-{index}.jpg", 1, captured, "source", captured_at=captured)
                for index in range(21)
            )

        periods = build_event_periods(items)

        self.assertEqual(periods[datetime(2026, 7, 10).date()], "2026-07-10 to 2026-07-11")
        self.assertEqual(periods[datetime(2026, 7, 11).date()], "2026-07-10 to 2026-07-11")

    def test_event_period_spans_the_entire_consecutive_busy_run(self):
        items = []
        for day in range(10, 17):
            captured = datetime(2026, 7, day, 12)
            items.extend(
                MediaItem(str(index), f"{day}-{index}.jpg", 1, captured, "source", captured_at=captured)
                for index in range(21)
            )

        periods = build_event_periods(items)

        self.assertEqual(len(periods), 7)
        self.assertEqual(set(periods.values()), {"2026-07-10 to 2026-07-16"})

    def test_event_suggestions_are_rebuilt_across_sync_batches(self):
        with TemporaryDirectory() as temporary:
            database = SyncDatabase(Path(temporary) / "shuttersync.db")

            def add_days(days):
                for day in days:
                    captured = datetime(2023, 5, day, 12).isoformat()
                    for index in range(21):
                        name = f"{day}-{index}.jpg"
                        database.record_file(
                            source_type="local", source_path=f"/source/{name}",
                            destination_path=f"/destination/{name}", file_name=name,
                            md5=f"{day:02d}-{index:02d}", size=1, mime_type="image/jpeg",
                            captured_at=captured, file_modified_at=captured,
                            camera="Camera", event_period="2023-05", live_photo_pair_id=None,
                            media_role="original", metadata={},
                        )

            add_days((21, 22))
            rebuild_event_suggestions(database)
            self.assertEqual(
                database.event_suggestions()[0]["proposed_name"],
                "2023-05-21 to 2023-05-22",
            )

            add_days((23, 24, 25, 26, 27))
            rebuild_event_suggestions(database)
            suggestions = database.event_suggestions()

            self.assertEqual(len(suggestions), 1)
            self.assertEqual(suggestions[0]["proposed_name"], "2023-05-21 to 2023-05-27")
            self.assertEqual(suggestions[0]["asset_count"], 147)

    def test_single_busy_day_is_grouped_by_month_not_as_event(self):
        captured = datetime(2025, 10, 20, 12)
        items = [
            MediaItem(str(index), f"{index}.jpg", 1, captured, "source", captured_at=captured)
            for index in range(21)
        ]

        periods = build_event_periods(items)

        self.assertEqual(periods, {})

    def test_legacy_single_day_event_folder_is_repaired_to_month(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            destination = root / "destination"
            source.mkdir()
            Image.new("RGB", (12, 12), "white").save(source / "legacy.jpg")
            _, database_path = sync("local", str(source), "local", str(destination))
            destination = destination.resolve()
            database = SyncDatabase(database_path)
            with database.connect() as connection:
                row = connection.execute("SELECT id,destination_path,captured_at FROM files").fetchone()
                correct = Path(row["destination_path"])
                day = str(row["captured_at"])[:10]
                relative = correct.relative_to(destination)
                legacy = destination / day / Path(*relative.parts[1:])
                legacy.parent.mkdir(parents=True)
                correct.rename(legacy)
                connection.execute(
                    "UPDATE files SET destination_path=?,event_period=? WHERE id=?",
                    (str(legacy), day, row["id"]),
                )
                connection.execute("UPDATE asset_files SET path=? WHERE asset_id=?", (str(legacy), row["id"]))

            result = repair_single_day_events(destination)

            self.assertEqual(result.assets, 1)
            self.assertTrue(correct.exists())
            self.assertFalse(legacy.exists())
            with database.connect() as connection:
                repaired = connection.execute("SELECT destination_path,event_period FROM files").fetchone()
                asset_path = connection.execute("SELECT path FROM asset_files").fetchone()[0]
            self.assertEqual(repaired["destination_path"], str(correct))
            self.assertEqual(repaired["event_period"], day[:7])
            self.assertEqual(asset_path, str(correct))

    def test_raw_files_are_discovered_without_requiring_a_decoder(self):
        with TemporaryDirectory() as temporary:
            source = Path(temporary)
            (source / "sony.ARW").write_bytes(b"not-a-real-raw-file")
            (source / "nikon.nef").write_bytes(b"not-a-real-raw-file")
            (source / "phone.dng").write_bytes(b"not-a-real-raw-file")

            items = list(LocalStorage(str(source)).iter_media())

            self.assertEqual({item.name for item in items}, {"sony.ARW", "nikon.nef", "phone.dng"})
            self.assertTrue(all(str(item.mime_type).startswith("image/") for item in items))

    def test_heic_metadata_thumbnail_and_catalog_repair(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            destination = root / "destination"
            source.mkdir()
            heic = source / "iphone.HEIC"
            exif = Image.Exif()
            exif[271] = "Apple"
            exif[272] = "iPhone 14 Pro"
            exif[36867] = "2023:06:05 12:34:56"
            Image.new("RGB", (96, 72), "#82a6d8").save(heic, format="HEIF", exif=exif)

            discovered = list(LocalStorage(str(source)).iter_media())[0]
            metadata, captured_at, camera = extract_metadata(heic)
            result, database_path = sync("local", str(source), "local", str(destination))
            database = SyncDatabase(database_path)
            with database.connect() as connection:
                connection.execute("UPDATE files SET camera='Unknown camera'")
            database.enqueue_thumbnails()
            thumbnails = process_thumbnails(database, str(destination))

            self.assertEqual(discovered.mime_type, "image/heic")
            self.assertEqual(metadata["format"], "HEIF")
            self.assertEqual(camera, "Apple iPhone 14 Pro")
            self.assertEqual(captured_at, datetime(2023, 6, 5, 12, 34, 56))
            self.assertEqual(result.copied, 1)
            self.assertEqual(thumbnails["complete"], 1)
            with database.connect() as connection:
                repaired = connection.execute("SELECT camera,mime_type FROM files").fetchone()
                thumbnail = connection.execute(
                    "SELECT path FROM asset_files WHERE file_type='thumbnail'"
                ).fetchone()[0]
            self.assertEqual(repaired["camera"], "Apple iPhone 14 Pro")
            self.assertEqual(repaired["mime_type"], "image/heic")
            with Image.open(thumbnail) as preview:
                self.assertEqual(preview.format, "JPEG")
                self.assertLessEqual(max(preview.size), 640)

    def test_heic_reprocess_moves_in_place_and_preserves_catalog_identity(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            destination = root / "destination"
            source.mkdir()
            heic = source / "memory.HEIC"
            exif = Image.Exif()
            exif[271] = "Apple"
            exif[272] = "iPhone 14 Pro"
            exif[36867] = "2023:06:05 12:34:56"
            Image.new("RGB", (80, 60), "#7194bb").save(heic, format="HEIF", exif=exif)
            _, database_path = sync("local", str(source), "local", str(destination))
            database = SyncDatabase(database_path)
            asset = database.gallery_files()[0]
            asset_id = int(asset["id"])
            correct = Path(str(database.asset(asset_id)["destination_path"]))
            database.create_event("event", "June", "2023-06-05", "2023-06-05", [asset_id])
            database.set_archived(asset_id, True)
            database.enqueue_thumbnails()
            process_thumbnails(database, str(destination))
            thumbnail = Path(str(database.asset(asset_id)["thumbnail_path"]))
            wrong = destination / "2023-06" / "2023-06-05" / "Unknown camera" / heic.name
            wrong.parent.mkdir(parents=True, exist_ok=True)
            correct.rename(wrong)
            with database.connect() as connection:
                connection.execute(
                    "UPDATE files SET destination_path=?,camera='Unknown camera' WHERE id=?",
                    (str(wrong), asset_id),
                )
                connection.execute(
                    "UPDATE asset_files SET path=? WHERE asset_id=? AND file_type='original'",
                    (str(wrong), asset_id),
                )

            preview = reprocess_heic_files(destination)
            applied = reprocess_heic_files(destination, dry_run=False)

            self.assertEqual(preview.assets, 1)
            self.assertEqual(applied.assets, 1)
            self.assertTrue(applied.backup.is_file())
            repaired = database.asset(asset_id)
            self.assertEqual(repaired["destination_path"], str(correct))
            self.assertEqual(repaired["camera"], "Apple iPhone 14 Pro")
            self.assertEqual(repaired["is_archived"], 1)
            self.assertIsNone(repaired["thumbnail_path"])
            self.assertFalse(thumbnail.exists())
            self.assertEqual(database.thumbnail_summary()["queued"], 1)
            with database.connect() as connection:
                event_asset = connection.execute(
                    "SELECT asset_id FROM event_assets WHERE event_id='event'"
                ).fetchone()[0]
            self.assertEqual(event_asset, asset_id)

    def test_camera_make_and_model_are_extracted_from_image_exif(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "camera.jpg"
            exif = Image.Exif()
            exif[271] = "Canon"
            exif[272] = "EOS R5"
            Image.new("RGB", (20, 20), "white").save(path, exif=exif)

            metadata, _, camera = extract_metadata(path)

            self.assertEqual(camera, "Canon EOS R5")
            self.assertEqual(metadata["Make"], "Canon")
            self.assertEqual(metadata["Model"], "EOS R5")

    def test_raw_camera_uses_exifread_when_pillow_cannot_decode_file(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "camera.arw"
            path.write_bytes(b"test raw")
            with patch("shuttersync.metadata._extract_raw_with_exifread", return_value={
                "Make": "SONY", "Model": "ILCE-7M4", "FileType": "ARW",
            }), patch("shuttersync.metadata._extract_with_exiftool", side_effect=FileNotFoundError):
                _, _, camera = extract_metadata(path)

            self.assertEqual(camera, "SONY ILCE-7M4")

    def test_live_photo_components_share_pair_and_typed_file_records(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            destination = root / "destination"
            source.mkdir()
            Image.new("RGB", (24, 24), "#ef766f").save(source / "IMG_1001.JPG")
            (source / "IMG_1001.MOV").write_bytes(b"fake-mov")

            result, database_path = sync("local", str(source), "local", str(destination))

            self.assertEqual(result.copied, 2)
            database = SyncDatabase(database_path)
            with database.connect() as connection:
                files = connection.execute(
                    "SELECT live_photo_pair_id,media_role FROM files ORDER BY media_role"
                ).fetchall()
                types = {row[0] for row in connection.execute("SELECT file_type FROM asset_files")}
            self.assertEqual(len({row["live_photo_pair_id"] for row in files}), 1)
            self.assertIsNotNone(files[0]["live_photo_pair_id"])
            self.assertEqual(types, {"live_photo_preview", "live_photo_video"})

    def test_live_photo_uses_video_camera_when_preview_camera_is_missing(self):
        captured = datetime(2026, 8, 5, 12)
        preview = MediaItem(
            "photo", "IMG_1.JPG", 1, captured, "IMG_1.JPG", captured_at=captured,
            camera="Unknown camera", live_photo_pair_id="pair", media_role="live_photo_preview",
        )
        video = MediaItem(
            "video", "IMG_1.MOV", 1, captured, "IMG_1.MOV", captured_at=captured,
            camera="Apple iPhone 16 Pro", live_photo_pair_id="pair", media_role="live_photo_video",
        )

        harmonize_live_photo_metadata([preview, video])

        self.assertEqual(preview.camera, "Apple iPhone 16 Pro")
        self.assertEqual(video.camera, "Apple iPhone 16 Pro")

    def test_version_one_catalog_is_migrated_in_place(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "shuttersync.db"
            with sqlite3.connect(path) as connection:
                connection.executescript("""
                CREATE TABLE files (
                    id INTEGER PRIMARY KEY, source_type TEXT NOT NULL, source_path TEXT NOT NULL,
                    destination_path TEXT NOT NULL, file_name TEXT NOT NULL, md5 TEXT NOT NULL UNIQUE,
                    size INTEGER NOT NULL, mime_type TEXT, captured_at TEXT, camera TEXT,
                    event_period TEXT, metadata_json TEXT NOT NULL DEFAULT '{}', synced_at TEXT NOT NULL
                );
                CREATE TABLE sync_runs (
                    id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT,
                    source_type TEXT NOT NULL, source_location TEXT NOT NULL,
                    destination_type TEXT NOT NULL, destination_location TEXT NOT NULL,
                    status TEXT NOT NULL, discovered INTEGER NOT NULL DEFAULT 0,
                    copied INTEGER NOT NULL DEFAULT 0, duplicates INTEGER NOT NULL DEFAULT 0,
                    failed INTEGER NOT NULL DEFAULT 0, bytes_copied INTEGER NOT NULL DEFAULT 0
                );
                """)

            database = SyncDatabase(path)

            with database.connect() as connection:
                columns = {row["name"] for row in connection.execute("PRAGMA table_info(files)")}
                tables = {row["name"] for row in connection.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
                version = connection.execute("PRAGMA user_version").fetchone()[0]
            self.assertTrue({"updated_at", "deleted_at", "file_modified_at", "live_photo_pair_id"} <= columns)
            self.assertTrue({"asset_files", "asset_exif", "thumbnail_jobs"} <= tables)
            self.assertEqual(version, 4)

    def test_sync_uses_month_day_camera_layout_and_creates_event_suggestion(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            destination = root / "destination"
            source.mkdir()
            for day in (10, 11):
                for index in range(21):
                    Image.new("RGB", (8 + index, 8 + day), (day * 8, index * 8, day + index)).save(source / f"{day}-{index}.jpg")

            def metadata(path):
                day = int(path.name.split("-", 1)[0])
                return ({"format": "JPEG"}, datetime(2026, 7, day, 12), "SONY ILCE-6000")

            with patch("shuttersync.engine.extract_metadata", side_effect=metadata):
                result, database_path = sync("local", str(source), "local", str(destination))

            self.assertEqual(result.copied, 42)
            database = SyncDatabase(database_path)
            destination = destination.resolve()
            with database.connect() as connection:
                paths = [Path(row[0]).relative_to(destination) for row in connection.execute("SELECT destination_path FROM files")]
                suggestion = connection.execute(
                    """SELECT s.proposed_name,COUNT(sa.asset_id) FROM event_suggestions s
                    JOIN event_suggestion_assets sa ON sa.suggestion_id=s.id GROUP BY s.id"""
                ).fetchone()
                event_count = connection.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            self.assertTrue(all(path.parts[:3] in {
                ("2026-07", "2026-07-10", "SONY ILCE-6000"),
                ("2026-07", "2026-07-11", "SONY ILCE-6000"),
            } for path in paths))
            self.assertEqual(suggestion[0], "2026-07-10 to 2026-07-11")
            self.assertEqual(suggestion[1], 42)
            self.assertEqual(event_count, 0)
            self.assertFalse(any(" to " in part for path in paths for part in path.parts))

            suggested = database.event_suggestions()[0]
            selected = [int(asset["id"]) for asset in suggested["assets"][:10]]
            approved = database.approve_event_suggestion(
                str(suggested["id"]), "approved-event", "Summer trip", selected,
            )
            self.assertEqual(approved["name"], "Summer trip")
            with database.connect() as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM event_assets").fetchone()[0], 10)
                self.assertEqual(connection.execute("SELECT status FROM event_suggestions").fetchone()[0], "approved")

    def test_archive_hides_asset_from_default_gallery(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            destination = root / "destination"
            source.mkdir()
            Image.new("RGB", (12, 12), "white").save(source / "archive.jpg")
            _, path = sync("local", str(source), "local", str(destination))
            database = SyncDatabase(path)
            asset_id = int(database.gallery_files()[0]["id"])

            database.set_archived(asset_id, True)

            self.assertEqual(database.gallery_files(), [])
            self.assertEqual(database.gallery_files(archived=True)[0]["id"], asset_id)

    def test_selected_assets_can_move_to_an_existing_event(self):
        with TemporaryDirectory() as temporary:
            database = SyncDatabase(Path(temporary) / "shuttersync.db")
            asset_ids = []
            for day in (10, 11, 12):
                captured = datetime(2026, 7, day, 12).isoformat()
                asset_ids.append(database.record_file(
                    source_type="local", source_path=f"/source/{day}.jpg",
                    destination_path=f"/destination/{day}.jpg", file_name=f"{day}.jpg",
                    md5=f"asset-{day}", size=1, mime_type="image/jpeg",
                    captured_at=captured, file_modified_at=captured, camera="Camera",
                    event_period="2026-07", live_photo_pair_id=None,
                    media_role="original", metadata={},
                ))
            database.create_event("target", "Target", "2026-07-10", "2026-07-10", [asset_ids[0]])
            database.create_event("source", "Source", "2026-07-11", "2026-07-12", asset_ids[1:])

            moved = database.move_assets_to_event("target", [asset_ids[1]])

            self.assertEqual(moved["asset_count"], 2)
            self.assertEqual(moved["start_date"], "2026-07-10")
            self.assertEqual(moved["end_date"], "2026-07-11")
            with database.connect() as connection:
                memberships = connection.execute(
                    "SELECT event_id,asset_id FROM event_assets ORDER BY asset_id"
                ).fetchall()
                source = connection.execute(
                    "SELECT start_date,end_date FROM events WHERE id='source'"
                ).fetchone()
            self.assertEqual(
                [(row["event_id"], row["asset_id"]) for row in memberships],
                [("target", asset_ids[0]), ("target", asset_ids[1]), ("source", asset_ids[2])],
            )
            self.assertEqual((source["start_date"], source["end_date"]), ("2026-07-12", "2026-07-12"))

    def test_image_thumbnail_is_bounded_jpeg(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "large.png"
            target = root / "thumbnail.jpg"
            Image.new("RGB", (1200, 800), "#4351c7").save(source)

            render_thumbnail(source, target, max_size=320)

            with Image.open(target) as thumbnail:
                self.assertEqual(thumbnail.format, "JPEG")
                self.assertLessEqual(max(thumbnail.size), 320)

    def test_failed_thumbnail_is_not_requeued_until_explicit_retry(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            destination = root / "destination"
            source.mkdir()
            Image.new("RGB", (20, 20), "white").save(source / "retry.jpg")
            _, path = sync("local", str(source), "local", str(destination))
            database = SyncDatabase(path)

            self.assertEqual(database.enqueue_thumbnails(), 1)
            asset_id = int(database.pending_thumbnails()[0]["asset_id"])
            database.mark_thumbnail_running(asset_id)
            database.finish_thumbnail(asset_id, "decoder failed")

            self.assertEqual(database.enqueue_thumbnails(), 0)
            self.assertEqual(database.pending_thumbnails(), [])
            self.assertEqual(database.enqueue_thumbnails(retry_failed=True), 1)
            self.assertEqual(len(database.pending_thumbnails()), 1)

    def test_detailed_photo_metadata_is_loaded_on_demand(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            destination = root / "destination"
            source.mkdir()
            Image.new("RGB", (20, 20), "white").save(source / "details.jpg")
            _, path = sync("local", str(source), "local", str(destination))
            database = SyncDatabase(path)
            asset_id = int(database.gallery_files()[0]["id"])
            database.upsert_exif(asset_id, {
                "width": 6000, "height": 4000, "format": "JPEG", "Make": "SONY",
                "Model": "ILCE-6000", "LensModel": "E 35mm F1.8 OSS", "FNumber": 1.8,
                "ExposureTime": "1/250", "ISO": 200, "FocalLength": 35,
            })

            gallery_asset = database.gallery_files()[0]
            metadata = database.asset_metadata(asset_id)

            self.assertNotIn("metadata_json", gallery_asset)
            self.assertNotIn("destination_path", gallery_asset)
            self.assertEqual(metadata["aperture"], 1.8)
            self.assertEqual(metadata["exposure_time"], "1/250")
            self.assertEqual(metadata["iso"], 200)
            self.assertEqual(metadata["focal_length"], 35.0)

    def test_gallery_filters_raw_processed_and_video_assets(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            destination = root / "destination"
            source.mkdir()
            Image.new("RGB", (21, 20), "white").save(source / "processed.jpg")
            Image.new("RGB", (22, 20), "black").save(source / "raw-placeholder.jpg")
            (source / "clip.mov").write_bytes(b"test video")
            _, path = sync("local", str(source), "local", str(destination))
            database = SyncDatabase(path)
            with database.connect() as connection:
                raw_id = connection.execute(
                    "SELECT id FROM files WHERE file_name='raw-placeholder.jpg'"
                ).fetchone()[0]
                connection.execute(
                    "UPDATE files SET file_name='capture.ARW',mime_type='image/x-sony-arw' WHERE id=?",
                    (raw_id,),
                )
                connection.execute("UPDATE asset_exif SET format='ARW' WHERE asset_id=?", (raw_id,))

            raw = database.gallery_files(media_kind="raw")
            processed = database.gallery_files(media_kind="processed")
            videos = database.gallery_files(media_kind="video")

            self.assertEqual([item["file_name"] for item in raw], ["capture.ARW"])
            self.assertEqual([item["file_name"] for item in processed], ["processed.jpg"])
            self.assertEqual([item["file_name"] for item in videos], ["clip.mov"])

    def test_gallery_accepts_multiple_camera_filters(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            destination = root / "destination"
            source.mkdir()
            for index, name in enumerate(("sony.jpg", "nikon.jpg", "phone.jpg")):
                Image.new("RGB", (20 + index, 20), (index * 70, 20, 40)).save(source / name)
            _, path = sync("local", str(source), "local", str(destination))
            database = SyncDatabase(path)
            with database.connect() as connection:
                connection.execute("UPDATE files SET camera='Sony' WHERE file_name='sony.jpg'")
                connection.execute("UPDATE files SET camera='Nikon' WHERE file_name='nikon.jpg'")
                connection.execute("UPDATE files SET camera='Phone' WHERE file_name='phone.jpg'")

            files = database.gallery_files(camera=["Sony", "Nikon"])

            self.assertEqual({item["file_name"] for item in files}, {"sony.jpg", "nikon.jpg"})

    def test_large_jpeg_thumbnail_uses_bounded_output(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "large.jpg"
            target = root / "thumbnail.jpg"
            Image.new("RGB", (6000, 4000), "#8473d6").save(source, quality=90)

            render_thumbnail(source, target, max_size=640)

            with Image.open(target) as thumbnail:
                self.assertEqual(thumbnail.format, "JPEG")
                self.assertLessEqual(max(thumbnail.size), 640)

    def test_cancelled_sync_finishes_catalog_safely(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            destination = root / "destination"
            source.mkdir()
            Image.new("RGB", (8, 8), "white").save(source / "cancel.jpg")
            control = SyncControl()
            control.cancel()

            result, path = sync("local", str(source), "local", str(destination), control=control)

            self.assertTrue(result.cancelled)
            with SyncDatabase(path).connect() as connection:
                status = connection.execute("SELECT status FROM sync_runs").fetchone()[0]
            self.assertEqual(status, "cancelled")

    def test_duplicate_rescan_repairs_unknown_camera_metadata(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            destination = root / "destination"
            source.mkdir()
            image_path = source / "repair.jpg"
            exif = Image.Exif()
            exif[271] = "Fujifilm"
            exif[272] = "X-T5"
            Image.new("RGB", (20, 20), "white").save(image_path, exif=exif)
            _, database_path = sync("local", str(source), "local", str(destination))
            database = SyncDatabase(database_path)
            with database.connect() as connection:
                connection.execute("UPDATE files SET camera='Unknown camera'")

            result, _ = sync("local", str(source), "local", str(destination))

            with database.connect() as connection:
                camera = connection.execute("SELECT camera FROM files").fetchone()[0]
            self.assertEqual(result.duplicates, 1)
            self.assertEqual(camera, "Fujifilm X-T5")
