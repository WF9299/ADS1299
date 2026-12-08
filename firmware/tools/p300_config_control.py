"""Verified acquisition/internal-signal control over UDP or the USB envelope."""
from dataclasses import dataclass
import queue
import secrets
import socket
import struct
import threading
import time
from .p300_common import crc32c

RATES = (250, 500, 1000)
_REQUEST = struct.Struct(">2sBBIBBHBB2xI")


@dataclass(frozen=True)
class ConfigResult:
    request_id: int
    status: int
    operation: int
    mode: int
    flags: int
    rate: int
    mask: int
    normal_gain: int
    stream_id: int
    normal_rate: int
    normal_mask: int
    normal_bias: int
    config_id: int
    gain: int
    amplitude: int

    @property
    def verified(self):
        return bool(self.flags & 1)


def build_request(request_id, operation=0, mode=0, rate=0, mask=0, amplitude=0, stream_id=0):
    if any(type(value) is not int for value in (operation, mode, rate, mask, amplitude, stream_id)):
        raise ValueError("configuration fields must be integers")
    if type(request_id) is not int or not 1 <= request_id <= 0xffffffff:
        raise ValueError("invalid request ID")
    if operation not in (0, 1) or mode not in range(5) or amplitude not in (0, 1):
        raise ValueError("invalid control operation/mode/amplitude")
    if operation == 0:
        valid = (mode, rate, mask, amplitude, stream_id) == (0, 0, 0, 0, 0)
    elif mode == 0:
        valid = rate in RATES and type(mask) is int and 1 <= mask <= 255 and not amplitude
    elif mode == 4:
        valid = (rate, mask, amplitude) == (0, 0, 0)
    else:
        valid = rate == 1000 and mask == 255
    if not valid or (operation and not 1 <= stream_id <= 0xffffffff):
        raise ValueError("invalid acquisition settings or stream session")
    prefix = _REQUEST.pack(b"\xa5\x51", 1, 18, request_id, operation, mode, rate, mask, amplitude, stream_id)
    return prefix + struct.pack(">I", crc32c(prefix))


def parse_result(packet, expected_request=None):
    if len(packet) != 32 or packet[:4] != b"\xa5\x51\x01\x13":
        raise ValueError("invalid configuration response header/length")
    if crc32c(packet[:28]) != struct.unpack_from(">I", packet, 28)[0] or packet[27]:
        raise ValueError("invalid configuration response CRC/reserved bits")
    rid = struct.unpack_from(">I", packet, 4)[0]
    if not rid or (expected_request is not None and rid != expected_request):
        raise ValueError("unrelated configuration response")
    result = ConfigResult(rid, *packet[8:12], struct.unpack_from(">H",packet,12)[0],
        packet[14], packet[15], struct.unpack_from(">I",packet,16)[0],
        struct.unpack_from(">H",packet,20)[0], *packet[22:27])
    if result.status > 6 or result.operation > 1 or result.mode > 4 or result.flags & ~7:
        raise ValueError("unknown configuration response value")
    if result.verified and (result.rate not in RATES or result.normal_rate not in RATES
            or not result.mask or not result.normal_mask or not result.stream_id
            or result.gain not in (1,2,4,6,8,12,24) or result.config_id not in (1,2,3)):
        raise ValueError("invalid verified configuration")
    if result.status == 5 and result.verified:
        raise ValueError("failed restore cannot be verified")
    return result


class ConfigClient:
    def __init__(self, host, *, port=1235, exchange=None, timeout=.6, retries=2):
        self.target = (host, port)
        self.transport = exchange
        self.timeout, self.retries = timeout, retries
        self.cancel = threading.Event()
        self.sock = None
        self.thread = None

    def _exchange(self, packet):
        rid = struct.unpack_from(">I",packet,4)[0]
        if self.transport is not None:
            return parse_result(self.transport(packet,self.timeout,self.retries,self.cancel),rid)
        with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sock:
            self.sock = sock
            sock.connect(self.target)
            for _ in range(self.retries+1):
                if self.cancel.is_set(): raise RuntimeError("配置请求已取消")
                sock.send(packet)
                deadline=time.monotonic()+self.timeout
                while time.monotonic()<deadline and not self.cancel.is_set():
                    sock.settimeout(min(.1,max(.001,deadline-time.monotonic())))
                    try:
                        response=sock.recv(128)
                    except TimeoutError:
                        continue
                    try:
                        return parse_result(response,rid)
                    except ValueError:
                        continue
        self.sock = None
        raise TimeoutError("配置请求未确认")

    def query(self):
        return self._exchange(build_request(secrets.randbits(32) or 1))

    def execute(self, mode, rate, mask, amplitude, stream_id):
        packet=build_request(secrets.randbits(32) or 1,1,mode,rate,mask,amplitude,stream_id)
        try:
            return self._exchange(packet), False
        except TimeoutError:
            # Read back state after a lost ACK; never repeat with a fresh SET ID.
            deadline=time.monotonic()+4
            while not self.cancel.is_set():
                try:
                    result=self.query()
                    if result.status not in (1,3) or time.monotonic()>=deadline:
                        return result, True
                except TimeoutError:
                    if time.monotonic()>=deadline: raise
                self.cancel.wait(.1)
            raise RuntimeError("配置请求已取消")

    def start(self, events, epoch, *, target=None):
        if self.thread and self.thread.is_alive(): raise RuntimeError("已有配置请求")
        def work():
            try:
                result, reconciled = (self.query(), False) if target is None else self.execute(**target)
                payload={"source":self,"result":result,"reconciled":reconciled,"target":target}
            except (OSError,ValueError,RuntimeError) as e:
                payload={"source":self,"error":str(e),"target":target}
            try: events.put_nowait(("receiver_epoch",epoch,("config_control",payload)))
            except queue.Full: pass
        self.thread=threading.Thread(target=work,daemon=True,name="p300-configuration")
        self.thread.start()

    def stop(self):
        self.cancel.set()
        if self.sock:
            try: self.sock.close()
            except OSError: pass

    def join(self, timeout=1):
        if self.thread: self.thread.join(timeout)
