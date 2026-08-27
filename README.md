# ShutterSync

ShutterSync is a simple, local-first photo backup and organization solution. Run it on one computer and quickly back up photos from phones, tablets, and computers on the same local network—without uploading your library to a third-party cloud.

![ShutterSync gallery view](docs/gallery.jpg)

## Why ShutterSync?

Backing up an iPhone without owning a Mac can be surprisingly difficult. ShutterSync gives any modern browser a direct path to storage attached to your host computer. The destination can be:

- an internal SSD or HDD;
- an external SSD or HDD;
- a mounted NAS share; or
- any other volume mounted on the host.

ShutterSync preserves metadata, organizes originals into predictable date and camera folders, pairs iPhone Live Photo components, and detects exact duplicates with MD5 checksums to reduce wasted storage. Its responsive gallery provides date, camera, format, event, and archive tools plus a focused fullscreen viewer.

## Highlights

- Browser-based backup from iPhone, Android, tablets, and computers on your LAN
- Resumable, verified device uploads with durable server-side manifests
- Exact deduplication before a second physical copy is stored
- Local, external, and mounted network storage destinations
- Automatic photo/video metadata extraction and thumbnail generation
- RAW, HEIC/HEIF, video, and iPhone Live Photo support
- Virtual events and non-destructive archiving
- One-time QR invitations and expiring browser sessions for LAN devices
- No public cloud account required

Captioning, semantic embeddings, and face recognition are planned roadmap features; they are not included in this release.

## Get started

See [install.md](install.md) for the short `uv` installation guide.

After startup, open `http://127.0.0.1:8765`. On first use, ShutterSync asks which folders or mounted volumes it may access and stores that allowlist only in a local, git-ignored `.env` file.

To back up a phone, click **Connect mobile**, scan the QR code, select photos or a folder on the phone, choose a destination, and start the sync. Keep ShutterSync on a trusted local network and do not expose port `8765` to the public internet.

## Development

The FastAPI backend is in `shuttersync/`; the React frontend is in `frontend/`.

```bash
uv sync
uv run python -m unittest discover -s tests

cd frontend
npm ci
npm test
npm run build
```

Production frontend assets are emitted to `static/react/` and served by FastAPI.

## License

MIT — see [LICENSE](LICENSE).
