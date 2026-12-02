# Copyright 2024 Till Blaha (Delft University of Technology)
#
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU Lesser General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option) any
# later version.
#
# This program is distributed in the hope that it will be useful, but WITHOUT ANY
# WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A
# PARTICULAR PURPOSE. See the GNU Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public License along
# with this program.
#
# If not, see <https://www.gnu.org/licenses/>.

"""Tests for src/pi_protocol/ + generated src/pi_protocol/messages.py.

Run with `make test-python` (generates sources first).
"""

import os
import random
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(ROOT, "src"))

from pi_protocol import PiParser, PiSerial, crc8, encode  # noqa: E402
from pi_protocol.messages import MESSAGES, Imu  # noqa: E402

rng = random.Random(1234)


def random_msg(cls):
    """Random message whose payload is heavy on STX/ESC bytes, to exercise
    escaping. Built from bytes, so every value is in range."""
    payload = bytes(rng.choice((0x01, 0xFE, 0x02, 0x03, rng.randrange(256)))
                    for _ in range(cls.PAYLOAD_LEN))
    return cls(*cls._unpack(payload))


def payload(msg):
    # compare packed bytes, not tuples: random floats may be NaN
    return msg._pack(msg.ID, *msg)[1:]


def same(a, b):
    return [(type(m), payload(m)) for m in a] == [(type(m), payload(m)) for m in b]


def chunked(data, max_chunk):
    i = 0
    while i < len(data):
        n = rng.randint(1, max_chunk)
        yield data[i:i + n]
        i += n


class TestPiProtocol(unittest.TestCase):
    def test_crc_vector_from_c_tester(self):
        # tests/tester.c: FE 01 03 10 00 ... 9F is a valid IMU frame
        self.assertEqual(crc8(bytes([Imu.ID, 0x10]) + bytes(Imu.PAYLOAD_LEN - 1)), 0x9F)

    def test_frame_from_c_tester(self):
        # first line of ./tester output
        c = bytes.fromhex("FE 01 03 01 03 00 00 00 00 00 40 40" + " 00" * 20 + " 2C")
        m = Imu(time_us=1, roll=3.0)
        self.assertEqual(encode(m), c)
        self.assertEqual(PiParser().feed(c), [m])

    def test_roundtrip_whole(self):
        p = PiParser()
        for cls in MESSAGES:
            for _ in range(50):
                m = random_msg(cls)
                self.assertTrue(same(p.feed(encode(m)), [m]))
                self.assertIs(type(p.latest[cls]), cls)

    def test_byte_by_byte_no_added_latency(self):
        # message must pop out on exactly the last byte of its frame
        p = PiParser()
        for cls in MESSAGES:
            for _ in range(20):
                m = random_msg(cls)
                f = encode(m)
                for i in range(len(f) - 1):
                    self.assertEqual(p.feed(f[i:i + 1]), [])
                self.assertTrue(same(p.feed(f[-1:]), [m]))

    def test_random_chunking_with_noise(self):
        msgs, stream = [], b""
        for _ in range(500):
            m = random_msg(rng.choice(MESSAGES))
            msgs.append(m)
            # noise without STX between frames (does not start a fake frame)
            noise = bytes(b for b in os.urandom(rng.randrange(4)) if b != 0xFE)
            stream += noise + encode(m)
        for max_chunk in (1, 3, 17, 64, 1000, len(stream)):
            p = PiParser()
            out = []
            for c in chunked(stream, max_chunk):
                out += p.feed(c)
            self.assertTrue(same(out, msgs), f"max_chunk {max_chunk}")
            self.assertEqual(p.n_success, len(msgs))

    def test_resync_after_garbage_with_stx(self):
        msgs, stream = [], b""
        for _ in range(300):
            m = random_msg(rng.choice(MESSAGES))
            msgs.append(m)
            stream += os.urandom(rng.randrange(40)) + encode(m)
        p = PiParser()
        out = []
        for c in chunked(stream, 50):
            out += p.feed(c)
        # garbage may by chance contain valid frames, so check subsequence
        it = iter((type(m), payload(m)) for m in out)
        missing = [m for m in msgs if (type(m), payload(m)) not in it]
        self.assertEqual(missing, [])

    def test_errors(self):
        p = PiParser()
        good = encode(Imu(time_us=5))

        bad_crc = bytearray(good)
        bad_crc[-1] ^= 0x10
        self.assertEqual(p.feed(bytes(bad_crc)), [])
        self.assertEqual(p.n_invalid_checksum, 1)

        self.assertEqual(p.feed(b"\xfe\x01\x03\x00\x01\x04\x00\xfe"), [])  # ESC 0x04
        self.assertEqual(p.n_esc_error, 1)

        # bad escape *after* a complete frame does not matter (C behaviour)
        self.assertEqual(p.feed(good + b"\x01\x04"), [Imu(time_us=5)])
        # neither does an ESC cut off at the end of a chunk
        self.assertEqual(p.feed(good + b"\x01"), [Imu(time_us=5)])

        self.assertEqual(p.feed(b"\xfe\xf0\x00\x00\xfe"), [])  # unknown id
        self.assertEqual(p.n_no_such_msg, 1)

        self.assertEqual(p.feed(good[:10] + good), [Imu(time_us=5)])  # truncated
        self.assertEqual(p.n_too_short, 1)

        # trailing junk after a frame is ignored, like the C parser
        self.assertEqual(p.feed(good + b"\x00\x00" + good), [Imu(time_us=5)] * 2)

    def test_callback(self):
        p = PiParser()
        got = []
        p.on(Imu, got.append)
        p.feed(encode(Imu(time_us=7)))
        self.assertEqual(got, [Imu(time_us=7)])

    def test_serial_over_pty(self):
        try:
            import serial  # noqa: F401
        except ImportError:
            self.skipTest("pyserial not installed")
        master, slave = os.openpty()
        try:
            with PiSerial(os.ttyname(slave), 921600) as pi:
                msgs = [random_msg(c) for c in MESSAGES]
                pi.send(*msgs)
                wire = b""
                expected = b"".join(map(encode, msgs))
                while len(wire) < len(expected):
                    wire += os.read(master, 4096)
                self.assertEqual(wire, expected)

                self.assertEqual(pi.recv(timeout=0.01), [])
                self.assertEqual(pi.poll(), [])
                os.write(master, expected)
                out = []
                while len(out) < len(msgs):
                    out += pi.recv(timeout=1.0)
                self.assertTrue(same(out, msgs))
        finally:
            os.close(master)
            os.close(slave)


