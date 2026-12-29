"""Small, corpus-free check of the encoder that only macOS has."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import compare_codecs
from codec_bench.encoders import AFConvertEncoder, probe_encoder_capability
from tests.helpers import scenario_at


@unittest.skipUnless(sys.platform == "darwin" and os.environ.get("RUN_MACOS_NATIVE_SMOKE") == "1",
                     "requires unrestricted macOS audio services")
class TestMacOSLeaderboardSmoke(unittest.TestCase):
    def test_apple_scenario_probe(self):
        speech_encoder = AFConvertEncoder("Apple AAC", "/usr/bin/afconvert", profile="lc")
        self.assertTrue(probe_encoder_capability(speech_encoder, 20, 1, 16000))
        encoder = AFConvertEncoder("Apple AAC", "/usr/bin/afconvert", profile="hev2")
        self.assertTrue(probe_encoder_capability(encoder, 24, 2, 44100))
        supported = probe_encoder_capability(encoder, 16, 2, 32000)
        scenario = scenario_at(32000, 2, 16)
        eligible = compare_codecs.supported_encoder_scenarios([encoder], [scenario])
        self.assertEqual(encoder in eligible[scenario], supported)


if __name__ == "__main__":
    unittest.main()
