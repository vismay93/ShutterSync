from __future__ import annotations

import os
import uvicorn
from shuttersync.local_network import local_ipv4_addresses


def access_urls(host: str, port: int, addresses: list[str] | None = None) -> list[str]:
    if host in {"0.0.0.0", "::"}:
        lan_addresses = local_ipv4_addresses() if addresses is None else addresses
        return [f"http://127.0.0.1:{port}", *(f"http://{address}:{port}" for address in lan_addresses)]
    display_host = "127.0.0.1" if host == "localhost" else host
    return [f"http://{display_host}:{port}"]


if __name__ == "__main__":
    host = os.environ.get("SHUTTERSYNC_HOST", "0.0.0.0")
    port = int(os.environ.get("SHUTTERSYNC_PORT", "8765"))
    print("\nShutterSync is available at:", flush=True)
    for url in access_urls(host, port):
        print(f"  {url}", flush=True)
    print("\nOpen a LAN address from another device on the same trusted Wi-Fi.\n", flush=True)
    uvicorn.run(
        "shuttersync.api:app",
        host=host,
        port=port,
        # Never trust client-address headers. The LAN-only middleware must make
        # its decision using the TCP peer rather than a spoofable header.
        proxy_headers=False,
    )
