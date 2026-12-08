
"""Authenticated discovery of this Monitor; payload EEG remains unencrypted."""
from __future__ import annotations
import hashlib
import hmac
import json
import queue
import secrets
import socket
import subprocess
import sys
import threading
import time
import uuid
from tools.p300_marker_client import P300MarkerClient
from tools.p300_windows_network import (
    NetworkUnavailableError, hotspot_route_for_peer, network_interfaces, set_ipv4_output_interface,
)


def new_pairing() -> dict:
    return {"monitor_id": str(uuid.uuid4()), "pair_key": secrets.token_hex(32)}


def valid_pairing(pairing: object) -> bool:
    if not isinstance(pairing, dict):
        return False
    identity, key = pairing.get("monitor_id"), pairing.get("pair_key")
    if (not isinstance(identity, str) or not 1 <= len(identity) <= 64
            or not identity.isascii() or not identity.isprintable() or "|" in identity):
        return False
    if not isinstance(key, str) or len(key) != 64:
        return False
    try:
        return len(bytes.fromhex(key)) == 32
    except ValueError:
        return False


def sign(key: str, message: str) -> str:
    raw = bytes.fromhex(key)
    if len(raw) != 32:
        raise ValueError("invalid pairing key")
    return hmac.new(raw, message.encode(), hashlib.sha256).hexdigest()


def is_discovery_request(request: object) -> bool:
    if not isinstance(request, dict) or request.get("type") != "P300_DISCOVER":
        return False
    version = request.get("version")
    identity, nonce, signature = (request.get(k) for k in ("monitor_id", "nonce", "signature"))
    if (type(version) is not int or version != 1 or
            not isinstance(identity, str) or not 1 <= len(identity) <= 64 or
            not all(c.isascii() and (c.isalnum() or c in "-_") for c in identity) or
            not isinstance(nonce, str) or len(nonce) != 32 or
            not isinstance(signature, str) or len(signature) != 64):
        return False
    try:
        return len(bytes.fromhex(nonce)) == 16 and len(bytes.fromhex(signature)) == 32
    except ValueError:
        return False


def make_discovery_reply(request: dict, pairing: dict, port: int) -> dict | None:
    if not valid_pairing(pairing) or not isinstance(request, dict) or request.get("type") != "P300_DISCOVER":
        return None
    if type(request.get("version")) is not int or request["version"] != 1:
        return None
    mid, nonce = request.get("monitor_id"), request.get("nonce")
    signature = request.get("signature")
    if mid != pairing.get("monitor_id") or not isinstance(nonce, str) or len(nonce) != 32:
        return None
    if not isinstance(signature, str) or len(signature) != 64 or type(port) is not int or not 1 <= port <= 65535:
        return None
    try:
        if len(bytes.fromhex(nonce)) != 16:
            return None
        expected = sign(pairing["pair_key"], f"P300_DISCOVER|1|{mid}|{nonce}")
        if not hmac.compare_digest(signature, expected):
            return None
        signature = sign(pairing["pair_key"], f"P300_MONITOR|1|{mid}|{nonce}|{port}")
    except (ValueError, KeyError, TypeError):
        return None
    return {"type": "P300_MONITOR", "version": 1, "monitor_id": mid, "nonce": nonce,
            "port": port, "signature": signature}


