"""Small, corpus-free check that speech gets scored."""

import math
import os
import sys
import tempfile
import unittest
import wave

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import phase2_mos


class TestSpeechScoring(unittest.TestCase):
    def test_visqol_speech_scores_16k_wav(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "speech.wav")
            samples = bytearray()
            for i in range(16000 * 10):
                t = i / 16000
                level = 0.0 if t < 0.5 or t >= 9.5 else 0.3
                value = int(32767 * level * math.sin(2 * math.pi * 220 * t))
                samples.extend(value.to_bytes(2, "little", signed=True))
            with wave.open(path, "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(16000)
                wav.writeframes(samples)
            mos, backend = phase2_mos.score_wav_pair(path, path, mode_str="speech")
            self.assertEqual(backend, "visqol-python")
            self.assertIsNotNone(mos)
            self.assertGreater(mos, 1.0)


if __name__ == "__main__":
    unittest.main()
