# Copyright 2024 Till Blaha (Delft University of Technology)
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""pi-protocol python client. Wire-compatible with pi-protocol.c.

Pairs with the generated ``pi_messages.py`` (``make`` puts both into ``src/``)::

    from pi_protocol import PiSerial
    from pi_messages import Imu, OffboardPose

    with PiSerial("/dev/ttyUSB0", 921600) as pi:
        pi.send(Imu(time_us=1, roll=0.1))
        for msg in pi.recv(timeout=0.1):     # blocks until >=1 msg or timeout
            if type(msg) is OffboardPose:
                print(msg.x, msg.y, msg.z)
        last = pi.latest.get(OffboardPose)   # like piMsgOffboardPoseRx in C

Without a serial port (sockets, pty, log files, ...)::

    from pi_protocol import PiParser, encode
    frame = encode(Imu(time_us=1))           # bytes, ready for the wire
    msgs = PiParser().feed(frame)            # list of decoded messages

Implementation notes (speed over elegance):
  * Frames are found with ``bytes.split(STX)`` and unescaped with two
    ``bytes.replace`` calls, so per-byte work runs in C. The only Python-level
    per-byte loop is the CRC (table driven).
  * A frame is decoded as soon as its last byte arrives (message lengths are
    fixed per id), not when the next STX shows up. No added latency.
  * Messages are NamedTuples, built straight from ``Struct.unpack_from``.
  * ``PiSerial`` reads/writes the raw file descriptor on POSIX (``select`` +
    ``os.read``/``os.write``), skipping pyserial's per-call overhead, and puts
    the port into low-latency mode (FTDI: 16 ms -> 1 ms USB latency timer).
