"""Stream local MKV files to a Samsung Frame TV via UPnP/DLNA (DMC push mode).

Samsung TVs expose multiple UPnP devices on different ports and often do NOT
respond to the standard SSDP multicast for their DLNA renderer. This script
probes a list of known Samsung ports directly, finds the AVTransport service,
then uses it to push playback to the TV.

Usage:
    python stream_to_tv.py --dir "C:/path/to/mkv/files" --tv 192.168.1.198

Requirements:
    pip install upnpclient requests
"""

import argparse
import http.server
import os
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Optional

import requests
import upnpclient


# Ports that Samsung TVs are known to use for various UPnP services.
# The DLNA renderer (AVTransport) is typically on one of these.
SAMSUNG_UPNP_PORTS = [7676, 7678, 9119, 9197, 49152, 52235, 55001]


# ---------------------------------------------------------------------------
# Networking helpers
# ---------------------------------------------------------------------------

def get_local_ip() -> str:
    """Determine the LAN IP of this machine.

    Opens a throw-away UDP socket toward Google's DNS so the OS picks the
    correct outgoing interface, then reads back the assigned local address.

    Returns:
        The machine's LAN IPv4 address as a string, e.g. ``"192.168.1.42"``.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]


# ---------------------------------------------------------------------------
# HTTP file server
# ---------------------------------------------------------------------------

class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    """SimpleHTTPRequestHandler that suppresses two noisy non-errors.

    * Access logs — they clutter the CLI output.
    * ``ConnectionResetError`` — Samsung TVs send a range probe before
      committing to buffering; the abrupt close is harmless and expected.
    """

    def log_message(self, *_) -> None:  # type: ignore[override]
        pass

    def handle(self) -> None:
        try:
            super().handle()
        except ConnectionResetError:
            pass  # TV closed the range-probe connection — perfectly normal


def start_http_server(directory: str, port: int = 8000) -> http.server.HTTPServer:
    """Start a background HTTP server that serves files from *directory*.

    The server runs in a non-daemon thread so it keeps the process alive
    even after the interactive streaming loop exits — the TV can keep
    buffering as long as the user hasn't pressed Ctrl+C.

    Args:
        directory: Absolute path of the folder to expose over HTTP.
        port: TCP port to listen on. Defaults to 8000.

    Returns:
        The running :class:`http.server.HTTPServer` instance.
    """
    os.chdir(directory)
    server = http.server.HTTPServer(("0.0.0.0", port), _QuietHandler)
    # Non-daemon: keeps the process alive so the TV can keep streaming.
    thread = threading.Thread(target=server.serve_forever, daemon=False)
    thread.start()
    print(f"[HTTP] Serving '{directory}' on port {port}")
    return server


# ---------------------------------------------------------------------------
# UPnP / DLNA discovery
# ---------------------------------------------------------------------------

def _fetch_upnp_device(url: str, timeout: int = 3) -> Optional[upnpclient.Device]:
    """Try to load a UPnP device description from an explicit *url*.

    Args:
        url: Full URL of the UPnP device description XML.
        timeout: HTTP request timeout in seconds.

    Returns:
        A :class:`upnpclient.Device` on success, ``None`` on any error.
    """
    try:
        resp = requests.get(url, timeout=timeout)
        if resp.status_code == 200 and "xml" in resp.headers.get("Content-Type", ""):
            return upnpclient.Device(url)
    except Exception:
        pass
    return None


def _probe_samsung_ports(tv_ip: str) -> list[upnpclient.Device]:
    """Directly probe known Samsung UPnP ports on *tv_ip*.

    Samsung DLNA renderers often do not answer SSDP multicast but do serve
    their device description XML over HTTP when asked directly. This function
    tries a curated list of ports and common description paths.

    Args:
        tv_ip: IP address of the Samsung TV.

    Returns:
        List of successfully loaded :class:`upnpclient.Device` objects.
    """
    candidates: list[str] = []
    for port in SAMSUNG_UPNP_PORTS:
        for path in ["/description.xml", "/dmr", "/nservice/", "/upnp/desc.xml"]:
            candidates.append(f"http://{tv_ip}:{port}{path}")

    found = []
    for url in candidates:
        device = _fetch_upnp_device(url)
        if device is not None:
            found.append(device)
            print(f"  [+] {device.friendly_name} @ {url}")

    return found


def discover_all_tv_devices(tv_ip: str, ssdp_timeout: int = 5) -> list[upnpclient.Device]:
    """Discover ALL UPnP devices belonging to the Samsung TV at *tv_ip*.

    Uses two strategies:
    1. Standard SSDP multicast — fast, catches whatever the TV broadcasts.
    2. Direct HTTP probe of known Samsung UPnP ports — catches renderers that
       stay silent on SSDP.

    Duplicate devices (same ``location`` URL) are deduplicated.

    Args:
        tv_ip: IP address of the Samsung Frame TV.
        ssdp_timeout: Seconds to wait for SSDP responses. Defaults to 5.

    Returns:
        Combined, deduplicated list of :class:`upnpclient.Device` objects.
    """
    print(f"[UPnP] Step 1 — SSDP multicast scan (timeout={ssdp_timeout}s)...")
    ssdp_devices = [d for d in upnpclient.discover(timeout=ssdp_timeout)
                    if tv_ip in d.location]
    for d in ssdp_devices:
        print(f"  [+] {d.friendly_name} @ {d.location}")

    print(f"[UPnP] Step 2 — Direct port probe on {tv_ip}...")
    probed_devices = _probe_samsung_ports(tv_ip)

    seen: set[str] = {d.location for d in ssdp_devices}
    extra = [d for d in probed_devices if d.location not in seen]
    all_devices = ssdp_devices + extra

    print(f"[UPnP] Total unique UPnP devices found: {len(all_devices)}")
    return all_devices


def get_av_transport(devices: list[upnpclient.Device]) -> Optional[upnpclient.Service]:
    """Search every UPnP device in *devices* for an AVTransport service.

    Iterates all services on all devices with a case-insensitive substring
    match. Prints a full service inventory for diagnostics.

    Args:
        devices: All UPnP devices discovered for the target TV.

    Returns:
        The first matching :class:`upnpclient.Service`, or ``None``.
    """
    print("\n[DEBUG] Full service inventory:")
    for device in devices:
        print(f"\n  [{device.friendly_name}] @ {device.location}")
        for svc in device.services:
            print(f"    {svc.service_id}  /  {svc.service_type}")

    for device in devices:
        for svc in device.services:
            if "avtransport" in (svc.service_id + svc.service_type).lower():
                print(f"\n[UPnP] AVTransport found: {svc.service_id} on {device.friendly_name}")
                return svc

    return None


# ---------------------------------------------------------------------------
# DLNA push playback
# ---------------------------------------------------------------------------

DIDL_TEMPLATE = (
    '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
    'xmlns:dc="http://purl.org/dc/elements/1.1/" '
    'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
    '<item id="0" parentID="-1" restricted="1">'
    "<dc:title>{title}</dc:title>"
    "<upnp:class>object.item.videoItem</upnp:class>"
    '<res protocolInfo="http-get:*:video/x-matroska:*">{url}</res>'
    "</item>"
    "</DIDL-Lite>"
)


def push_and_play(av_transport: upnpclient.Service, url: str, title: str) -> None:
    """Tell the TV to load *url* and start playback via DLNA AVTransport.

    Implements the standard DMC push sequence:
    ``SetAVTransportURI`` -> (1 s pause) -> ``Play``.

    Args:
        av_transport: The TV's AVTransport UPnP service.
        url: HTTP URL of the MKV file reachable by the TV.
        title: Human-readable title embedded in the DIDL-Lite metadata.

    Raises:
        upnpclient.soap.SOAPError: If the TV rejects a SOAP call.
    """
    metadata = DIDL_TEMPLATE.format(title=title, url=url)

    print(f"[DLNA] SetAVTransportURI -> {url}")
    av_transport.SetAVTransportURI(
        InstanceID=0,
        CurrentURI=url,
        CurrentURIMetaData=metadata,
    )
    time.sleep(1)

    print("[DLNA] Play")
    av_transport.Play(InstanceID=0, Speed="1")


# ---------------------------------------------------------------------------
# CLI helpers
# ---------------------------------------------------------------------------

def list_mkv_files(directory: str) -> list[Path]:
    """Return all MKV files found directly inside *directory* (non-recursive).

    Args:
        directory: Path to the folder containing MKV files.

    Returns:
        Sorted list of :class:`pathlib.Path` objects for each ``.mkv`` file.
    """
    return sorted(Path(directory).glob("*.mkv"))


def prompt_file_choice(files: list[Path]) -> Path:
    """Display a numbered menu and return the file chosen by the user.

    Args:
        files: Non-empty list of MKV file paths.

    Returns:
        The :class:`pathlib.Path` chosen by the user.

    Raises:
        SystemExit: When the user types ``q`` or ``quit``.
    """
    print("\nAvailable MKV files:")
    for idx, f in enumerate(files, start=1):
        size_mb = f.stat().st_size / (1024 ** 2)
        print(f"  [{idx}] {f.name}  ({size_mb:.1f} MB)")

    while True:
        raw = input("\nEnter number to stream (or 'q' to quit): ").strip()
        if raw.lower() in ("q", "quit", "exit"):
            print("Bye!")
            sys.exit(0)
        if raw.isdigit() and 1 <= int(raw) <= len(files):
            return files[int(raw) - 1]
        print(f"  Please enter a number between 1 and {len(files)}.")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    """Parse CLI arguments, discover the TV, and run the streaming loop."""
    parser = argparse.ArgumentParser(
        description="Stream MKV files from Windows to Samsung Frame TV via DLNA."
    )
    parser.add_argument("--dir", required=True, metavar="PATH",
                        help="Folder containing your .mkv files.")
    parser.add_argument("--tv", default="192.168.1.198", metavar="IP",
                        help="IP address of the Samsung Frame TV.")
    parser.add_argument("--port", type=int, default=8000, metavar="PORT",
                        help="Local HTTP port for serving files (default: 8000).")
    args = parser.parse_args()

    mkv_dir = os.path.abspath(args.dir)
    if not os.path.isdir(mkv_dir):
        print(f"[ERROR] Directory not found: {mkv_dir}")
        sys.exit(1)

    files = list_mkv_files(mkv_dir)
    if not files:
        print(f"[ERROR] No .mkv files found in: {mkv_dir}")
        sys.exit(1)

    local_ip = get_local_ip()
    start_http_server(mkv_dir, args.port)

    tv_devices = discover_all_tv_devices(args.tv)
    if not tv_devices:
        print(
            f"\n[ERROR] No UPnP devices found at {args.tv}.\n"
            "  * Make sure the TV is ON and on the same Wi-Fi/LAN.\n"
            "  * On the TV: Settings > General > Network > Expert Settings\n"
            "    and enable 'IP Remote' or 'DLNA'."
        )
        sys.exit(1)

    av_transport = get_av_transport(tv_devices)
    if av_transport is None:
        print(
            "\n[ERROR] No AVTransport service found across all UPnP devices.\n"
            "  Paste the [DEBUG] output above — I can adapt the script to use\n"
            "  the Samsung WebSocket API (samsungtvws) as a fallback."
        )
        sys.exit(1)

    while True:
        chosen = prompt_file_choice(files)
        url = f"http://{local_ip}:{args.port}/{chosen.name}"

        try:
            push_and_play(av_transport, url, title=chosen.stem)
            print(f"\n[OK] Now playing on TV: {chosen.name}\n")
        except Exception as exc:
            print(f"[ERROR] Playback failed: {exc}")

        if input("Stream another file? [y/N]: ").strip().lower() not in ("y", "yes"):
            break

    print("[HTTP] File server still running — TV can keep buffering.")
    print("       Press Ctrl+C when playback is finished to shut down.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("[HTTP] Shutting down. Bye!")
        sys.exit(0)


if __name__ == "__main__":
    main()