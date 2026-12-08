"""Abrupt-restart recovery: old TCP peer stays open and ESP uptime goes back."""
import json
from pathlib import Path
import queue
import socket
import struct
import sys
import time
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.p300_monitor import TcpReceiver
from tools.p300_common import EegBatch, encode_eeg_batch
from tools.p300_marker_client import (
    P300MarkerClient, MAGIC, SYNC_REQ_STRUCT, SYNC_REPLY_STRUCT,
    SYNC_REPLY, SYNC_RESULT, TIME_ANCHOR,
)
from test_p300_wifi_sync import UdpClockPeer, wait_until


def tcp_payload(stream_id, start_seq=0, *, config=True):
    values = np.full((20, 8), stream_id, dtype=np.int32)
    batch = encode_eeg_batch(EegBatch(stream_id, 1, start_seq,
        1_700_000_000_000_000+start_seq*1000, values, np.zeros(20, dtype=np.uint16)))
    if not config:
        return batch
    data = json.dumps(dict(type="STREAM_CONFIG", sample_rate_hz=1000,
                          pga_gain=12, vref_v=4.5, channel_mask=255)).encode()
    return struct.pack(">I", len(data))+data+batch


class TcpRestartTests(unittest.TestCase):
    def setUp(self):
        self.events = queue.Queue()
        self.receiver = TcpReceiver("127.0.0.1", 0, self.events)
        self.receiver.idle_timeout_s = .2
        self.receiver.start()
        self.assertTrue(wait_until(lambda: self.receiver.bound_port is not None))
        self.peers = []
        self.seen = []

    def tearDown(self):
        for peer in self.peers:
            peer.close()
        self.receiver.stop()
        self.receiver.join(1)
        self.assertFalse(self.receiver.is_alive())

    def connect(self, payload):
        peer = socket.create_connection(("127.0.0.1", self.receiver.bound_port), timeout=1)
        self.peers.append(peer)
        peer.sendall(payload)
        return peer

    def has_stream(self, stream_id):
        while not self.events.empty():
            self.seen.append(self.events.get_nowait())
        return any(e[0] == "batch" and e[2].stream_id == stream_id for e in self.seen)

    def test_diagnostic_pause_preserves_tcp_then_restores_idle_deadline(self):
        peer=self.connect(tcp_payload(111))
        self.assertTrue(wait_until(lambda: self.has_stream(111)))
        self.receiver.allow_diagnostic_pause(2.0)
        time.sleep(.65)  # Longer than both idle timeout and a socket poll.
        peer.sendall(tcp_payload(222, config=False))
        self.assertTrue(wait_until(lambda: self.has_stream(222)))
        self.receiver.allow_diagnostic_pause(self.receiver.idle_timeout_s)
        self.connect(tcp_payload(333))
        self.assertTrue(wait_until(lambda: self.has_stream(333),1.5))

    def test_silent_half_open_peer_cannot_block_rebooted_board(self):
        old = self.connect(tcp_payload(111))
        self.assertTrue(wait_until(lambda: self.has_stream(111)))
        port = self.receiver.bound_port
        self.connect(tcp_payload(222))
        # Deliberately do not close old or send FIN/RST, as with power loss.
        self.assertTrue(wait_until(lambda: self.has_stream(222), 1.5))
        self.assertTrue(self.receiver.is_alive())
        self.assertEqual(self.receiver.bound_port, port)
        old.settimeout(.5)
        self.assertEqual(old.recv(1), b"")
        self.assertTrue(any(e[0] == "receiver" and "超时" in e[1]["message"] for e in self.seen))

    def test_incomplete_bytes_do_not_count_as_valid_eeg_liveness(self):
        # Valid config prefix plus no complete EEG frame.
        old = self.connect(tcp_payload(111)[:-500])
        self.connect(tcp_payload(222))
        deadline = time.monotonic()+1.5
        while time.monotonic() < deadline and not self.has_stream(222):
            try:
                old.sendall(b"\x00")
            except OSError:
                break
            time.sleep(.025)
        self.assertTrue(wait_until(lambda: self.has_stream(222)))

    def test_valid_eeg_keeps_original_peer_and_queued_peer_waits(self):
        old = self.connect(tcp_payload(111))
        self.assertTrue(wait_until(lambda: self.has_stream(111)))
        self.connect(tcp_payload(222))
        for i in range(1, 11):
            old.sendall(tcp_payload(111, i*20, config=False))
            time.sleep(.035)
        self.assertFalse(self.has_stream(222))
        self.assertTrue(self.receiver.is_alive())
        old.close()
        self.assertTrue(wait_until(lambda: self.has_stream(222)))

    def test_several_restarts_reuse_listener(self):
        port = self.receiver.bound_port
        for sid in (111, 222, 333):
            self.connect(tcp_payload(sid))
            self.assertTrue(wait_until(lambda: self.has_stream(sid), 1.5))
        self.assertEqual(self.receiver.bound_port, port)


class RebootingClockPeer(UdpClockPeer):
    def __init__(self):
        super().__init__()
        self.uptime = 5_000_000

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
                _, _, _, sequence, t1 = SYNC_REQ_STRUCT.unpack(packet)
                if self.stop_event.wait(self.delay):
                    return
                self.uptime += 1000
                # Windows may round a short wait to 15.6ms. Represent its
                # excess as device processing, leaving a controlled 4ms RTT.
                t2 = self.uptime
                processing = max(0, time.monotonic_ns()//1000-t1-4000) if self.delay else 0
                self.uptime += processing
                self.sock.sendto(SYNC_REPLY_STRUCT.pack(MAGIC, 1, SYNC_REPLY,
                    sequence, t1, t2, self.uptime), source)
            elif len(packet) >= 4 and packet[3] == SYNC_RESULT:
                self.results.append(packet)
            elif len(packet) == 28 and packet[3] == TIME_ANCHOR and self.results:
                self.anchored.set()


class DeviceClockRestartTests(unittest.TestCase):
    def test_uptime_rollback_relearns_new_rtt_without_waiting_ten_seconds(self):
        with RebootingClockPeer() as peer:
            client = P300MarkerClient(*peer.address, anchor_unix_time=True)
            try:
                client.start()
                self.assertTrue(client.wait_until_synchronized(1.5))
                self.assertTrue(peer.anchored.wait(1))
                old_results = len(peer.results)
                peer.uptime = 0
                peer.delay = .005
                # New link RTT fits 10ms but exceeds old minimum+2ms.
                self.assertTrue(wait_until(lambda:
                    getattr(client, "device_restarts", 0) == 1
                    and client.last_sync_status == "synchronized"
                    and len(peer.results) > old_results, 1.5), client.last_sync_error)
                self.assertLessEqual(client.sync_state.max_rtt_us, 10000)
            finally:
                client.stop()


if __name__ == "__main__":
    unittest.main()
