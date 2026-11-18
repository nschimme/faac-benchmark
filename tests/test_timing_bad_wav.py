import os
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from codec_bench.decoders import measure_decode_speed


class _TruncatingDecoder:
    """Exits 0 but leaves a WAV whose data chunk claims more than was written."""
    def get_run_env(self):
        return None

    def get_decode_cmd(self, bitstream, out):
        header = b"RIFF" + struct.pack("<I", 36 + 1000) + b"WAVEfmt " + struct.pack(
            "<IHHIIHH", 16, 1, 1, 8000, 16000, 2, 16) + b"data" + struct.pack("<I", 1000)
        code = f"open({out!r}, 'wb').write({header + b'0' * 10!r})"
        return [sys.executable, "-c", code]


class BadWavTimingTest(unittest.TestCase):
    def test_truncated_wav_is_a_failed_timing_not_a_crash(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertIsNone(measure_decode_speed(_TruncatingDecoder(), "in.aac", td, 2, 0, warmups=1))


if __name__ == "__main__":
    unittest.main()