@unittest.skipIf(shutil.which("gcc") is None, "gcc not installed")
class TestAgainstC(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.exe = os.path.join(cls.tmp, "py_crosscheck")
        subprocess.run(
            ["gcc", "-Wall", "-Wextra", "-Werror", "-O1",
             os.path.join(ROOT, "tests", "py_crosscheck.c"),
             os.path.join(ROOT, "src", "pi-protocol.c"),
             os.path.join(ROOT, "src", "pi-messages.c"),
             "-o", cls.exe],
            check=True)
        cls.msgs = [random_msg(c) for c in MESSAGES for _ in range(200)]
        rng.shuffle(cls.msgs)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def c(self, mode, data):
        return subprocess.run([self.exe, mode], input=data, stdout=subprocess.PIPE,
                              check=True).stdout

    def test_python_encode_c_decode(self):
        lines = self.c("decode", b"".join(map(encode, self.msgs))).decode().splitlines()
        self.assertEqual(lines, [f"{m.ID} {payload(m).hex()}" for m in self.msgs])

    def test_c_encode_python_decode(self):
        records = b"".join(bytes((m.ID, m.PAYLOAD_LEN)) + payload(m) for m in self.msgs)
        wire = self.c("encode", records)
        self.assertEqual(wire, b"".join(map(encode, self.msgs)))  # bit-identical
        out = []
        p = PiParser()
        for c in chunked(wire, 100):
            out += p.feed(c)
        self.assertTrue(same(out, self.msgs))


if __name__ == "__main__":
    unittest.main(verbosity=2)
