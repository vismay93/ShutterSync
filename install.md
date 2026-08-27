# Install ShutterSync

## 1. Install prerequisites

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and Git. ShutterSync uses `uv` to install Python and all required Python packages automatically.

Install FFmpeg as well if you want thumbnails for videos:

```bash
# macOS
brew install ffmpeg

# Ubuntu/Debian
sudo apt install ffmpeg
```

## 2. Download and start

```bash
git clone https://github.com/YOUR-ACCOUNT/ShutterSync.git
cd ShutterSync
uv sync
uv run python run.py
```

Open [http://127.0.0.1:8765](http://127.0.0.1:8765) on the host computer.

## 3. Complete first-time setup

Enter one absolute path per line for every folder or mounted volume ShutterSync may use. For example:

```text
/path/to/photo-archive
/mnt/photo-nas
```

ShutterSync saves these paths to `.env` with private file permissions. `.env` is ignored by Git and must not be committed. You can remove the `SHUTTERSYNC_ALLOWED_VOLUMES` line from `.env` to run setup again.

## 4. Connect a phone or another computer

1. Keep both devices on the same trusted Wi-Fi or wired network.
2. On the host, click **Connect mobile**.
3. Scan the QR code with the other device.
4. Select photos or a folder, choose a destination, and start the sync.

ShutterSync listens on the local network by default. It accepts only loopback, private, or link-local peers, and invited LAN browsers need an expiring session cookie. Do not add a public router port-forward or public reverse proxy for port `8765`.

## Optional server settings

Set these before startup when the defaults do not fit:

```bash
SHUTTERSYNC_HOST=127.0.0.1 SHUTTERSYNC_PORT=9000 uv run python run.py
```

Using `127.0.0.1` disables access from other devices.

## Update

```bash
git pull
uv sync
uv run python run.py
```

Your originals and catalog stay inside each selected destination under `.shuttersync/`.