"""

import os
from select import select
from time import monotonic

# --- Protocol definition (keep in sync with templates/pi-protocol.h.j2) ---
PI_STX = 0xFE
PI_ESC = 0x01
PI_STX_ESC = 0x02
PI_ESC_ESC = 0x03
PI_CRC8_POLYNOMIAL = 0xE7

_STX_B = b"\xfe"
_ESC_B = b"\x01"
_STX_SEQ = b"\x01\x02"
_ESC_SEQ = b"\x01\x03"


def _crc8_table(poly):
    t = bytearray(256)
    for i in range(256):
        c = i
        for _ in range(8):
            c = ((c << 1) ^ poly) & 0xFF if c & 0x80 else (c << 1) & 0xFF
        t[i] = c
    return bytes(t)


CRC8_TABLE = _crc8_table(PI_CRC8_POLYNOMIAL)
_BYTE = [bytes((i,)) for i in range(256)]


def crc8(data, crc=0, _t=CRC8_TABLE):
    """Same as crc8_calc_pi() applied to every byte of data."""
    for b in data:
        crc = _t[crc ^ b]
    return crc


def encode(msg, _t=CRC8_TABLE, _B=_BYTE):
    """Serialize one message into a complete, escaped frame (bytes)."""
    body = msg._pack(msg.ID, *msg)
    crc = 0
    for b in body:
        crc = _t[crc ^ b]
    body += _B[crc]
    # ESC first, otherwise the ESC of an escaped STX gets escaped again
    return _STX_B + body.replace(_ESC_B, _ESC_SEQ).replace(_STX_B, _STX_SEQ)


def _unescape_prefix(seg):
    """Unescape until the first invalid escape. Returns (bytes, bad) where bad
    is False if the only problem is an ESC cut off at the very end."""
    out = bytearray()
    it = iter(seg)
    for b in it:
        if b == PI_ESC:
            b = next(it, None)
            if b == PI_STX_ESC:
                b = PI_STX
            elif b == PI_ESC_ESC:
                b = PI_ESC
            else:
                return bytes(out), b is not None
        out.append(b)
    return bytes(out), False


def _default_messages():
    if __package__:
        from .pi_messages import MESSAGES
    else:
        from pi_messages import MESSAGES
    return MESSAGES


class PiParser:
    """Stream decoder. Feed it arbitrary chunks, get decoded messages back.

    Counters (like piStats in C): n_success, n_invalid_checksum, n_esc_error,
    n_no_such_msg, n_too_short.
    """

    def __init__(self, messages=None):
        if messages is None:
            messages = _default_messages()
        # id -> (frame length incl. id and crc, unpack_from, class)
        self._lut = lut = [None] * 256
        for cls in messages:
            if lut[cls.ID] is not None:
                raise ValueError(f"duplicate message id {cls.ID}")
            lut[cls.ID] = (cls.PAYLOAD_LEN + 2, cls._unpack, cls)
        self._cb = [None] * 256
        self._buf = b""
        self.latest = {}  # class -> most recently received message
        self.n_success = 0
        self.n_invalid_checksum = 0
        self.n_esc_error = 0
        self.n_no_such_msg = 0
        self.n_too_short = 0

    def on(self, cls, callback):
        """Call callback(msg) from inside feed() whenever a cls arrives.
        Pass None to unregister."""
        self._cb[cls.ID] = callback

    def reset(self):
        self._buf = b""

    def feed(self, data, _t=CRC8_TABLE, _tnew=tuple.__new__):
        """Consume bytes, return a list of the messages completed by them."""
        out = []
        if self._buf:
            data = self._buf + data
            self._buf = b""
        segs = data.split(_STX_B)
        last = len(segs) - 1
        if not last:
            return out  # no STX anywhere: nothing but noise
        lut = self._lut
        latest = self.latest
        cbs = self._cb

        # segs[0] precedes the first STX: noise (or b"" if data began with STX)
        # segs[1:last] were terminated by an STX; segs[last] may be incomplete
        i = 1
        while i <= last:
            seg = segs[i]
            tail = i == last
            i += 1

            bad = False
            if _ESC_B in seg:
                raw = seg.replace(_STX_SEQ, _STX_B).replace(_ESC_SEQ, _ESC_B)
                # every ESC must have been consumed by exactly one valid pair.
                # If not (rare), unescape up to the problem the slow way: the
                # frame may still be complete before it, as in the C parser.
                if seg.count(_ESC_B) != len(seg) - len(raw):
                    raw, bad = _unescape_prefix(seg)
            else:
                raw = seg

            if not raw:
                if bad:
                    self.n_esc_error += 1
                elif tail:
                    self._buf = _STX_B + seg
                continue

            entry = lut[raw[0]]
            if entry is None:
                self.n_no_such_msg += 1
                continue
            flen, unpack, cls = entry

            if len(raw) < flen:
                if bad:
                    self.n_esc_error += 1
                elif tail:
                    self._buf = _STX_B + seg  # wait for the rest
                else:
                    self.n_too_short += 1
                continue
            # any bytes after the checksum are ignored, like the C parser

            # crc over id + payload + crc is 0 iff the checksum matches
            crc = 0
            for b in raw[:flen]:
                crc = _t[crc ^ b]
            if crc:
                self.n_invalid_checksum += 1
                continue

            msg = _tnew(cls, unpack(raw, 1))
            latest[cls] = msg
            out.append(msg)
            self.n_success += 1
            cb = cbs[raw[0]]
            if cb is not None:
                cb(msg)
        return out

    def stats(self):
        return {
            "success": self.n_success,
            "invalid_checksum": self.n_invalid_checksum,
            "esc_error": self.n_esc_error,
            "no_such_msg": self.n_no_such_msg,
            "too_short": self.n_too_short,
        }


class PiSerial(PiParser):
    """PiParser bound to a serial port. Extra kwargs go to serial.Serial."""

    def __init__(self, port, baudrate=921600, messages=None, low_latency=True,
                 **serial_kwargs):
        super().__init__(messages)
        import serial  # pyserial; only needed for this class

        self.ser = ser = serial.Serial(port, baudrate, timeout=0, **serial_kwargs)
        if low_latency and hasattr(ser, "set_low_latency_mode"):
            try:
                ser.set_low_latency_mode(True)
            except (OSError, ValueError):
                pass  # driver does not support it; harmless
        # fast path: raw non-blocking fd (pyserial opens it O_NONBLOCK)
        self._fd = ser.fileno() if os.name == "posix" else None

    # --- tx ---
    def send(self, *msgs):
        """Encode and write one or more messages with a single write()."""
        frame = encode(msgs[0]) if len(msgs) == 1 else b"".join(map(encode, msgs))
        self.write(frame)

    def write(self, frame):
        """Write pre-encoded bytes (e.g. from encode(), cached for reuse)."""
        fd = self._fd
        if fd is not None:
            try:
                n = os.write(fd, frame)
            except BlockingIOError:
                n = 0
            if n == len(frame):
                return
            frame = frame[n:]
        self.ser.write(frame)  # handles kernel-buffer-full by blocking

    # --- rx ---
    def read_bytes(self, timeout=0):
        """Return the bytes currently available, waiting up to timeout
        seconds (None: forever) for the first one. b"" on timeout."""
        fd = self._fd
        if fd is None:
            ser = self.ser
            n = ser.in_waiting
            if n or not timeout and timeout is not None:
                return ser.read(n)
            ser.timeout = timeout
            data = ser.read(1)
            ser.timeout = 0
            return data + ser.read(ser.in_waiting) if data else data
        if timeout != 0 and not select((fd,), (), (), timeout)[0]:
            return b""
        try:
            data = os.read(fd, 65536)
        except BlockingIOError:
            return b""
        if not data and timeout != 0:
            # select said readable but nothing there: port is gone
            import serial
            raise serial.SerialException("device disconnected or multiple access on port?")
        return data

    def poll(self):
        """Non-blocking: parse whatever has arrived, return the messages."""
        return self.feed(self.read_bytes(0))

    def recv(self, timeout=None):
        """Block until at least one message arrived or timeout (seconds,
        None: forever) passed. Returns a list (empty on timeout)."""
        if timeout is None or timeout <= 0:
            while True:
                msgs = self.feed(self.read_bytes(timeout))
                if msgs or timeout is not None:
                    return msgs
        deadline = monotonic() + timeout
        while True:
            msgs = self.feed(self.read_bytes(timeout))
            if msgs:
                return msgs
            timeout = deadline - monotonic()
            if timeout <= 0:
                return msgs

    def __iter__(self):
        """for msg in pi: ... -- yields messages forever."""
        while True:
            yield from self.recv()

    # --- housekeeping ---
    def close(self):
        self.ser.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
