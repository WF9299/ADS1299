"""Clock recovery against loopback UDP peers; never contacts a real device."""
import json
from pathlib import Path
import queue
import socket
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.p300_discovery import DiscoveryServer, new_pairing, sign
from tools.p300_windows_network import hotspot_route_for_peer
from tools.p300_marker_client import (
    MAGIC, SYNC_REPLY, SYNC_REPLY_STRUCT, SYNC_REQ_STRUCT,
    SYNC_RESULT, TIME_ANCHOR, P300MarkerClient,
)


def wait_until(predicate, timeout=2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(.005)
    return bool(predicate())


class UdpClockPeer:
    def __init__(self, *, old_first=False, delay=0, silent=False):
        self.old_first, self.delay, self.silent = old_first, delay, silent
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(.05)
        self.address = self.sock.getsockname()
        self.stop_event = threading.Event()
        self.anchored = threading.Event()
        self.results = []
        self.requests = 0
        self.sources = set()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.stop_event.set()
        self.thread.join(1)
        self.sock.close()

    def run(self):
        while not self.stop_event.is_set():
            try:
                packet, source = self.sock.recvfrom(128)
            except TimeoutError:
                continue
            except OSError:
                return
            if len(packet) == 16 and packet[3] == 1:
                self.requests += 1
                self.sources.add(source)
                _, _, _, sequence, t1 = SYNC_REQ_STRUCT.unpack(packet)
                if self.silent:
                    continue
                if self.old_first and self.requests == 1:
                    # One delayed datagram queued before the current response.
                    self.sock.sendto(SYNC_REPLY_STRUCT.pack(
                        MAGIC, 1, SYNC_REPLY, sequence-1, t1-1, 100, 100), source)
                    self.sock.sendto(b"invalid packet", source)
                if self.stop_event.wait(self.delay):
                    return
                self.sock.sendto(SYNC_REPLY_STRUCT.pack(
                    MAGIC, 1, SYNC_REPLY, sequence, t1, 100, 100), source)
            elif len(packet) >= 4 and packet[3] == SYNC_RESULT:
                self.results.append(packet)
            elif len(packet) == 28 and packet[3] == TIME_ANCHOR and self.results:
                self.anchored.set()


class WifiClockRecoveryTests(unittest.TestCase):
    def test_one_old_and_malformed_packet_does_not_poison_following_sync(self):
        with UdpClockPeer(old_first=True) as peer:
            client = P300MarkerClient(*peer.address, anchor_unix_time=True)
            try:
                client.start()
                self.assertTrue(client.wait_until_synchronized(1.5), client.last_sync_error)
                self.assertTrue(peer.anchored.wait(1))
                self.assertEqual(client.last_sync_status, "synchronized")
                self.assertIsNone(client.last_sync_error)
            finally:
                client.stop()

    def test_initial_socket_failure_retries_without_reselection(self):
        with UdpClockPeer() as peer:
            real_socket = socket.socket
            calls = []
            def create(*args):
                calls.append(args)
                if len(calls) == 1:
                    raise OSError("temporary socket initialization failure")
                return real_socket(*args)
            client = P300MarkerClient(*peer.address, anchor_unix_time=True)
            try:
                with mock.patch("tools.p300_marker_client.socket.socket", side_effect=create):
                    client.start()
                    self.assertTrue(client.wait_until_synchronized(2), client.last_sync_error)
                    self.assertTrue(peer.anchored.wait(1))
                    self.assertGreaterEqual(len(calls), 2)
                    self.assertTrue(client.running)
            finally:
                client.stop()

    def test_broken_socket_is_recreated_and_clock_recovers(self):
        with UdpClockPeer() as peer:
            real_socket = socket.socket
            broken = mock.MagicMock()
            broken.__enter__.return_value = broken
            broken.connect.return_value = None
            broken.getsockname.return_value = ("127.0.0.1", 50000)
            broken.send.side_effect = OSError("temporary network failure")
            calls = []
            def create(*args):
                calls.append(args)
                return broken if len(calls) == 1 else real_socket(*args)
            client = P300MarkerClient(*peer.address)
            try:
                with mock.patch("tools.p300_marker_client.socket.socket", side_effect=create):
                    client.start()
                    self.assertTrue(client.wait_until_synchronized(2), client.last_sync_error)
                    self.assertGreaterEqual(len(calls), 2)
            finally:
                client.stop()

    def test_high_rtt_is_explained_without_relaxing_firmware_quality_limit(self):
        with UdpClockPeer(delay=.025) as peer:
            client = P300MarkerClient(*peer.address, sync_timeout_s=.15, anchor_unix_time=True)
            try:
                client.start()
                self.assertTrue(wait_until(lambda: client.last_sync_status == "rtt_rejected"))
                self.assertFalse(client.synchronized)
                self.assertIn("RTT", client.last_sync_error)
                self.assertGreater(client.last_rtt_us, 10000)
                self.assertFalse(peer.anchored.is_set())
                self.assertEqual(client.sync_state.max_rtt_us, 10000)
            finally:
                client.stop()

    def test_timeout_reports_route_and_keeps_retrying_then_stops(self):
        with UdpClockPeer(silent=True) as peer:
            client = P300MarkerClient(*peer.address, sync_timeout_s=.02)
            try:
                client.start()
                self.assertTrue(wait_until(lambda: len(peer.sources) >= 2))
                info = client.sync_diagnostics()
                self.assertEqual(info["local_address"], "127.0.0.1")
                self.assertFalse(client.synchronized)
                self.assertIn("超时", info["error"])
                self.assertTrue(client.running)
                peer.silent = False
                self.assertTrue(client.wait_until_synchronized(1.5), client.last_sync_error)
            finally:
                client.stop()
            self.assertFalse(client.running)

    def test_hotspot_route_only_selects_active_unambiguous_direct_adapter(self):
        hotspot = dict(hotspot_candidate=True, status="Up", interface_index=3,
                       ipv4=[dict(IPAddress="192.168.137.1", PrefixLength=24)])
        tunnel = dict(hotspot, hotspot_candidate=False, interface_index=19)
        self.assertEqual(hotspot_route_for_peer("192.168.137.150", [tunnel, hotspot]),
                         (3, "192.168.137.1"))
        self.assertIsNone(hotspot_route_for_peer("192.168.138.150", [hotspot]))
        self.assertIsNone(hotspot_route_for_peer("192.168.137.150", [dict(hotspot, status="Down")]))
        self.assertIsNone(hotspot_route_for_peer("192.168.137.150", [hotspot, dict(hotspot, interface_index=5)]))

    def test_authenticated_discovery_and_real_clock_use_same_hotspot_route(self):
        pairing = new_pairing()
        identity, nonce = pairing["monitor_id"], "a0"*16
        request = dict(type="P300_DISCOVER", version=1, monitor_id=identity, nonce=nonce,
                       signature=sign(pairing["pair_key"], f"P300_DISCOVER|1|{identity}|{nonce}"))
        adapters = [dict(hotspot_candidate=True, status="Up", interface_index=3,
                         ipv4=[dict(IPAddress="127.0.0.1", PrefixLength=24)])]
        # Discovery packet comes from loopback; mock Winsock's per-socket selection.
        # The production clock worker really binds the chosen source address.
        with UdpClockPeer() as peer, mock.patch("tools.p300_discovery.set_ipv4_output_interface") as reply_if, \
                mock.patch("tools.p300_marker_client.set_ipv4_output_interface") as clock_if, \
                mock.patch("tools.p300_discovery.P300MarkerClient",
                           side_effect=lambda host, **kw: P300MarkerClient(peer.address[0], peer.address[1], **kw)) as clients:
            events = queue.Queue()
            server = DiscoveryServer(pairing, lambda: 1234, events, port=0)
            server._interfaces = adapters
            server._refresh_interfaces_at = float("inf")
            server.start()
            try:
                self.assertTrue(server.ready.wait(1))
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as device:
                    device.bind(("127.0.0.2", 0))
                    device.settimeout(.15)
                    destination = ("127.0.0.1", server.bound_port)
                    device.sendto(json.dumps(request | {"signature": "00"*32}).encode(), destination)
                    with self.assertRaises(TimeoutError):
                        device.recvfrom(1024)
                    reply_if.assert_not_called()
                    device.sendto(json.dumps(request).encode(), destination)
                    self.assertEqual(json.loads(device.recvfrom(1024)[0])["port"], 1234)
                    self.assertTrue(peer.anchored.wait(2))
                    self.assertEqual([entry.args[1] for entry in reply_if.call_args_list], [3, 0])
                    self.assertEqual(clock_if.call_args.args[1], 3)
                    self.assertEqual(clients.call_args.kwargs["wifi_route"], (3, "127.0.0.1"))
                    self.assertEqual({src[0] for src in peer.sources}, {"127.0.0.1"})
            finally:
                server.stop()
                server.join(1)

    def test_discovery_replaces_an_exited_clock_client(self):
        pairing = new_pairing()
        request = dict(type="P300_DISCOVER", version=1,
                       monitor_id=pairing["monitor_id"], nonce="ab"*16)
        request["signature"] = sign(pairing["pair_key"],
            f"P300_DISCOVER|1|{pairing['monitor_id']}|{request['nonce']}")
        first = mock.Mock(running=False, synchronized=False, last_sync_error="stopped")
        second = mock.Mock(running=True, synchronized=True, last_sync_error=None)
        for clock in (first, second):
            clock.sync_diagnostics.return_value = {}
        with mock.patch("tools.p300_discovery.P300MarkerClient", side_effect=[first, second]) as factory:
            events = queue.Queue()
            server = DiscoveryServer(pairing, lambda: 1234, events, port=0)
            server.start()
            try:
                self.assertTrue(server.ready.wait(1))
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as device:
                    device.settimeout(1)
                    for _ in range(2):
                        device.sendto(json.dumps(request).encode(), ("127.0.0.1", server.bound_port))
                        device.recvfrom(1024)
                        events.get(timeout=1)
                self.assertEqual(factory.call_count, 2)
                first.stop.assert_called_once()
                second.start.assert_called_once()
            finally:
                server.stop()
                server.join(1)


if __name__ == "__main__":
    unittest.main()
