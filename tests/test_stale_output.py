"""A leftover output file must not survive into the next run of the suite."""
import os
import sys
import tempfile
import unittest
import wave
from subprocess import CompletedProcess
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import compare_codecs as cd
from codec_bench.encoders import ExhaleEncoder


class TestStaleOutput(unittest.TestCase):
    def test_leftover_output_is_removed_before_encoding(self):
        with tempfile.TemporaryDirectory() as td:
            with wave.open(os.path.join(td, "clip.wav"), "wb") as w:
                w.setnchannels(2)
                w.setsampwidth(2)
                w.setframerate(48000)
                w.writeframes(bytes(4 * 4800))
            encoder = ExhaleEncoder("exhale", "/bin/true", "exhale")
            name = f"{cd.encoder_row_key(encoder)}_48k_stereo_64k_clip.wav{encoder.file_ext}".replace(" ", "_")
            stale = os.path.join(td, name)
            with open(stale, "wb") as f:
                f.write(b"old")
            seen = []

            def fake_measure(cmd, env=None):
                seen.append(os.path.exists(stale))
                return CompletedProcess(cmd, 1, b"", b"refused"), 0.0, 0

            with patch.object(cd, "measure_peak_ram", side_effect=fake_measure):
                row = cd.process_encoder_task(encoder, "48k_stereo_64k", {"bitrate": 64}, "clip.wav", td, td,
                                              skip_mos=True, skip_stereo=True, skip_transient=True)
            self.assertEqual(seen, [False])
            self.assertIn("refused", row["decode_error"])


if __name__ == "__main__":
    unittest.main()