class DiscoveryServer(threading.Thread):
    def __init__(self, pairing, tcp_port, events, *, port=1236):
        super().__init__(daemon=True, name="p300-discovery")
        self.pairing = pairing
        self.tcp_port = tcp_port
        self.events = events
        self.port = port
        self.stop_event = threading.Event()
        self.ready = threading.Event()
        self.bound_port = None
        self.event_epoch = None
        self.sock = None
        self.clocks: dict[str, tuple[P300MarkerClient, float]] = {}
        self._clock_routes: dict[str, tuple[int, str] | None] = {}
        self._interfaces: list[dict] = []
        self._interface_thread: threading.Thread | None = None
        self._refresh_interfaces_at = 0.0
        self._report_rejection_at = 0.0

    def emit(self, event):
        event = (event[0], {**event[1], "discovery_source": self})
        if self.event_epoch is not None:
            event = ("receiver_epoch", self.event_epoch, event)
        try:
            self.events.put_nowait(event)
        except queue.Full:
            pass

    def stop(self):
        self.stop_event.set()
        if self.sock:
            self.sock.close()

    def _expire_clocks(self):
        now = time.monotonic()
        for host, (client, seen) in list(self.clocks.items()):
            if now - seen > 30:
                client.stop()
                self.clocks.pop(host, None)
                self._clock_routes.pop(host, None)

    def _refresh_interfaces(self):
        if sys.platform != "win32" or time.monotonic() < self._refresh_interfaces_at:
            return
        if self._interface_thread is not None and self._interface_thread.is_alive():
            return
        self._refresh_interfaces_at = time.monotonic() + 10.0

        def load():
            try:
                self._interfaces = network_interfaces(hotspot_only=True)
            except (OSError, ValueError, NetworkUnavailableError, subprocess.TimeoutExpired):
                self._interfaces = []

        # Never make the board wait for PowerShell in its 200 ms reply window.
        self._interface_thread = threading.Thread(target=load, daemon=True, name="p300-network-interfaces")
        self._interface_thread.start()

    def run(self):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                self.sock = sock
                sock.bind(("0.0.0.0", self.port))
                self.bound_port = int(sock.getsockname()[1])
                sock.settimeout(.5)
                self.ready.set()
                self._refresh_interfaces()
                while not self.stop_event.is_set():
                    # Prune even while idle or full, so IP changes cannot exhaust slots.
                    self._expire_clocks()
                    try:
                        data, source = sock.recvfrom(1024)
                    except socket.timeout:
                        continue
                    try:
                        request = json.loads(data)
                        reply = make_discovery_reply(request, self.pairing, int(self.tcp_port()))
                    except (ValueError, TypeError):
                        continue
                    if reply is None:
                        now = time.monotonic()
                        if (now >= self._report_rejection_at and is_discovery_request(request)
                                and valid_pairing(self.pairing)):
                            self._report_rejection_at = now + 2.0
                            self.emit(("discovery_rejected", {"host": source[0]}))
                        continue
                    self._refresh_interfaces()
                    host = source[0]
                    route = hotspot_route_for_peer(host, self._interfaces)
                    payload = json.dumps(reply, separators=(",", ":")).encode()
                    try:
                        if route is not None:
                            set_ipv4_output_interface(sock, route[0])
                        try:
                            sock.sendto(payload, source)
                        finally:
                            if route is not None:
                                set_ipv4_output_interface(sock, 0)
                    except OSError as error:
                        self.emit(("discovery", {"host": host, "synchronized": False,
                            "error": f"发现应答发送失败：{error}；自动重试",
                            "sync_details": {"local_address": route[1] if route else None}}))
                        continue
                    previous = self.clocks.get(host)
                    if previous is not None and (not previous[0].running or self._clock_routes.get(host) != route):
                        previous[0].stop()
                        self.clocks.pop(host, None)
                    if host not in self.clocks:
                        if len(self.clocks) >= 8:
                            continue
                        if route is None:
                            client = P300MarkerClient(host, anchor_unix_time=True)
                        else:
                            client = P300MarkerClient(host, anchor_unix_time=True, wifi_route=route)
                        self._clock_routes[host] = route
                        client.start()
                        self.clocks[host] = (client, time.monotonic())
                    else:
                        self.clocks[host] = (self.clocks[host][0], time.monotonic())
                    clock = self.clocks[host][0]
                    diagnostics = clock.sync_diagnostics()
                    if not isinstance(diagnostics, dict):
                        diagnostics = {}
                    self.emit(("discovery", {"host": host, "synchronized": clock.synchronized,
                                             "error": clock.last_sync_error,
                                             "sync_details": diagnostics}))
        except OSError as error:
            if not self.stop_event.is_set():
                self.emit(("discovery_error", {"error": str(error)}))
        finally:
            self.ready.set()
            self.sock = None
            for client, _ in self.clocks.values():
                client.stop()
            self.clocks.clear()
            self._clock_routes.clear()
